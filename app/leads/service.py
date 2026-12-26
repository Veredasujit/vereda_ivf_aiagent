"""
Entry points used by the rest of the app.

  capture()       save a lead and queue its WhatsApp messages (called by agent.py)
  start(), stop() run the background sender (called by main.py)

Sending happens in the background, so a slow gateway never delays Urvi's reply.
"""
import asyncio
import logging
import uuid

import httpx

from app.leads import config
from app.leads.messages import caller_message, norm_phone, staff_message
from app.leads.store import LeadStore
from app.leads.whatsapp import WhatsAppError, send_text

logger = logging.getLogger("urvi.leads")

_POLL_SECONDS = 3
_URGENT = {"escalate_to_human"}

_store: LeadStore | None = None
_task: asyncio.Task | None = None


def get_store() -> LeadStore:
    global _store
    if _store is None:
        _store = LeadStore(config.DB_PATH)
    return _store


def _capture(call_id: str, lead_type: str, caller_number: str, details: dict) -> bool:
    store = get_store()
    if not call_id or call_id == "unknown":
        call_id = f"unknown-{uuid.uuid4().hex[:12]}"    # never merge two callers

    lead, is_new, changed = store.save_lead(call_id, lead_type, caller_number, details)
    logger.info("[%s] Lead #%s stored (%s)", call_id, lead["id"], lead_type)

    if config.MISSING:
        return False
    if not is_new and not changed:
        return True

    delay = 0 if lead_type in _URGENT else config.SEND_DELAY
    for number in dict.fromkeys(filter(None, map(norm_phone, config.STAFF_NUMBERS))):
        text = staff_message(lead, updated=store.has_sent(lead["id"], number, "staff"))
        store.queue_message(lead["id"], number, "staff", text, delay)

    # Only to the number that is really on the call: a misheard number would
    # send the message to a stranger.
    caller = norm_phone(caller_number)
    if config.NOTIFY_CALLER and caller and lead_type == "book_appointment":
        text = caller_message(lead, updated=store.has_sent(lead["id"], caller, "caller"))
        store.queue_message(lead["id"], caller, "caller", text, delay)
    return True


async def capture(call_id: str, lead_type: str, caller_number: str, details: dict) -> bool:
    """
    Save the lead and queue its messages. Never raises, so it cannot break a call.
    Returns True when the staff alert is queued (or was already queued or sent).
    """
    try:
        return await asyncio.to_thread(
            _capture, call_id, lead_type, caller_number, dict(details)
        )
    except Exception:
        logger.exception("[%s] Could not store lead (%s)", call_id, lead_type)
        return False


# ── background sender ──────────────────────────────────────────────────────

async def _send_due(client: httpx.AsyncClient) -> None:
    store = get_store()
    for message in await asyncio.to_thread(store.due_messages):
        attempt = message["attempts"] + 1
        tag = f"WhatsApp #{message['id']} (lead #{message['lead_id']})"
        try:
            await send_text(client, message["to_number"], message["text"])
        except WhatsAppError as exc:
            if not exc.retryable or attempt >= config.MAX_ATTEMPTS:
                logger.error("%s FAILED, giving up: %s", tag, exc)
                await asyncio.to_thread(store.mark_failed, message["id"], str(exc))
            else:
                delay = min(15 * 2 ** (attempt - 1), 1800)
                logger.warning("%s failed, retry in %ss: %s", tag, delay, exc)
                await asyncio.to_thread(store.mark_retry, message["id"], str(exc), delay)
        else:
            await asyncio.to_thread(store.mark_sent, message)
            logger.info("%s sent", tag)


async def _run() -> None:
    async with httpx.AsyncClient(timeout=config.WHATSAPP_TIMEOUT) as client:
        while True:
            try:
                await _send_due(client)
            except Exception:
                logger.exception("Lead sender error, continuing")
            await asyncio.sleep(_POLL_SECONDS)


async def start() -> None:
    global _task
    if config.MISSING:
        logger.warning(
            "Leads are stored, but WhatsApp alerts are OFF. Missing in .env: %s",
            ", ".join(config.MISSING),
        )
        return
    if _task is None:
        _task = asyncio.create_task(_run())
        logger.info(
            "Leads: stored in %s, WhatsApp alerts to %d staff number(s)",
            config.DB_PATH, len(config.STAFF_NUMBERS),
        )


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
        _task = None
