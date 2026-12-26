"""
ElevenLabs settings.

Each value is looked up in app.config.settings, then the process environment,
then the .env file in the project root, then falls back to the default below.
So the ElevenLabs keys work from .env without any change in app/config.py.
"""
import os
from pathlib import Path

from app.config import settings

try:
    from dotenv import dotenv_values
except ImportError:
    dotenv_values = None

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
_env_file = dotenv_values(ENV_FILE) if dotenv_values and ENV_FILE.is_file() else {}


def _get(name: str, default: str = "") -> str:
    value = getattr(settings, name, None)
    if value is None or value == "":
        value = os.getenv(name) or _env_file.get(name)
    if value is None or value == "":
        value = default
    return str(value).strip()


ELEVENLABS_API_KEY = _get("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = _get("ELEVENLABS_VOICE_ID")
ELEVENLABS_MODEL = _get("ELEVENLABS_MODEL", "eleven_flash_v2_5")
ELEVENLABS_LANGUAGE = _get("ELEVENLABS_LANGUAGE", "hi")
ELEVENLABS_SPEED = float(_get("ELEVENLABS_SPEED", "1.1"))

# auto | on | off. "on" reads numbers better but adds some latency.
ELEVENLABS_TEXT_NORMALIZATION = _get("ELEVENLABS_TEXT_NORMALIZATION", "auto")

# Max seconds to wait for one sentence before Sarvam takes over.
ELEVENLABS_TIMEOUT = float(_get("ELEVENLABS_TIMEOUT", "4"))

# Must equal the rate the phone stream and browser client already use.
SAMPLE_RATE = int(settings.SARVAM_SAMPLE_RATE)

# Names of required values that are still empty (used in the startup warning).
MISSING = [
    name
    for name, value in (
        ("ELEVENLABS_API_KEY", ELEVENLABS_API_KEY),
        ("ELEVENLABS_VOICE_ID", ELEVENLABS_VOICE_ID),
    )
    if not value
]
