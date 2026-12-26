# Vedika AI Receptionist — Vereda Fertility Centre, Lucknow

Hinglish AI voice receptionist for **Vereda Fertility Centre** (Dr. Richa Singh), Gomti Nagar & Aliganj, Lucknow.

**Stack:** FreJun Teler (telephony) → Deepgram Nova-3 (STT) → OpenAI GPT-4o-mini (LLM) → Sarvam Bulbul-v3 (TTS) · FastAPI bridge

Built by **Vereda Digital Technologies / Vedronix**.

## What is Urvi?

Urvi answers every inbound call to the clinic in warm Hinglish (or clean English), and:
- Books consultation appointments with Dr. Richa Singh (`book_appointment`)
- Registers treatment inquiries — IVF, IUI, ICSI, egg freezing, male infertility, PRP, camps (`register_patient_inquiry`)
- Captures international patient inquiries (`international_patient_inquiry`)
- Schedules callbacks on busy/later intent (`schedule_callback`) + WhatsApp alert to clinic admin
- Escalates emergencies and ongoing-treatment issues to staff (`escalate_to_human`)
- **Never** quotes prices, never gives medical advice, never guarantees IVF success

## FreJun Teler Integration (full)

Per the FreJun Teler Developer Notes, this service exposes:

| Route | Purpose |
|---|---|
| `POST /flow` | Teler asks what to do with a call → returns `CallFlow.stream()` JSON (`record=True`) |
| `POST /webhook` | Teler **Call Status URL** — handles **all** events (see below) |
| `POST /initiate-call` | Outbound call via Teler HTTP API (used by CRM dialer) |
| `WS /media-stream` | Bidirectional audio bridge (16-bit PCM L16, 8 kHz, chunk 500 ms) |
| `GET /health` | Health check |

### Teler events handled in `/webhook`

| Event | What we capture |
|---|---|
| `call.initiated` | call_id, direction (inbound/outbound — post 29-May-2026 schema), from, to, start_time |
| `call.answered` | answer_time → ring duration computed |
| `call.completed` | hangup_time, hangup_source (caller/callee/system) → talk + total duration; final CRM record with **full transcript + all leads** |
| `call.failed` | failure code + reason |
| `stream.initiated` / `stream.completed` | stream_id, stream start/end |
| `recording.completed` | recording_url → pushed to CRM |
| `recording.failed` | recording_id logged + CRM notified |

A 15-second fallback in the media-stream close handler guarantees the CRM gets a
`call.completed` record even if the Teler webhook is delayed or missed.

## CRM Sync — Backend Contract

Set `CRM_WEBHOOK_URL` (and optionally `CRM_API_KEY` → `Authorization: Bearer`). Your CRM backend
exposes **one endpoint** (e.g. `POST /api/webhooks/urvi`) and routes on the `event` field:

```
call.initiated · call.answered · call.completed · call.failed ·
lead.created · callback.requested · call.escalated ·
recording.ready · recording.failed
```

Every payload includes a `call` object:

```json
{
  "event": "call.completed",
  "source": "vereda_ai_agent",
  "clinic": "vereda_fertility_centre_lucknow",
  "sent_at": 1760000000.0,
  "call": {
    "call_id": "…", "direction": "inbound",
    "from_number": "+91…", "to_number": "+91…",
    "status": "completed",
    "start_time": "…", "answer_time": "…", "hangup_time": "…",
    "hangup_source": "caller",
    "ring_seconds": 4.2, "talk_seconds": 87.5, "total_seconds": 91.7,
    "recording_url": "https://…",
    "transcript": [{"role": "caller", "text": "…", "t": 1760000000.0}],
    "leads": [{"type": "book_appointment", "data": {…}, "timestamp": …}],
    "lead_count": 1, "registered": true
  }
}
```

`lead.created` fires **in real time during the call** (live CRM dashboard), and the same
leads are repeated inside the final `call.completed` record (idempotent upsert on `call_id` recommended).

## Setup Checklist (FreJun platform)

1. Get Teler API key — platform.frejun.ai → Secrets
2. Create / reuse Voice App — set **Incoming Call URL** → `https://<PUBLIC_HOST>/flow` and **Call Status URL** → `https://<PUBLIC_HOST>/webhook`
3. **Link the clinic's virtual number to the Voice App** (and link the signing secret)
4. Deploy on public HTTPS + WSS domain (Docker + Nginx, same as anjali.vedronix.com pattern)
5. `cp .env.example .env` → fill keys → `python run.py` (validates all keys on startup)
6. Test inbound call to the Teler number, or `POST /initiate-call {"to_number": "+91…"}`

## Run

```bash
pip install -r requirements.txt
python run.py                 # key health-check + uvicorn
# or
docker compose up --build -d
```

## Persona / language tuning

Edit `app/prompt.py` only — clinic knowledge, Hinglish rules, Devanagari TTS phonetics,
no-pricing & no-medical-advice guardrails all live there.
# urvara-clinic-ai-agent



source .venv/bin/activate
python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
python -m app.main

python -m uvicorn app.main:app --host 0.0.0.0 --port 8823 --reload


ngrok http 8823

https://cataract-unleveled-confess.ngrok-free.dev

#frontend open
https://cataract-unleveled-confess.ngrok-free.dev/test 
https://cataract-unleveled-confess.ngrok-free.dev/leads




python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app.main:app --host 0.0.0.0 --port 8823 --reload