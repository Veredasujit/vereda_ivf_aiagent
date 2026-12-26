"""
Shared media session — ONE code path for BOTH transports:

    Teler (phone)  →  WS /media-stream   ┐
                                          ├── run_media_session()
    Browser (test) →  WS /browser-stream ┘

The browser client (app/browser_client.html) speaks the EXACT Teler
WebSocket protocol (start / audio / clear / ping messages, PCM16 8 kHz
base64), so any change to the agent, prompt, STT or TTS automatically
applies to both — nothing transport-specific lives outside this file's
`source` label.

GREETING FIX (clipped "Namaskar" bug):
  1. wait for the FIRST inbound audio frame (proof the path is live),
     with a 1.5 s fallback timeout after 'start'
  2. extra GREETING_DELAY_SECONDS warm-up + 1 s leading silence

TURNS (fast replies):
  - each reply runs as its own task, so speech recognition never stops
  - the reply starts after a short pause; if the caller goes on talking before
    any audio is out, it is dropped and the complete sentence is answered
  - the GREETING cannot be interrupted; replies can, by two or more words
  - the server sends audio faster than it plays, so `playing_until` tracks when
    the caller will really have heard it (interruptions, hanging up)

BROWSER TRANSCRIPT:
  For source == "browser" only, live {type:"transcript"} events are sent
  to the test UI so the conversation appears on screen. Teler phone calls
  never receive these events.
"""
import asyncio
import base64
import json
import logging
import time
from contextlib import aclosing

from fastapi import WebSocket, WebSocketDisconnect

from app.agent import UrvaraAgent, warm_up
from app.prompt import CALL_BACK_REPLY, CANNOT_HEAR_REPLY
from app.notifier import send_call_notification, send_caller_thankyou
from app.tts import SarvamTTS, BURST_CHUNKS, CHUNK_SLEEP, SILENCE_CHUNK_B64
from app.config import settings
from app import crm

logger = logging.getLogger("urvi.session")

GREETING_FALLBACK_SECONDS = 1.5   # play greeting anyway if no audio frame arrives
BYTES_PER_SECOND = 16000          # PCM16 mono 8 kHz
HEARING_WARN_AFTER = 5.0          # no speech recognition: say so
HEARING_GIVE_UP_AFTER = 25.0      # still none: arrange a call back and end the call
BARGE_IN_GRACE = 0.7              # no interruption right after a reply starts
RESUME_TIMEOUT = 2.0              # answer anyway if a resumed sentence never ends
FINISH_TIMEOUT = 8.0              # let a booking finish after the caller hangs up

# Said while listening, not to interrupt.
_ACKNOWLEDGEMENTS = {
    "हाँ", "हां", "जी", "जी हाँ", "जी हां", "अच्छा", "ठीक है", "हम्म", "ओके",
    "ok", "okay", "yes", "hmm", "haan", "ji", "achha", "right",
}


async def run_media_session(
    websocket: WebSocket,
    call_id: str,
    call_state: dict,
    greeting_text: str,
    greeting_chunks: list[str],
    source: str = "teler",
) -> None:
    """Run one full call session over an already-accepted WebSocket."""
    from app.stt import DeepgramSTT

    call_state.setdefault("started_at", time.time())
    call_state.setdefault("transcript", [])
    call_state["source"] = source

    agent = UrvaraAgent(call_id=call_id, call_state=call_state)
    tts   = SarvamTTS()

    chunk_id_counter  = 0
    ws_closed         = False
    first_audio_event = asyncio.Event()


    playing_until = 0.0                     # when the sent audio has been heard
    turn_task: asyncio.Task | None = None   # the reply in progress
    turn_text     = ""                      # what the caller said in this turn
    turn_heard_at = 0.0                     # when its first audio went out, 0 = not yet
    carry         = ""                      # start of a sentence the caller resumed
    resume_timer: asyncio.Task | None = None

    async def send_audio(audio_b64: str):
        nonlocal chunk_id_counter, playing_until, ws_closed
        if ws_closed:
            return
        chunk_id_counter += 1
        try:
            await websocket.send_text(json.dumps({
                "type":      "audio",
                "audio_b64": audio_b64,
                "chunk_id":  chunk_id_counter,
            }))
        except (RuntimeError, WebSocketDisconnect):
            ws_closed = True
            return
        seconds = len(audio_b64) * 3 / 4 / BYTES_PER_SECOND
        playing_until = max(playing_until, time.monotonic()) + seconds

    async def clear_buffer():
        nonlocal playing_until
        playing_until = 0.0
        if ws_closed:
            return
        try:
            await websocket.send_text(json.dumps({"type": "clear"}))
        except (RuntimeError, WebSocketDisconnect):
            pass

    async def send_transcript_event(role: str, text: str):
        """Live transcript for the browser test UI only — never sent to Teler."""
        if source != "browser" or ws_closed:
            return
        try:
            await websocket.send_text(json.dumps({"type": "transcript", "role": role, "text": text}))
        except Exception:
            pass

    # ── turns ──────────────────────────────────────────────────────────────

    async def log_line(role: str, text: str):
        logger.info(f"[{call_id}] {role.upper()}: {text}")
        call_state["transcript"].append({"role": role, "text": text, "t": time.time()})
        await send_transcript_event(role, text)

    async def run_turn(text: str, silent_since: float):
        """Answer one caller turn, from the model to the last audio chunk."""
        nonlocal turn_heard_at
        said: list[str] = []

        async def sentences():
            async with aclosing(agent.respond(text)) as reply:
                async for sentence in reply:
                    said.append(sentence)
                    yield sentence

        try:
            async with aclosing(tts.stream_sentences(sentences())) as audio:
                async for chunk in audio:
                    if not turn_heard_at:
                        if greeting_task is not None:    # never mix with the greeting
                            await asyncio.wait({greeting_task})
                        turn_heard_at = time.monotonic()
                        logger.info(
                            f"[{call_id}] RESPONSE TIME {turn_heard_at - silent_since:.2f}s "
                            "(caller silent → first audio)"
                        )
                        await log_line("caller", text)
                    await send_audio(chunk)
        except Exception:
            logger.exception(f"[{call_id}] Reply failed")
        finally:
            if turn_heard_at and said:
                await log_line("urvi", " ".join(said))
            elif agent.saved:
                await log_line("caller", text)

        if agent.should_hangup and not ws_closed:
            await asyncio.sleep(max(0.0, playing_until - time.monotonic()) + 0.5)
            logger.info(f"[{call_id}] Hangup requested — closing")
            try:
                await websocket.close()
            except RuntimeError:
                pass    # the caller hung up first

    async def stop_turn() -> str:
        """
        Stop the current reply. Returns the caller's words when nothing was heard
        yet, so they can be answered together with what comes next.
        """
        nonlocal turn_task
        if turn_task is None:
            return ""
        running = not turn_task.done()
        if running:
            while agent.busy:    # never cut a booking while it is being saved
                await asyncio.sleep(0.02)
            turn_task.cancel()
            await asyncio.wait({turn_task})
        turn_task = None

        if turn_heard_at:
            if time.monotonic() < playing_until:
                logger.info(f"[{call_id}] Reply interrupted by the caller")
                await clear_buffer()
            return ""
        if running and not agent.saved:
            agent.discard_turn()
            return turn_text
        return ""

    def start_turn(text: str, silence: float):
        nonlocal turn_task, turn_text, turn_heard_at
        turn_text = text
        turn_heard_at = 0.0
        agent.start_turn()
        turn_task = asyncio.create_task(run_turn(text, time.monotonic() - silence))

    def set_resume_timer(active: bool):
        nonlocal resume_timer
        if resume_timer is not None:
            resume_timer.cancel()
            resume_timer = None
        if active:
            resume_timer = asyncio.create_task(resume_timeout())

    async def resume_timeout():
        nonlocal carry, resume_timer
        await asyncio.sleep(RESUME_TIMEOUT)
        resume_timer = None
        text, carry = carry, ""
        if text:
            start_turn(text, RESUME_TIMEOUT)

    async def on_turn(text: str, silence: float):
        """The caller finished speaking."""
        nonlocal carry
        set_resume_timer(False)
        words = text.strip(" .,!?।").lower()
        if (
            turn_heard_at
            and playing_until - time.monotonic() > 1.5
            and words in _ACKNOWLEDGEMENTS
        ):
            logger.info(f"[{call_id}] '{text}' while speaking — not an interruption")
            return
        earlier = f"{carry} {await stop_turn()}".strip()
        carry = ""
        start_turn(f"{earlier} {text}".strip(), silence)

    async def on_speech(text: str):
        """The caller is speaking right now."""
        nonlocal carry
        if carry:
            set_resume_timer(True)
        elif turn_task is not None and not turn_task.done() and not turn_heard_at:
            if not agent.busy and not agent.saved:
                carry = await stop_turn()
                if carry:
                    logger.info(f"[{call_id}] Caller continued — waiting for the full sentence")
                    set_resume_timer(True)
        elif (
            turn_heard_at
            and time.monotonic() < playing_until
            and time.monotonic() - turn_heard_at > BARGE_IN_GRACE
            and len(text.split()) >= 2
            and text.strip(" .,!?।").lower() not in _ACKNOWLEDGEMENTS
        ):
            await stop_turn()

    async def say(text: str):
        """Speak a fixed line that is not an answer from the model."""
        if greeting_task is not None:
            await asyncio.wait({greeting_task})
        await log_line("urvi", text)
        async for chunk in tts.synthesise_stream(text):
            await send_audio(chunk)

    async def watch_hearing():
        """Tell the caller when they cannot be heard, instead of staying silent."""
        down_since = time.monotonic()
        warned = False
        while not ws_closed:
            await asyncio.sleep(0.5)
            if stt.connected:
                down_since, warned = time.monotonic(), False
                continue
            down = time.monotonic() - down_since
            try:
                if down > HEARING_WARN_AFTER and not warned:
                    warned = True
                    logger.error(f"[{call_id}] Speech recognition is down, telling the caller")
                    await say(CANNOT_HEAR_REPLY)
                elif down > HEARING_GIVE_UP_AFTER:
                    logger.error(f"[{call_id}] Speech recognition did not come back, ending the call")
                    await agent.request_callback("Technical problem: the caller could not be heard")
                    await say(CALL_BACK_REPLY)
                    await asyncio.sleep(max(0.0, playing_until - time.monotonic()) + 0.5)
                    await websocket.close()
                    return
            except Exception:
                logger.exception(f"[{call_id}] Could not tell the caller")
                if down > HEARING_GIVE_UP_AFTER:
                    return

    async def ping_loop():
        try:
            while not ws_closed:
                await asyncio.sleep(20)
                if ws_closed:
                    break
                try:
                    await websocket.send_text(json.dumps({"type": "ping"}))
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    # ── greeting ───────────────────────────────────────────────────────────

    async def play_cached(chunks: list[str]):
        """Play pre-cached audio: burst first chunks, then pace."""
        for i, chunk_b64 in enumerate(chunks):
            await send_audio(chunk_b64)
            if i >= BURST_CHUNKS:
                await asyncio.sleep(CHUNK_SLEEP)

    greeting_task: asyncio.Task | None = None
    greeting_done = False

    async def play_greeting():
        """Greet only when the audio path is confirmed live (or after fallback)."""
        nonlocal greeting_done
        if greeting_done:
            return
        try:
            await asyncio.wait_for(first_audio_event.wait(), timeout=GREETING_FALLBACK_SECONDS)
            trigger = "first audio frame"
        except asyncio.TimeoutError:
            trigger = f"{GREETING_FALLBACK_SECONDS}s fallback"
        # extra warm-up: carrier may bridge caller audio slightly AFTER
        # the first frames arrive — wait a beat so word #1 is never eaten
        await asyncio.sleep(settings.GREETING_DELAY_SECONDS)
        if greeting_done or ws_closed:
            return
        greeting_done = True
        logger.info(f"[{call_id}] Greeting starts (trigger={trigger})")
        await log_line("urvi", greeting_text)
        if greeting_chunks:
            # leading silence chunks warm up the codec path → no clipped words
            await play_cached([SILENCE_CHUNK_B64, SILENCE_CHUNK_B64] + greeting_chunks)
        else:
            async for chunk in tts.synthesise_stream(greeting_text):
                await send_audio(chunk)

    stt = DeepgramSTT(on_turn, on_speech)
    stt.start()
    hearing_task  = asyncio.create_task(watch_hearing())
    ping_task     = asyncio.create_task(ping_loop())
    warm_up_task  = asyncio.gather(warm_up(), tts.warm_up())

    try:
        async for message in websocket.iter_text():
            try:
                msg = json.loads(message)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type")

            if msg_type == "start":
                data = msg.get("data", {})
                logger.info(f"[{call_id}] Stream started ({source}): {data}")
                call_state.setdefault("stream_id", msg.get("stream_id"))
                call_state.setdefault("stream_start", time.time())
                if greeting_task is None:
                    greeting_task = asyncio.create_task(play_greeting())

            elif msg_type == "audio":
                audio_b64 = msg.get("data", {}).get("audio_b64", "")
                if audio_b64:
                    if not first_audio_event.is_set():
                        first_audio_event.set()
                        # browser client may skip 'start' — greet on first audio too
                        if greeting_task is None:
                            greeting_task = asyncio.create_task(play_greeting())
                    stt.send(base64.b64decode(audio_b64))

    except WebSocketDisconnect:
        logger.info(f"[{call_id}] WebSocket disconnected ({source})")
    except RuntimeError:
        # socket already closed by hangup_call — clean exit, not an error
        logger.info(f"[{call_id}] Socket closed after hangup ({source})")
    except Exception as e:
        logger.exception(f"[{call_id}] Unhandled error: {e}")
    finally:
        ws_closed = True
        ping_task.cancel()
        warm_up_task.cancel()
        set_resume_timer(False)
        if greeting_task is not None and not greeting_task.done():
            greeting_task.cancel()
        hearing_task.cancel()
        await stt.close()
        # The caller may hang up right after saying "yes": still save the booking.
        if carry:
            start_turn(carry, 0.0)
        if turn_task is not None and not turn_task.done():
            await asyncio.wait({turn_task}, timeout=FINISH_TIMEOUT)
            turn_task.cancel()
        call_state.setdefault("stream_end", time.time())
        duration      = round(time.time() - call_state.get("started_at", time.time()), 1)
        caller_number = call_state.get("from_number") or call_state.get("to_number", "Unknown")
        logger.info(f"[{call_id}] Bridge closed ({source}). Duration={duration}s  Leads: {len(call_state.get('leads', []))}")

        async def _fallback_complete():
            await asyncio.sleep(15)
            if not call_state.get("crm_completed_sent"):
                call_state["crm_completed_sent"] = True
                call_state.setdefault("status", "completed")
                call_state.setdefault("hangup_time", time.time())
                call_state["finished_at"] = time.time()
                await crm.push("call.completed", call_state)
            if source == "teler" and not call_state.get("notified"):
                call_state["notified"] = True
                await send_call_notification(caller_number=caller_number, duration_seconds=duration)
            if (
                source == "teler"
                and not call_state.get("thankyou_sent")
                and call_state.get("direction") == "inbound"
                and call_state.get("from_number")
            ):
                call_state["thankyou_sent"] = True
                await send_caller_thankyou(caller_number=call_state["from_number"])

        asyncio.create_task(_fallback_complete())