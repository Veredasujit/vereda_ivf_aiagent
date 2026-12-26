"""
CRM Sync — Urvara Fertility Centre AI Agent (Urvi).

Pushes EVERYTHING about every call to the CRM backend over a webhook,
driven by FreJun Teler call-status events (see FreJun_Teler_Developer_Notes):

  Teler event           → CRM event          → What the CRM gets
  ─────────────────────────────────────────────────────────────────────
  call.initiated        → call.initiated     call_id, direction, from, to, start_time
  call.answered         → call.answered      + answer_time, ring_seconds
  call.completed        → call.completed     + hangup_time, hangup_source,
                                              total_seconds, talk_seconds,
                                              full transcript, all leads
  call.failed           → call.failed        + failure code & reason
  stream.initiated /    → (merged into call  stream_id, stream start/end
  stream.completed         record)
  recording.completed   → recording.ready    recording_url (download link)
  recording.failed      → recording.failed   recording_id
  (agent function call) → lead.created       lead type + collected fields
  (callback intent)     → callback.requested caller, preferred date/time

All events POST to CRM_WEBHOOK_URL as JSON:
  {
    "event":      "<crm event name>",
    "source":     "urvi_ai_agent",
    "clinic":     "urvara_fertility_centre_lucknow",
    "sent_at":    <unix epoch>,
    "call":       { ...call record... },     # always included when known
    "lead":       { ... },                   # only for lead.created
    "callback":   { ... },                   # only for callback.requested
    "recording":  { ... },                   # only for recording.* events
  }

Optional header auth: set CRM_API_KEY in .env →  Authorization: Bearer <key>
The CRM backend should expose one endpoint (e.g. POST /api/webhooks/urvi)
and route on the "event" field.
"""
import logging
import time

import httpx

from app.config import settings

logger = logging.getLogger("urvi.crm")


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    if settings.CRM_API_KEY:
        h["Authorization"] = f"Bearer {settings.CRM_API_KEY}"
    return h


def build_call_record(call_state: dict) -> dict:
    """Assemble the canonical call record the CRM stores per call."""
    started = call_state.get("start_time") or call_state.get("started_at")
    answered = call_state.get("answer_time")
    ended = call_state.get("hangup_time")

    ring_seconds = None
    talk_seconds = None
    total_seconds = None
    if started and answered:
        try:
            ring_seconds = round(float(answered) - float(started), 1)
        except (TypeError, ValueError):
            pass
    if answered and ended:
        try:
            talk_seconds = round(float(ended) - float(answered), 1)
        except (TypeError, ValueError):
            pass
    if started and ended:
        try:
            total_seconds = round(float(ended) - float(started), 1)
        except (TypeError, ValueError):
            pass

    return {
        "call_id":        call_state.get("call_id"),
        "direction":      call_state.get("direction"),          # inbound | outbound (post 29-May-2026 schema)
        "from_number":    call_state.get("from_number"),
        "to_number":      call_state.get("to_number"),
        "status":         call_state.get("status"),             # initiated|answered|completed|failed
        "start_time":     started,
        "answer_time":    answered,
        "hangup_time":    ended,
        "hangup_source":  call_state.get("hangup_source"),      # caller | callee | system
        "ring_seconds":   ring_seconds,
        "talk_seconds":   talk_seconds,
        "total_seconds":  total_seconds,
        "stream_id":      call_state.get("stream_id"),
        "stream_start":   call_state.get("stream_start"),
        "stream_end":     call_state.get("stream_end"),
        "recording_url":  call_state.get("recording_url"),
        "failure_code":   call_state.get("failure_code"),
        "failure_reason": call_state.get("failure_reason"),
        "transcript":     call_state.get("transcript", []),     # [{role, text, t}]
        "leads":          call_state.get("leads", []),
        "lead_count":     len(call_state.get("leads", [])),
        "registered":     call_state.get("registered", False),
    }


async def push(event: str, call_state: dict | None = None, extra: dict | None = None) -> None:
    """POST one event to the CRM webhook. Silently no-ops if URL not set."""
    if not settings.CRM_WEBHOOK_URL:
        logger.debug(f"CRM webhook not set — skipping event '{event}'.")
        return

    payload: dict = {
        "event":   event,
        "source":  "urvi_ai_agent",
        "clinic":  "urvara_fertility_centre_lucknow",
        "sent_at": time.time(),
    }
    if call_state is not None:
        payload["call"] = build_call_record(call_state)
    if extra:
        payload.update(extra)

    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.post(settings.CRM_WEBHOOK_URL, json=payload, headers=_headers())
        if resp.status_code in (200, 201, 202, 204):
            logger.info(f"CRM ← {event} OK ({resp.status_code})")
        else:
            logger.warning(f"CRM ← {event} returned {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        logger.error(f"CRM ← {event} failed: {e}")
