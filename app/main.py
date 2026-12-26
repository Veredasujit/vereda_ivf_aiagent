"""
Urvi — Urvara Fertility Centre (Lucknow) AI Receptionist
Stack: FreJun Teler → Deepgram Nova-3 (STT) → OpenAI GPT-4o-mini (LLM) → Sarvam Bulbul-v3 (TTS)

TRANSPORTS (one shared code path — app/session.py):
  WS  /media-stream    — FreJun Teler phone calls
  WS  /browser-stream  — Browser test client (same protocol, same code)
  GET /test            — Browser test page (mic ↔ Urvi, no phone needed)

FREJUN TELER (per developer notes / docs):
  POST /flow           — Stream Flow JSON (CallFlow.stream, 8k, record=True)
  POST /webhook        — ALL events: call.initiated/answered/completed/failed,
                         stream.initiated/completed, recording.completed/failed
                         + optional X-Teler-Signature HMAC verification
  POST /initiate-call  — outbound call; accepts CRM metadata (lead_id, campaign…)

CRM REST (poll/pull — in addition to webhook push in app/crm.py):
  GET /calls           — list call records (active + recently completed)
  GET /calls/{call_id} — one full record: timings, transcript, leads, recording
"""
import hashlib
import hmac
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse
from teler import CallFlow

from app.config import settings
from app.agent import UrvaraAgent
from app.notifier import send_call_notification, send_caller_thankyou
from app.session import run_media_session
from app.tts import SarvamTTS
from app import crm, leads
from app.leads_dashboard import router as leads_router

_LOG_LEVEL = logging.INFO if settings.ENABLE_CONSOLE_LOGS else logging.CRITICAL
logging.basicConfig(level=_LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(name)s — %(message)s")
if not settings.ENABLE_CONSOLE_LOGS:
    for _name in ("uvicorn", "uvicorn.access", "uvicorn.error", "httpx", "httpcore"):
        logging.getLogger(_name).setLevel(logging.CRITICAL)
logger = logging.getLogger("urvi.main")

active_calls: dict[str, dict] = {}
COMPLETED_RETENTION_SECONDS = 1800

GREETING_TEXT: str = UrvaraAgent("warmup", {"leads": [], "transcript": []}).greeting()
GREETING_CHUNKS: list[str] = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    global GREETING_CHUNKS
    await leads.start()
    try:
        t0 = time.time()
        GREETING_CHUNKS = await SarvamTTS().synthesise_b64_chunks(GREETING_TEXT)
        logger.info(f"Greeting cached: {len(GREETING_CHUNKS)} chunks in {time.time()-t0:.1f}s")
    except Exception as e:
        logger.error(f"Greeting cache failed (will synthesize live): {e}")
    try:
        yield
    finally:
        await leads.stop()


app = FastAPI(
    title="Urvi AI Receptionist — Urvara Fertility Centre, Lucknow",
    version="1.2.0",
    lifespan=lifespan,
)
app.include_router(leads_router)    # /leads page


def _gc_completed_calls() -> None:
    now = time.time()
    stale = [
        cid for cid, st in active_calls.items()
        if st.get("status") in ("completed", "failed")
        and now - st.get("finished_at", now) > COMPLETED_RETENTION_SECONDS
    ]
    for cid in stale:
        active_calls.pop(cid, None)


def _get_or_create_state(call_id: str) -> dict:
    state = active_calls.get(call_id)
    if state is None:
        state = {
            "call_id": call_id,
            "started_at": time.time(),
            "leads": [],
            "transcript": [],
            "registered": False,
            "notified": False,
            "crm_completed_sent": False,
        }
        active_calls[call_id] = state
    return state


def _verify_teler_signature(raw_body: bytes, signature: str | None) -> bool:
    """
    Optional HMAC verification of Teler webhooks (X-Teler-Signature header).
    Enabled when TELER_WEBHOOK_SECRET is set; always passes when unset.
    """
    if not settings.TELER_WEBHOOK_SECRET:
        return True
    if not signature:
        return False
    expected = hmac.new(
        settings.TELER_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


# ═══════════════════════════ HEALTH & TEST UI ═══════════════════════════

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "Urvi AI Receptionist",
        "clinic": "Urvara Fertility Centre, Lucknow",
        "active_calls": len(active_calls),
        "greeting_cached": bool(GREETING_CHUNKS),
    }


@app.get("/test", response_class=HTMLResponse)
async def test_page():
    """Browser test client — talk to Urvi with your mic, no phone call needed."""
    html_path = Path(__file__).parent / "browser_client.html"
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


# ═══════════════════════════ FREJUN TELER ═══════════════════════════

@app.post("/flow")
async def call_flow(request: Request):
    body = await request.json()
    call_id     = body.get("call_id", "unknown")
    direction   = body.get("direction", "outbound")
    from_number = body.get("from_number", "")
    to_number   = body.get("to_number", "")

    logger.info(f"[{call_id}] New {direction} call  from={from_number}  to={to_number}")

    state = _get_or_create_state(call_id)
    state.update({
        "direction":   direction,
        "from_number": from_number,
        "to_number":   to_number,
        "status":      state.get("status") or "initiated",
    })

    ws_url = f"wss://{settings.PUBLIC_HOST}/media-stream?call_id={call_id}"
    flow = CallFlow.stream(ws_url=ws_url, chunk_size=500, record=True)
    return JSONResponse(flow)


@app.post("/webhook")
async def call_webhook(request: Request):
    raw_body = await request.body()
    if not _verify_teler_signature(raw_body, request.headers.get("X-Teler-Signature")):
        logger.warning("Webhook rejected — X-Teler-Signature verification failed")
        return JSONResponse({"error": "invalid signature"}, status_code=401)

    raw = await request.json()
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    body = {**data, **raw}   # top-level wins, nested fills the gaps

    event_type = body.get("type") or body.get("event") or body.get("event_type") or "unknown"
    call_id    = body.get("call_id") or data.get("call_id") or ""
    logger.info(f"[{call_id}] Teler event: {event_type}")
    if event_type == "unknown":
        logger.info(f"[{call_id}] Unrecognised webhook payload keys={list(raw.keys())} body={str(raw)[:300]}")
    _gc_completed_calls()

    state = _get_or_create_state(call_id) if call_id else None

    if state is not None:
        direction = body.get("direction") or body.get("direction_v2")
        if direction:
            direction = {"incoming": "inbound", "outgoing": "outbound"}.get(direction, direction)
            state["direction"] = direction
        for fld in ("from", "from_number"):
            if body.get(fld):
                state["from_number"] = body[fld]
        for fld in ("to", "to_number"):
            if body.get(fld):
                state["to_number"] = body[fld]

    # ════════ CALL EVENTS ════════
    if event_type == "call.initiated" and state is not None:
        state["status"] = "initiated"
        state["start_time"] = body.get("start_time") or state.get("started_at")
        await crm.push("call.initiated", state)

    elif event_type == "call.answered" and state is not None:
        state["status"] = "answered"
        state["start_time"]  = body.get("start_time")  or state.get("start_time")
        state["answer_time"] = body.get("answer_time") or time.time()
        await crm.push("call.answered", state)

    elif event_type == "call.completed" and state is not None:
        state["status"]        = "completed"
        state["start_time"]    = body.get("start_time")  or state.get("start_time")
        state["answer_time"]   = body.get("answer_time") or state.get("answer_time")
        state["hangup_time"]   = body.get("hangup_time") or time.time()
        state["hangup_source"] = body.get("hangup_source")
        state["finished_at"]   = time.time()

        try:
            duration = round(float(state["hangup_time"]) - float(state.get("start_time") or state.get("started_at")), 1)
        except (TypeError, ValueError):
            duration = round(time.time() - state.get("started_at", time.time()), 1)
        caller_number = state.get("from_number") or state.get("to_number", "Unknown")
        logger.info(
            f"[{call_id}] Call completed. Duration={duration}s "
            f"hangup_source={state.get('hangup_source')} leads={len(state.get('leads', []))}"
        )

        if not state.get("crm_completed_sent"):
            state["crm_completed_sent"] = True
            await crm.push("call.completed", state)

        if not state.get("notified"):
            state["notified"] = True
            await send_call_notification(caller_number=caller_number, duration_seconds=duration)

        # Post-call thank-you WhatsApp to the CALLER (inbound calls only)
        if (
            not state.get("thankyou_sent")
            and state.get("direction") == "inbound"
            and state.get("from_number")
        ):
            state["thankyou_sent"] = True
            await send_caller_thankyou(caller_number=state["from_number"])

    elif event_type == "call.failed" and state is not None:
        failure = body.get("failure", {}) or {}
        state["status"]         = "failed"
        state["failure_code"]   = failure.get("code")   or body.get("failure_code")
        state["failure_reason"] = failure.get("reason") or body.get("failure_reason")
        state["finished_at"]    = time.time()
        logger.warning(f"[{call_id}] Call failed: {state['failure_code']} {state['failure_reason']}")
        await crm.push("call.failed", state)

    # ════════ STREAM EVENTS ════════
    elif event_type == "stream.initiated" and state is not None:
        state["stream_id"]    = body.get("stream_id")
        state["stream_start"] = body.get("start_time") or time.time()

    elif event_type == "stream.completed" and state is not None:
        state["stream_end"] = body.get("end_time") or time.time()

    # ════════ RECORDING EVENTS ════════
    elif event_type == "recording.completed":
        recording_url = body.get("recording_url", "")
        logger.info(f"[{call_id}] Recording ready: {recording_url}")
        if state is not None:
            state["recording_url"] = recording_url
        await crm.push("recording.ready", state, extra={
            "recording": {"call_id": call_id, "recording_url": recording_url},
        })

    elif event_type == "recording.failed":
        logger.warning(f"[{call_id}] Recording failed: {body.get('recording_id')}")
        await crm.push("recording.failed", state, extra={
            "recording": {"call_id": call_id, "recording_id": body.get("recording_id")},
        })

    return {"status": "ok"}


@app.post("/initiate-call")
async def initiate_call(request: Request):
    """
    Outbound call (used by CRM dialer).
    Body: { "to_number": "+91…", "metadata": { "lead_id": …, "campaign": … } }
    metadata is attached to the call record and flows to the CRM webhook,
    so the CRM can join the call back to its own lead/campaign rows.
    """
    body      = await request.json()
    to_number = body.get("to_number")
    metadata  = body.get("metadata") or {}
    if not to_number:
        return JSONResponse({"error": "to_number required"}, status_code=400)

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            "https://api.frejun.ai/api/v1/calls/initiate",
            headers={"Authorization": f"Bearer {settings.TELER_API_KEY}"},
            json={
                "from_number":         settings.TELER_FROM_NUMBER,
                "to_number":           to_number,
                "flow_url":            f"https://{settings.PUBLIC_HOST}/flow",
                "status_callback_url": f"https://{settings.PUBLIC_HOST}/webhook",
                "record":              True,
            },
        )

    if resp.status_code == 200:
        data = resp.json()
        new_call_id = data.get("call_id")
        logger.info(f"Outbound call initiated: call_id={new_call_id} metadata={metadata}")
        if new_call_id:
            state = _get_or_create_state(new_call_id)
            state.update({
                "direction": "outbound",
                "to_number": to_number,
                "from_number": settings.TELER_FROM_NUMBER,
                "metadata": metadata,
            })
        return {"status": "initiated", "call_id": new_call_id, "metadata": metadata}
    else:
        logger.error(f"Teler initiate failed: {resp.status_code} {resp.text}")
        return JSONResponse({"error": resp.text}, status_code=resp.status_code)


# ═══════════════════════════ CRM REST (poll) ═══════════════════════════

@app.get("/calls")
async def list_calls(status: str | None = None, limit: int = 50):
    """List call records — active + recently completed. Filter with ?status=."""
    _gc_completed_calls()
    records = [crm.build_call_record(st) for st in active_calls.values()]
    if status:
        records = [r for r in records if r.get("status") == status]
    records.sort(key=lambda r: r.get("start_time") or 0, reverse=True)
    return {"count": len(records[:limit]), "calls": records[:limit]}


@app.get("/calls/{call_id}")
async def get_call(call_id: str):
    """One full call record: timings, transcript, leads, recording, metadata."""
    state = active_calls.get(call_id)
    if state is None:
        return JSONResponse({"error": "call not found (may have aged out)"}, status_code=404)
    record = crm.build_call_record(state)
    record["metadata"] = state.get("metadata", {})
    return record


# ═══════════════════════════ MEDIA STREAMS (shared session) ═══════════════════════════

@app.websocket("/media-stream")
async def media_stream(websocket: WebSocket):
    """FreJun Teler phone-call transport."""
    await websocket.accept()
    call_id = websocket.query_params.get("call_id", str(uuid.uuid4()))
    logger.info(f"[{call_id}] WebSocket connected (teler)")
    call_state = _get_or_create_state(call_id)
    await run_media_session(
        websocket, call_id, call_state,
        greeting_text=GREETING_TEXT, greeting_chunks=GREETING_CHUNKS,
        source="teler",
    )


@app.websocket("/browser-stream")
async def browser_stream(websocket: WebSocket):
    """Browser test transport — IDENTICAL session code as the phone path."""
    await websocket.accept()
    call_id = f"browser-{uuid.uuid4().hex[:8]}"
    logger.info(f"[{call_id}] WebSocket connected (browser)")
    call_state = _get_or_create_state(call_id)
    call_state.update({"direction": "inbound", "from_number": "browser-test"})
    await run_media_session(
        websocket, call_id, call_state,
        greeting_text=GREETING_TEXT, greeting_chunks=GREETING_CHUNKS,
        source="browser",
    )
