"""Sarvam TTS (fallback provider). Same request as the original app/tts.py."""
import asyncio
import base64
import inspect
import logging

from sarvamai import AsyncSarvamAI

from app.config import settings
from app.tts_providers.settings import SAMPLE_RATE

logger = logging.getLogger("urvi.tts")

_client = AsyncSarvamAI(api_subscription_key=settings.SARVAM_API_KEY)

# Older sarvamai releases call this argument target_language_code, newer ones
# language_code. Use whichever the installed version accepts.
_LANGUAGE_ARG = (
    "language_code"
    if "language_code" in inspect.signature(_client.text_to_speech.convert).parameters
    else "target_language_code"
)


class SarvamProvider:
    name = "sarvam"

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(3)

    async def convert(self, text: str) -> bytes:
        """Return raw 16-bit mono PCM for one sentence."""
        async with self._semaphore:
            try:
                response = await _client.text_to_speech.convert(
                    text=text,
                    speaker=settings.SARVAM_SPEAKER,
                    model=settings.SARVAM_TTS_MODEL,
                    speech_sample_rate=SAMPLE_RATE,
                    output_audio_codec="linear16",
                    pace=1.1,
                    **{_LANGUAGE_ARG: settings.SARVAM_LANGUAGE},
                )
            except Exception:
                logger.exception("Sarvam TTS conversion failed: %s", text[:100])
                raise

        audio = b"".join(base64.b64decode(item) for item in response.audios)
        if not audio:
            logger.warning("Sarvam returned empty audio")
        return audio
