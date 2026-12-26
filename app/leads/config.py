"""
Settings for lead storage and WhatsApp alerts.

Each value is looked up in app.config.settings, then the process environment,
then the .env file in the project root, then the default below.
"""
import os
from pathlib import Path

from app.config import settings

try:
    from dotenv import dotenv_values
except ImportError:
    dotenv_values = None

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILE = PROJECT_ROOT / ".env"
_env_file = dotenv_values(_ENV_FILE) if dotenv_values and _ENV_FILE.is_file() else {}


def _get(name: str, default: str = "") -> str:
    value = getattr(settings, name, None)
    if value is None or value == "":
        value = os.getenv(name) or _env_file.get(name)
    if value is None or value == "":
        value = default
    return str(value).strip()


def _flag(name: str, default: str) -> bool:
    return _get(name, default).lower() in ("1", "true", "yes", "on")


# Vedronix WhatsApp gateway (text endpoint) and its X-API-Key.
WHATSAPP_URL = _get("LEADS_WHATSAPP_URL")
WHATSAPP_KEY = _get("LEADS_WHATSAPP_KEY")
WHATSAPP_TIMEOUT = float(_get("LEADS_WHATSAPP_TIMEOUT", "15"))

# The gateway rejected non-ASCII text on an earlier build. Set to false once
# Hindi text is confirmed to work.
ASCII_ONLY = _flag("LEADS_WHATSAPP_ASCII_ONLY", "true")

# Clinic staff who receive every lead, comma separated.
STAFF_NUMBERS = [n.strip() for n in _get("LEADS_STAFF_NUMBERS").split(",") if n.strip()]

# Also send the caller a confirmation of their appointment request.
NOTIFY_CALLER = _flag("LEADS_NOTIFY_CALLER", "true")

CLINIC_NAME = _get("LEADS_CLINIC_NAME", "Vereda IVF")

# Wait this long before sending, so details added in the next sentences go in
# the same message instead of a second one.
SEND_DELAY = float(_get("LEADS_SEND_DELAY", "5"))
MAX_ATTEMPTS = int(_get("LEADS_MAX_ATTEMPTS", "12"))

_db = Path(_get("LEADS_DB_PATH", "data/leads.db"))
DB_PATH = _db if _db.is_absolute() else PROJECT_ROOT / _db

# Login for the /leads page. The page stays closed until a password is set.
ADMIN_USER = _get("LEADS_ADMIN_USER", "admin")
ADMIN_PASSWORD = _get("LEADS_ADMIN_PASSWORD")

MISSING = [
    name
    for name, value in (
        ("LEADS_WHATSAPP_URL", WHATSAPP_URL),
        ("LEADS_WHATSAPP_KEY", WHATSAPP_KEY),
        ("LEADS_STAFF_NUMBERS", STAFF_NUMBERS),
    )
    if not value
]
