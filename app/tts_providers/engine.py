"""
Fallback logic: ElevenLabs first, Sarvam when ElevenLabs fails.

After a failure ElevenLabs is skipped for a short cooldown, so callers do not
wait for the timeout again on every sentence. It is retried automatically.
"""
import asyncio
import logging
import time
from contextlib import aclosing
from typing import AsyncIterator

from app.tts_providers import settings as cfg
from app.tts_providers.elevenlabs import ElevenLabsError, ElevenLabsProvider
from app.tts_providers.sarvam import SarvamProvider

logger = logging.getLogger("urvi.tts")

# The greeting is made once at startup, when nobody is waiting on the line. A
# short limit here left it in Sarvam's voice and the replies in ElevenLabs'.
_GREETING_TIMEOUT = 25.0


class FallbackSynthesizer:

    def __init__(self) -> None:
        self.primary = ElevenLabsProvider()
        self.fallback = SarvamProvider()
        self._skip_primary_until = 0.0

        if self.primary.configured:
            logger.info("TTS: ElevenLabs first, Sarvam as fallback")
        else:
            logger.warning(
                "Missing %s (looked in app/config.py, environment and %s). "
                "Using Sarvam only",
                ", ".join(cfg.MISSING),
                cfg.ENV_FILE,
            )

    def primary_available(self) -> bool:
        return self.primary.configured and time.monotonic() >= self._skip_primary_until

    def _primary_failed(self, exc: ElevenLabsError) -> None:
        self._skip_primary_until = max(
            self._skip_primary_until, time.monotonic() + exc.cooldown
        )
        logger.warning(
            "ElevenLabs failed (%s). Using Sarvam, retry in %.0fs", exc, exc.cooldown
        )

    async def stream(self, text: str, use_primary: bool = True) -> AsyncIterator[tuple[bytes, str]]:
        """
        Speak one sentence. Yields (pcm piece, provider name) as audio arrives.
        Raises only if Sarvam fails as well.
        """
        if not text or not text.strip():
            return

        started = time.monotonic()
        heard = False

        if use_primary and self.primary_available():
            try:
                async with aclosing(self.primary.stream(text)) as pieces:
                    async for piece in pieces:
                        if not heard:
                            heard = True
                            logger.info(
                                "TTS elevenlabs first audio in %.0fms",
                                (time.monotonic() - started) * 1000,
                            )
                        yield piece, self.primary.name
                return
            except ElevenLabsError as exc:
                self._primary_failed(exc)
                if heard:
                    return    # partly spoken already: do not say it twice

        started = time.monotonic()
        audio = await self.fallback.convert(text)
        logger.info("TTS sarvam ok in %.0fms", (time.monotonic() - started) * 1000)
        if audio:
            yield audio, self.fallback.name

    async def convert_all(self, sentences: list[str]) -> bytes:
        """
        Convert several sentences in parallel with ONE provider, so a cached
        greeting never mixes two voices.
        """
        if self.primary_available():
            results = await asyncio.gather(
                *(self.primary.convert(s, _GREETING_TIMEOUT) for s in sentences), return_exceptions=True
            )
            errors = [r for r in results if isinstance(r, BaseException)]
            if not errors:
                return b"".join(results)
            for error in errors:
                if not isinstance(error, ElevenLabsError):
                    raise error
            self._primary_failed(max(errors, key=lambda e: e.cooldown))

        return b"".join(
            await asyncio.gather(*(self.fallback.convert(s) for s in sentences))
        )


# One shared instance, so every call shares the same cooldown state.
synthesizer = FallbackSynthesizer()
