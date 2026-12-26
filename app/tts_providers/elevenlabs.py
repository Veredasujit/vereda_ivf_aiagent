"""ElevenLabs TTS (primary provider). Uses httpx, already a project dependency."""
import asyncio
from contextlib import aclosing
from typing import AsyncIterator

import httpx

from app.tts_providers import settings as cfg

_BASE_URL = "https://api.elevenlabs.io/v1/text-to-speech"


class ElevenLabsError(Exception):
    """ElevenLabs could not produce audio. `cooldown` = seconds to skip it."""

    def __init__(self, message: str, cooldown: float):
        super().__init__(message)
        self.cooldown = cooldown


def _cooldown_for(status: int) -> float:
    if status in (401, 402, 403, 404):
        return 600.0    # bad key, no credits, wrong voice: will not fix itself
    if status == 429:
        return 5.0      # too many parallel requests: clears quickly
    return 30.0         # server errors and rejected requests


class ElevenLabsProvider:
    name = "elevenlabs"

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(3)
        # Keep connections open between turns so each reply skips the TLS setup.
        self._client = httpx.AsyncClient(
            timeout=cfg.ELEVENLABS_TIMEOUT,
            limits=httpx.Limits(max_keepalive_connections=5, keepalive_expiry=120),
        )

    @property
    def configured(self) -> bool:
        return bool(cfg.ELEVENLABS_API_KEY and cfg.ELEVENLABS_VOICE_ID)

    async def warm_up(self) -> None:
        """Open the connection early so the first reply skips the TLS setup."""
        if self.configured:
            try:
                await self._client.get(
                    "https://api.elevenlabs.io/v1/models",
                    headers={"xi-api-key": cfg.ELEVENLABS_API_KEY},
                )
            except httpx.HTTPError:
                pass    # convert() reports real problems

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        """
        Yield raw 16-bit mono PCM while ElevenLabs is still generating it.
        Raises ElevenLabsError; ELEVENLABS_TIMEOUT caps the wait for each piece.
        """
        async with self._semaphore:
            started = False
            rest = b""
            try:
                async with self._client.stream(
                    "POST", f"{_BASE_URL}/{cfg.ELEVENLABS_VOICE_ID}/stream", **self._body(text)
                ) as response:
                    if response.status_code != 200:
                        await response.aread()
                        raise ElevenLabsError(
                            f"HTTP {response.status_code}: {response.text[:300]}",
                            _cooldown_for(response.status_code),
                        )
                    async with aclosing(response.aiter_bytes()) as pieces:
                        async for piece in pieces:
                            piece = rest + piece
                            whole = len(piece) - len(piece) % 2    # whole samples only
                            piece, rest = piece[:whole], piece[whole:]
                            if piece:
                                started = True
                                yield piece
            except httpx.TimeoutException as exc:
                raise ElevenLabsError(
                    f"no audio for {cfg.ELEVENLABS_TIMEOUT}s", 30.0
                ) from exc
            except httpx.HTTPError as exc:
                raise ElevenLabsError(
                    f"network error: {type(exc).__name__}: {exc}", 30.0
                ) from exc
            if not started:
                raise ElevenLabsError("empty audio", 30.0)

    async def convert(self, text: str, timeout: float) -> bytes:
        """Return the complete PCM for one sentence, or raise ElevenLabsError."""
        async with self._semaphore:
            try:
                # wait_for caps the whole request; httpx only caps each read.
                response = await asyncio.wait_for(self._request(text, timeout), timeout)
            except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
                raise ElevenLabsError(f"no answer within {timeout}s", 30.0) from exc
            except httpx.HTTPError as exc:
                raise ElevenLabsError(
                    f"network error: {type(exc).__name__}: {exc}", 30.0
                ) from exc

        if response.status_code != 200:
            raise ElevenLabsError(
                f"HTTP {response.status_code}: {response.text[:300]}",
                _cooldown_for(response.status_code),
            )

        audio = response.content
        audio = audio[: len(audio) - len(audio) % 2]    # whole 16-bit samples only
        if not audio:
            raise ElevenLabsError("empty audio", 30.0)
        return audio

    async def _request(self, text: str, timeout: float) -> httpx.Response:
        return await self._client.post(
            f"{_BASE_URL}/{cfg.ELEVENLABS_VOICE_ID}", timeout=timeout, **self._body(text)
        )

    @staticmethod
    def _body(text: str) -> dict:
        return {
            "params": {"output_format": f"pcm_{cfg.SAMPLE_RATE}"},
            "headers": {"xi-api-key": cfg.ELEVENLABS_API_KEY},
            "json": {
                "text": text,
                "model_id": cfg.ELEVENLABS_MODEL,
                "language_code": cfg.ELEVENLABS_LANGUAGE,
                "apply_text_normalization": cfg.ELEVENLABS_TEXT_NORMALIZATION,
                "voice_settings": {
                    "stability": 0.5,
                    "similarity_boost": 0.75,
                    "speed": cfg.ELEVENLABS_SPEED,
                },
            },
        }
