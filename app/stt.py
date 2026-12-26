"""
Deepgram Nova-3 STT — real-time streaming over WebSocket.

END OF TURN:
- is_final chunks are collected in `_pending`
- speech_final (ENDPOINTING_MS of silence) ends the turn, so the reply starts fast
- UtteranceEnd is the backup when background noise hides the silence
- If the caller was only pausing and goes on talking, app/session.py drops the
  unfinished reply and answers the complete sentence instead

CONNECTION:
- connecting is retried quickly, with overlapping attempts, for the whole call
- a dropped or silent connection is replaced; audio is buffered meanwhile
- send() never waits, so a bad line to Deepgram cannot block the phone call

The callbacks must return quickly: while one runs, no further speech is read.
"""
import asyncio
import json
import logging
import time
from collections import deque
from typing import Awaitable, Callable
from urllib.parse import quote

import websockets

from app.config import settings

logger = logging.getLogger("urvi.stt")

ATTEMPT_EVERY = 1.5       # start another attempt if the last is not connected yet
ATTEMPT_TIMEOUT = 8.0
MAX_PARALLEL = 3
STALL_SECONDS = 8.0       # Deepgram answers audio every second or so, even silence
BUFFER_BYTES = 160_000    # 10 s of audio kept while there is no connection

# Address of the last good connection, used by retries: on a weak network the DNS
# lookup alone can hang for many seconds.
_last_address: str | None = None

# Silence that ends the caller's turn. Lower answers faster, higher waits longer
# for callers who speak slowly.
ENDPOINTING_MS = 300
UTTERANCE_END_MS = 1000    # Deepgram's minimum

# Words Deepgram should expect. It heard "consultation" as "concentration" and
# "Main Centre" as "mail center".
KEYTERMS = [
    "consultation", "appointment", "Main Centre", "City Branch", "treatment",
    "fertility", "IVF", "IUI", "ICSI", "egg freezing", "doctor", "reports",
]
_use_keyterms = True    # switched off if Deepgram rejects them for this language


def _build_deepgram_url() -> str:
    keyterms = "".join(f"&keyterm={quote(t)}" for t in KEYTERMS) if _use_keyterms else ""
    return (
        "wss://api.deepgram.com/v1/listen"
        f"?model={settings.DEEPGRAM_MODEL}"
        f"&language={settings.DEEPGRAM_LANGUAGE}"
        "&encoding=linear16"
        "&sample_rate=8000"
        "&channels=1"
        "&punctuate=true"
        "&smart_format=true"
        "&no_delay=true"
        "&interim_results=true"
        f"&endpointing={ENDPOINTING_MS}"
        f"&utterance_end_ms={UTTERANCE_END_MS}"
        "&vad_events=true"
        f"{keyterms}"
    )


class DeepgramRejected(Exception):
    """Deepgram refused the request (bad key, no credits). Retrying cannot help."""


async def _open(address: str | None):
    global _use_keyterms
    extra = {"host": address} if address else {}
    with_keyterms = _use_keyterms
    try:
        return await websockets.connect(
            _build_deepgram_url(),
            extra_headers={"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"},
            open_timeout=ATTEMPT_TIMEOUT,
            close_timeout=2,
            **extra,
        )
    except websockets.exceptions.InvalidStatusCode as e:
        if e.status_code == 400 and with_keyterms:
            logger.warning("Deepgram rejected the keyterms — connecting without them")
            _use_keyterms = False
            return await _open(address)
        if e.status_code in (400, 401, 402, 403):
            raise DeepgramRejected(f"HTTP {e.status_code}") from e
        raise


async def _connect():
    """Return the first connection that opens. Keeps trying until cancelled."""
    global _last_address
    attempts: set[asyncio.Task] = set()
    count = 0
    try:
        while True:
            if len(attempts) < MAX_PARALLEL:
                count += 1
                address = _last_address if count % 2 == 0 else None
                attempts.add(asyncio.create_task(_open(address)))
            done, attempts = await asyncio.wait(
                attempts, timeout=ATTEMPT_EVERY, return_when=asyncio.FIRST_COMPLETED
            )
            ws = None
            for task in done:
                error = task.exception()
                if error is None and ws is None:
                    ws = task.result()
                elif error is None:
                    _in_background(task.result().close())
                elif isinstance(error, DeepgramRejected):
                    raise error
                else:
                    logger.warning(
                        f"Deepgram connection attempt failed: {type(error).__name__}: {error}"
                    )
            if ws is not None:
                if ws.remote_address:
                    _last_address = ws.remote_address[0]
                return ws
            if done:
                await asyncio.sleep(0.3)
    finally:
        for task in attempts:
            task.cancel()


_background: set[asyncio.Task] = set()


def _in_background(work) -> None:
    async def run():
        try:
            await work
        except Exception:
            pass

    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)


class DeepgramSTT:
    """
    Speech recognition for one call.

    on_turn(text, silence)  the caller finished; `silence` = seconds already waited
    on_speech(text)         the caller is speaking; `text` = words so far
    """

    def __init__(
        self,
        on_turn: Callable[[str, float], Awaitable[None]],
        on_speech: Callable[[str], Awaitable[None]],
    ):
        self._on_turn = on_turn
        self._on_speech = on_speech
        self._audio: deque[bytes] = deque()
        self._buffered = 0
        self._has_audio = asyncio.Event()
        self._pending = ""
        self._last_message = 0.0
        self._task: asyncio.Task | None = None
        self.connected = False

    # ── used by app/session.py ─────────────────────────────────────────────

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def send(self, pcm: bytes) -> None:
        self._audio.append(pcm)
        self._buffered += len(pcm)
        while self._buffered > BUFFER_BYTES:    # keep the newest audio
            self._buffered -= len(self._audio.popleft())
        self._has_audio.set()

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})

    # ── connection ─────────────────────────────────────────────────────────

    async def _run(self) -> None:
        if not settings.DEEPGRAM_API_KEY:
            logger.error("DEEPGRAM_API_KEY is missing")
            return
        while True:
            started = time.monotonic()
            logger.info(
                f"Deepgram connecting (model={settings.DEEPGRAM_MODEL}, "
                f"language={settings.DEEPGRAM_LANGUAGE}, endpointing={ENDPOINTING_MS}ms)"
            )
            try:
                ws = await _connect()
            except DeepgramRejected as e:
                logger.error(f"Deepgram rejected the connection: {e}. Check the key and credits")
                return
            logger.info(f"Deepgram connected in {time.monotonic() - started:.1f}s ✓")

            self.connected = True
            self._last_message = time.monotonic()
            parts = [
                asyncio.create_task(part(ws))
                for part in (self._send_loop, self._receive_loop, self._watch)
            ]
            try:
                await asyncio.wait(parts, return_when=asyncio.FIRST_COMPLETED)
            finally:
                self.connected = False
                for part in parts:
                    part.cancel()
                _in_background(ws.close())
            await asyncio.gather(*parts, return_exceptions=True)
            logger.warning("Deepgram connection lost — reconnecting")
            await self._end_turn("connection lost", 0.0)
            await asyncio.sleep(0.3)

    async def _send_loop(self, ws) -> None:
        try:
            while True:
                await self._has_audio.wait()
                while self._audio:
                    pcm = self._audio.popleft()
                    self._buffered -= len(pcm)
                    await ws.send(pcm)
                self._has_audio.clear()
        except websockets.ConnectionClosed:
            pass

    async def _watch(self, ws) -> None:
        """End when Deepgram has gone quiet although the connection looks open."""
        while time.monotonic() - self._last_message < STALL_SECONDS:
            await asyncio.sleep(0.5)
        logger.warning(f"No answer from Deepgram for {STALL_SECONDS:.0f}s")

    # ── results ────────────────────────────────────────────────────────────

    async def _call(self, callback: Callable, *args) -> None:
        """An error in one turn must not stop speech recognition for the call."""
        try:
            await callback(*args)
        except Exception:
            logger.exception("Error while handling caller speech")

    async def _end_turn(self, reason: str, silence: float) -> None:
        text, self._pending = self._pending.strip(), ""
        if text:
            logger.info(f"Deepgram: end of turn ({reason}) — '{text}'")
            await self._call(self._on_turn, text, silence)

    async def _handle(self, msg: dict) -> None:
        msg_type = msg.get("type")

        if msg_type == "Results":
            alternatives = msg.get("channel", {}).get("alternatives") or [{}]
            transcript = alternatives[0].get("transcript", "")
            is_final = msg.get("is_final", False)
            ended = is_final and msg.get("speech_final", False)
            words = f"{self._pending} {transcript}".strip()

            if is_final:
                self._pending = words
            if ended:
                await self._end_turn("speech_final", ENDPOINTING_MS / 1000)
            elif transcript:
                await self._call(self._on_speech, words)

        elif msg_type == "UtteranceEnd":
            await self._end_turn("UtteranceEnd", UTTERANCE_END_MS / 1000)

        elif msg_type == "Error":
            logger.error(f"Deepgram server Error: {msg}")

    async def _receive_loop(self, ws) -> None:
        try:
            async for raw in ws:
                self._last_message = time.monotonic()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                await self._handle(msg)
        except websockets.ConnectionClosed as e:
            logger.info(f"Deepgram WS closed: {e}")
