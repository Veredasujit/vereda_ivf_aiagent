"""Phone number clean-up and WhatsApp message text."""
import re
from datetime import datetime, timedelta, timezone

from app.leads import config
from app.prompt import CLINIC

_IST = timezone(timedelta(hours=5, minutes=30))

_TITLES = {
    "book_appointment": "New appointment request",
    "register_patient_inquiry": "New patient inquiry",
    "schedule_callback": "Callback requested",
    "international_patient_inquiry": "International patient inquiry",
    "escalate_to_human": "URGENT: caller needs a human",
}

_LABELS = {
    "city": "City",
    "country": "Country",
    "concern": "Concern",
    "inquiry_type": "Inquiry type",
    "treatment_interest": "Treatment",
    "branch": "Branch",
    "preferred_date": "Preferred date",
    "preferred_time": "Preferred time",
    "travel_timeline": "Travel plan",
    "first_visit": "First visit",
    "existing_patient": "Existing patient",
    "priority": "Priority",
    "reason": "Reason",
    "notes": "Notes",
}


# ── phone numbers ──────────────────────────────────────────────────────────

def norm_phone(number) -> str:
    """Country code + number, digits only. Empty if it is not a phone number."""
    digits = re.sub(r"\D", "", str(number or ""))
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = "91" + digits
    return digits if 11 <= len(digits) <= 15 else ""


def _show_phone(number) -> str:
    digits = norm_phone(number)
    return f"+{digits}" if digits else str(number or "Unknown")


# ── ASCII ──────────────────────────────────────────────────────────────────
# Hindi is written in Roman letters rather than dropped, so a name given in
# Devanagari still reaches the staff.

_CONSONANTS = dict(zip(
    "कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसह",
    "k kh g gh n ch chh j jh n t th d dh n t th d dh n p ph b bh m y r l v sh sh s h".split(),
))
_NUKTA = {"क": "q", "ख": "kh", "ग": "g", "ज": "z", "ड": "r", "ढ": "rh", "फ": "f", "य": "y"}
_VOWELS = dict(zip("अआइईउऊऋएऐओऔऑऍ", "a aa i ee u oo ri e ai o au o e".split()))
_SIGNS = dict(zip("ािीुूृेैोौॉॅ", "a i i u u ri e ai o au o e".split()))
_NASALS = {"ं", "ँ", "ः"}
_OTHER = {
    "ं": "n", "ँ": "n", "ः": "h", "।": ".", "ॐ": "om", "₹": "Rs ",
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", "\u00a0": " ",
    **{chr(0x966 + n): str(n) for n in range(10)},
}


def to_ascii(text: str) -> str:
    # Letters like za and fa can be one code point: split into base + dot.
    for code, base in zip(range(0x958, 0x960), "कखगजडढफय"):
        text = text.replace(chr(code), base + "\u093c")

    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch in _CONSONANTS:
            sound = _CONSONANTS[ch]
            i += 1
            if text[i:i + 1] == "\u093c":
                sound = _NUKTA.get(ch, sound)
                i += 1
            following = text[i:i + 1]
            if following == "्":
                i += 1
            elif following in _SIGNS:
                sound += _SIGNS[following]
                i += 1
            elif following in _CONSONANTS or following in _NASALS:
                sound += "a"
            out.append(sound)
            continue
        out.append(_VOWELS.get(ch) or _OTHER.get(ch) or ch)
        i += 1
    return "".join(out).encode("ascii", "ignore").decode("ascii")


def _clean(text: str) -> str:
    return (to_ascii(text) if config.ASCII_ONLY else text).strip()


# ── messages ───────────────────────────────────────────────────────────────

def staff_message(lead: dict, updated: bool) -> str:
    details = lead["details"]
    title = _TITLES.get(lead["lead_type"], "New lead")
    lines = [
        f"*{'UPDATED: ' if updated else ''}{title}*",
        config.CLINIC_NAME,
        "",
        f"Name: {lead['name'] or 'Not given'}",
        f"Phone: {_show_phone(lead['phone'])}",
    ]
    if norm_phone(lead["caller_number"]) != norm_phone(lead["phone"]):
        lines.append(f"Called from: {_show_phone(lead['caller_number'])}")

    for key, label in _LABELS.items():
        value = details.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, bool):
            value = "Yes" if value else "No"
        lines.append(f"{label}: {value}")

    when = datetime.fromtimestamp(lead["updated_at"], _IST)
    lines += ["", when.strftime("%d %b %Y, %I:%M %p")]
    return _clean("\n".join(lines))


def caller_message(lead: dict, updated: bool) -> str:
    """Appointment request confirmation for the caller."""
    # The phone may be shared at home, so this never mentions the concern.
    details = lead["details"]
    name = f" {lead['name']}" if lead["name"] else ""
    lines = [
        f"Namaste{name} ji,",
        f"Your appointment request at {config.CLINIC_NAME} has been "
        f"{'updated' if updated else 'received'}.",
        "",
    ]
    for key in ("preferred_date", "preferred_time", "branch"):
        if details.get(key):
            lines.append(f"{_LABELS[key]}: {details[key]}")
    lines += [
        "",
        "This is a demo, so no real appointment has been made."
        if CLINIC["demo"]
        else "This is a request, not a confirmed booking. Our team will call you to confirm.",
    ]
    return _clean("\n".join(lines))
