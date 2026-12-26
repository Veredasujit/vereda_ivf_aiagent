"""
WhatsApp notifications via Interakt for Urvi AI Receptionist — Urvara Fertility Centre, Lucknow.

Functions:
  send_call_notification()     — fires on call end → ADMIN (ai_agent_call_alert template)
  send_callback_notification() — fires on callback request → ADMIN (callback template)
  send_caller_thankyou()       — fires on call end → CALLER (urvara_call_received template)

urvara_call_received template variables:
  {{1}} — caller's own phone number
  {{2}} — call date & time (IST)
  {{3}} — clinic contact number for changes
"""
import logging
from datetime import datetime, timezone, timedelta

import httpx

from app.config import settings

logger = logging.getLogger("urvi.notifier")

INTERAKT_SEND_URL = "https://api.interakt.ai/v1/public/message/"
IST = timedelta(hours=5, minutes=30)


def _ist_time_str() -> str:
    """Return current IST time as a readable string, e.g. '03:45 PM IST'."""
    now_ist = datetime.now(timezone.utc) + IST
    return now_ist.strftime("%I:%M %p IST")


def _ist_date_time_str() -> str:
    """Return current IST date+time, e.g. '12 June, 12:21 PM'."""
    now_ist = datetime.now(timezone.utc) + IST
    return now_ist.strftime("%d %B, %I:%M %p")


async def _send_interakt(payload: dict, label: str) -> None:
    """Internal helper — POST to Interakt and log result."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                INTERAKT_SEND_URL,
                headers={
                    "Authorization": f"Basic {settings.INTERAKT_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )

        if resp.status_code in (200, 201):
            logger.info(f"✅ WhatsApp [{label}] sent — {resp.status_code}: {resp.text}")
        else:
            logger.warning(f"Interakt [{label}] returned {resp.status_code}: {resp.text}")

    except Exception as e:
        logger.error(f"Failed to send WhatsApp [{label}]: {e}")


async def send_call_notification(caller_number: str, duration_seconds: float) -> None:
    """
    Send call-end notification to admin.
    Controlled by IS_WHATSAPP_NOTIFICATION_ACTIVE in .env.
    """
    if not settings.IS_WHATSAPP_NOTIFICATION_ACTIVE:
        logger.debug("Call notification disabled — skipping.")
        return

    if not settings.INTERAKT_API_KEY:
        logger.warning("INTERAKT_API_KEY not set — cannot send call notification.")
        return

    admin_raw    = settings.WHATSAPP_ADMIN_NUMBER.lstrip("+")
    country_code = admin_raw[:2]
    phone_number = admin_raw[2:]

    call_time    = _ist_time_str()
    duration_str = f"{int(duration_seconds)} sec"

    payload = {
        "countryCode": f"+{country_code}",
        "phoneNumber": phone_number,
        "callbackData": "urvi_call_end_notification",
        "type": "Template",
        "template": {
            "name": settings.INTERAKT_TEMPLATE_NAME,
            "languageCode": "en",
            "headerValues": [caller_number],
            "bodyValues": [
                caller_number,   # {{1}} Phone Number
                call_time,       # {{2}} Time
                duration_str,    # {{3}} Duration
            ],
        },
    }

    await _send_interakt(payload, label="call_end")


async def send_callback_notification(
    caller_number: str,
    preferred_time: str,
    preferred_date: str = "",
) -> None:
    """
    Send callback request notification to admin.
    Controlled by IS_CALLBACK_NOTIFICATION_ACTIVE in .env.
    """
    if not settings.IS_CALLBACK_NOTIFICATION_ACTIVE:
        logger.debug("Callback notification disabled — skipping.")
        return

    if not settings.INTERAKT_API_KEY:
        logger.warning("INTERAKT_API_KEY not set — cannot send callback notification.")
        return

    admin_raw    = settings.WHATSAPP_ADMIN_NUMBER.lstrip("+")
    country_code = admin_raw[:2]
    phone_number = admin_raw[2:]

    if preferred_date:
        callback_time_str = f"{preferred_date} {preferred_time}".strip()
    else:
        callback_time_str = preferred_time

    received_at = _ist_time_str()

    payload = {
        "countryCode": f"+{country_code}",
        "phoneNumber": phone_number,
        "callbackData": "urvi_callback_request_notification",
        "type": "Template",
        "template": {
            "name": settings.INTERAKT_CALLBACK_TEMPLATE_NAME,
            "languageCode": "en",
            "headerValues": [caller_number],   # Header {{1}}
            "bodyValues": [
                caller_number,       # {{1}} Phone Number
                callback_time_str,   # {{2}} Preferred Callback Time
                received_at,         # {{3}} Request Received At
            ],
        },
    }

    await _send_interakt(payload, label="callback_request")


async def send_caller_thankyou(caller_number: str) -> None:
    """
    Send the post-call confirmation WhatsApp to the CALLER (not the admin).
    Template: urvara_call_received (Utility, 3 variables):
      {{1}} — caller's own phone number
      {{2}} — call date & time (IST)
      {{3}} — clinic contact number for changes
    Controlled by IS_CALLER_THANKYOU_ACTIVE in .env.
    """
    if not settings.IS_CALLER_THANKYOU_ACTIVE:
        logger.debug("Caller thank-you disabled — skipping.")
        return

    if not settings.INTERAKT_API_KEY:
        logger.warning("INTERAKT_API_KEY not set — cannot send caller thank-you.")
        return

    # Sanity: only send to real phone numbers (skip browser tests / unknown)
    raw = (caller_number or "").strip().lstrip("+")
    if not raw.isdigit() or len(raw) < 10:
        logger.info(f"Caller thank-you skipped — invalid number: '{caller_number}'")
        return

    if len(raw) == 10:                      # bare Indian number → assume +91
        country_code, phone_number = "+91", raw
    else:
        country_code, phone_number = f"+{raw[:2]}", raw[2:]

    payload = {
        "countryCode": country_code,
        "phoneNumber": phone_number,
        "callbackData": "urvi_caller_thankyou",
        "type": "Template",
        "template": {
            "name": settings.INTERAKT_THANKYOU_TEMPLATE_NAME,
            "languageCode": "en",
            "bodyValues": [
                phone_number,                          # {{1}} caller's own number
                _ist_date_time_str(),                  # {{2}} call date & time
                settings.CLINIC_CONTACT_NUMBER,        # {{3}} contact for changes
            ],
        },
    }

    await _send_interakt(payload, label="caller_thankyou")