"""
Text to speech for Urvi: ElevenLabs first, Sarvam as fallback.

This file splits sentences, chunks PCM and paces the stream.
The providers and the fallback logic live in app/tts_providers/.
"""
import asyncio
import base64
import logging
import re
from contextlib import aclosing
from typing import AsyncIterator

from app.tts_providers import synthesizer

logger = logging.getLogger("urvi.tts")


# ==================================================
# AUDIO CONFIGURATION
# ==================================================

CHUNK_BYTES = 8000
BURST_CHUNKS = 4
CHUNK_SLEEP = 0.42

SILENCE_BYTES = bytes(CHUNK_BYTES)

SILENCE_CHUNK_B64 = base64.b64encode(
    SILENCE_BYTES
).decode("ascii")


# ==================================================
# SENTENCE SPLITTING
# ==================================================

_SENT_SPLIT = re.compile(r"(?<=[.!?।])\s+")


def split_sentences(text: str) -> list[str]:
    """Split text into individual speakable sentences."""

    text = text.strip()

    if not text:
        return []

    sentences = [
        sentence.strip()
        for sentence in _SENT_SPLIT.split(text)
        if sentence.strip()
    ]

    return sentences or [text]


# ==================================================
# PCM AUDIO HELPERS
# ==================================================

def chunk_pcm(audio: bytes) -> list[bytes]:
    """Split PCM audio into fixed-size chunks."""

    if not audio:
        return []

    return [
        audio[index:index + CHUNK_BYTES]
        for index in range(0, len(audio), CHUNK_BYTES)
    ]


def encode_chunks(chunks: list[bytes]) -> list[str]:
    """Convert PCM chunks into Base64 strings."""

    return [
        base64.b64encode(chunk).decode("ascii")
        for chunk in chunks
    ]


# ==================================================
# TTS ENGINE
# ==================================================

class UrviTTS:
    """ElevenLabs with automatic Sarvam fallback."""

    # ------------------------------------------------
    # COMPLETE AUDIO SYNTHESIS
    # ------------------------------------------------

    async def synthesise(self, text: str) -> bytes:
        """Generate complete PCM audio, all in one voice."""

        sentences = split_sentences(text)

        if not sentences:
            return b""

        return await synthesizer.convert_all(sentences)

    # ------------------------------------------------
    # BASE64 CHUNK SYNTHESIS
    # ------------------------------------------------

    async def synthesise_b64_chunks(
        self,
        text: str
    ) -> list[str]:
        """Generate Base64 audio chunks for greeting cache."""

        audio = await self.synthesise(text)

        return encode_chunks(chunk_pcm(audio))

    # ------------------------------------------------
    # STREAM AUDIO
    # ------------------------------------------------

    async def warm_up(self) -> None:
        """Open the TTS connection before the first reply needs it."""

        await synthesizer.primary.warm_up()

    async def stream_sentences(
        self,
        sentences: AsyncIterator[str]
    ) -> AsyncIterator[str]:
        """
        Speak sentences as they arrive. Audio goes out while ElevenLabs is still
        generating it, and the next sentence is prepared while this one is sent.
        """

        ready: asyncio.Queue = asyncio.Queue()

        async def produce() -> None:
            use_primary = True
            try:
                async with aclosing(sentences):
                    async for sentence in sentences:
                        buffer = b""
                        speech = synthesizer.stream(sentence, use_primary=use_primary)
                        async with aclosing(speech):
                            async for piece, provider in speech:
                                # Once Sarvam has spoken, keep its voice.
                                if provider == synthesizer.fallback.name:
                                    use_primary = False
                                buffer += piece
                                while len(buffer) >= CHUNK_BYTES:
                                    ready.put_nowait(buffer[:CHUNK_BYTES])
                                    buffer = buffer[CHUNK_BYTES:]
                        if buffer:
                            ready.put_nowait(buffer)
            except Exception as exc:
                ready.put_nowait(exc)
            else:
                ready.put_nowait(None)

        producer = asyncio.create_task(produce())
        sent = 0

        try:
            while True:
                item = await ready.get()

                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item

                if sent and sent % BURST_CHUNKS == 0:
                    await asyncio.sleep(CHUNK_SLEEP)
                sent += 1

                yield base64.b64encode(item).decode("ascii")
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def stream(
        self,
        text: str
    ) -> AsyncIterator[str]:
        """Generate and stream Base64 PCM audio chunks for a complete text."""

        async def sentences() -> AsyncIterator[str]:
            for sentence in split_sentences(text):
                yield sentence

        async with aclosing(self.stream_sentences(sentences())) as audio:
            async for audio_chunk_b64 in audio:
                yield audio_chunk_b64

    # ------------------------------------------------
    # SESSION.PY COMPATIBILITY
    # ------------------------------------------------

    async def synthesise_stream(
        self,
        text: str
    ) -> AsyncIterator[str]:
        """
        Compatibility method used by app/session.py.

        Returns Base64-encoded PCM chunks.
        """

        async for audio_chunk_b64 in self.stream(text):
            yield audio_chunk_b64


# main.py (and possibly session.py) import this name, so it is kept as an alias.
SarvamTTS = UrviTTS


# ==================================================
# SHARED INSTANCE
# ==================================================

tts = UrviTTS()

tts_engine = tts


# ==================================================
# MODULE-LEVEL HELPERS
# ==================================================

async def synthesise_b64_chunks(
    text: str
) -> list[str]:
    """Generate cached greeting audio."""

    return await tts.synthesise_b64_chunks(text)


async def stream_tts(
    text: str
) -> AsyncIterator[str]:
    """Stream audio chunks."""

    async for chunk in tts.synthesise_stream(text):
        yield chunk
