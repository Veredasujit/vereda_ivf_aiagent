"""
Urvi — Vereda Fertility Centre (Lucknow) AI Receptionist.
LLM brain — OpenAI GPT-4o-mini, function calls, appointment & inquiry capture.
Prompt lives in prompt.py — edit persona/language there.

Every captured lead also fires a real-time 'lead.created' event to the CRM
(see app/crm.py) in addition to being included in the final call.completed record.

PHONE NUMBER POLICY: Urvi NEVER asks for the caller's phone number. The number
is auto-filled in every lead from the actual calling number (Teler from_number).
"""
import asyncio
import json
import logging
import re
import time
from contextlib import aclosing
from typing import AsyncIterator, Coroutine

import httpx
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from app.config import settings
from app.prompt import (
    ERROR_REPLY, GOODBYE, HANGUP_KEYWORDS, NOTED_REPLY, WAIT_REPLY, WAIT_REPLY_ENGLISH,
    build_prompt,
)
from app.notifier import send_callback_notification
from app import crm, leads
from app.leads.messages import norm_phone

logger = logging.getLogger("urvi.agent")

# One client for all calls, with connections kept open between turns. By default
# they close after 5 seconds, so every reply paid for a new TLS connection.
_client = AsyncOpenAI(
    api_key=settings.OPENAI_API_KEY,
    timeout=httpx.Timeout(12, connect=5),
    max_retries=1,
    http_client=DefaultAsyncHttpxClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=300),
    ),
)

_SENTENCE_END = re.compile(r"(?<=[.!?।])\s+|\s*\n\s*")
# A long first sentence starts at its first comma instead of its end.
_FIRST_CLAUSE = re.compile(r"^(.{30,}?,)\s+(.*)$", re.S)

_background: set[asyncio.Task] = set()


def _in_background(work: Coroutine) -> None:
    """Run CRM and notification requests without making the caller wait."""
    task = asyncio.create_task(work)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def warm_up() -> None:
    """Open the OpenAI connection while the greeting plays."""
    try:
        await _client.models.retrieve(settings.OPENAI_MODEL)
    except Exception as e:
        logger.debug(f"OpenAI warm-up failed: {e}")


# Added to every tool that collects caller details.
_ROMAN_NOTE = (
    " Write every value in English letters (Roman script), never in "
    "Devanagari. Pass only what the caller said in this call and leave out the rest. "
    "If the caller later adds or corrects a detail, call this again."
)


class UrvaraAgent:
    def __init__(self, call_id: str, call_state: dict):
        self.call_id = call_id
        self.call_state = call_state
        self._history: list[dict] = []
        self._system_prompt = build_prompt()    # built per call, for today's date
        self._escalated = False
        self._turn_start = 0
        self.busy = False
        self.saved = False
        self.should_hangup = False

        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": "book_appointment",
                    "description": (
                        "Record a consultation request when the caller wants an appointment. "
                        "The clinic team confirms the time later."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "phone": {"type": "string", "description": "ONLY if caller volunteered a different number — otherwise omit, it auto-fills from the call"},
                            "city": {"type": "string"},
                            "concern": {"type": "string", "description": "What the caller said they want to consult about. Never guess: use 'Not shared' if they did not say"},
                            "branch": {"type": "string", "description": "Branch the caller chose, from the clinic facts"},
                            "preferred_date": {"type": "string", "description": "Full date copied from the coming days list: weekday, day month year"},
                            "preferred_time": {"type": "string", "description": "The time the caller chose, in digits with AM or PM"},
                            "first_visit": {"type": "boolean", "description": "True or false as the caller answered. Leave out if they did not say"},
                        },
                        "required": ["name", "concern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "register_patient_inquiry",
                    "description": (
                        "Register a treatment inquiry, follow-up request, report inquiry, "
                        "or free-fertility-camp inquiry when the caller is asking but not yet booking."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "phone": {"type": "string", "description": "ONLY if caller volunteered a different number — otherwise omit, it auto-fills from the call"},
                            "city": {"type": "string"},
                            "inquiry_type": {"type": "string", "description": "treatment / follow_up / report / camp / general"},
                            "treatment_interest": {"type": "string", "description": "IVF / IUI / ICSI / Egg Freezing / Male Infertility / PRP / Genetic Testing / Other"},
                            "notes": {"type": "string"},
                            "existing_patient": {"type": "boolean"},
                        },
                        "required": ["name", "inquiry_type"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "schedule_callback",
                    "description": (
                        "Schedule a callback when caller expresses any intent to be called back — "
                        "e.g. 'callback karo', 'baad mein baat karte hain', 'I am busy', "
                        "'call me later', 'call arrange kijiye'. "
                        "Call this function IMMEDIATELY on callback intent. "
                        "Do NOT wait to collect preferred_time first."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "phone": {"type": "string", "description": "ONLY if caller volunteered a different number — otherwise omit, it auto-fills from the call"},
                            "preferred_date": {"type": "string", "description": "Date caller wants callback — optional, collect if mentioned"},
                            "preferred_time": {"type": "string", "description": "Time caller wants callback — optional, collect if mentioned"},
                            "notes": {"type": "string"},
                        },
                        "required": ["name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "international_patient_inquiry",
                    "description": "Register an inquiry from a patient calling from outside India or planning to travel to Lucknow for treatment.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "phone": {"type": "string", "description": "ONLY if caller volunteered a different number — otherwise omit, it auto-fills from the call"},
                            "country": {"type": "string"},
                            "treatment_interest": {"type": "string"},
                            "travel_timeline": {"type": "string"},
                            "notes": {"type": "string"},
                        },
                        "required": ["name", "country"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "escalate_to_human",
                    "description": "Send an urgent alert to clinic staff (does not transfer the call) for medical emergency, ongoing-treatment complication, angry caller, or caller insisting on a human.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "reason": {"type": "string"},
                            "caller_name": {"type": "string"},
                            "caller_phone": {"type": "string"},
                            "priority": {"type": "string", "description": "High / Medium"},
                        },
                        "required": ["reason"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "hangup_call",
                    "description": "End the call when caller has said farewell.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]

        for tool in self._tools:
            if tool["function"]["name"] != "hangup_call":
                tool["function"]["description"] += _ROMAN_NOTE

    def greeting(self) -> str:
        return (
            "नमस्ते जी! Vereda IVF में आपका स्वागत है। "
            "मैं वेदिका, यहाँ की AI receptionist। "
            "बताइए, मैं आपकी कैसे help कर सकती हूँ?"
        )

    # ── one turn ───────────────────────────────────────────────────────────

    def start_turn(self) -> None:
        """Call before respond(). Marks the point discard_turn() goes back to."""
        self._turn_start = len(self._history)
        self.saved = False
        self.should_hangup = False

    def discard_turn(self) -> None:
        """Forget a turn that was dropped because the caller kept talking."""
        del self._history[self._turn_start:]

    async def respond(self, user_text: str) -> AsyncIterator[str]:
        """
        Yield the reply sentence by sentence, while the model is still writing.

        busy   a function is running: do not cancel now
        saved  a function has run: this turn can no longer be discarded
        """
        # After an escalation the caller may be at risk, so a keyword alone must
        # not cut the line.
        if not self._escalated and any(k in user_text.lower() for k in HANGUP_KEYWORDS):
            self.should_hangup = True
            yield GOODBYE
            return

        self._history.append({"role": "user", "content": user_text})
        spoken: list[str] = []
        try:
            calls: list[dict] = []
            try:
                hindi = re.search(r"[\u0900-\u097F]", user_text)
                wait = WAIT_REPLY if hindi else WAIT_REPLY_ENGLISH
                async with aclosing(self._stream_model("auto", calls, wait)) as reply:
                    async for sentence in reply:
                        spoken.append(sentence)
                        yield sentence
            except Exception as e:
                logger.error(f"[{self.call_id}] OpenAI error: {e}")
                if not spoken:
                    spoken.append(ERROR_REPLY)
                    yield ERROR_REPLY
                return
            if not calls:
                return

            names = {c["function"]["name"] for c in calls}
            before, spoken = spoken, []
            await self._run_tools(" ".join(before), calls)

            if names == {"hangup_call"}:
                if not before:
                    spoken.append(GOODBYE)
                    yield GOODBYE
                return

            try:
                async with aclosing(self._stream_model("none", [])) as reply:
                    async for sentence in reply:
                        spoken.append(sentence)
                        yield sentence
            except Exception as e:
                logger.error(f"[{self.call_id}] OpenAI error after function: {e}")
            if not spoken:
                spoken.append(NOTED_REPLY)
                yield NOTED_REPLY
        finally:
            self.busy = False
            if spoken:
                self._history.append({"role": "assistant", "content": " ".join(spoken)})
            self._trim_history()

    async def _stream_model(
        self, tool_choice: str, calls: list[dict], wait: str = ""
    ) -> AsyncIterator[str]:
        """
        Yield complete sentences. Function calls are added to `calls`; `wait` is
        spoken as soon as one starts, unless something was said already.
        """
        started = time.monotonic()
        # The tools are sent even with tool_choice "none": an identical start of
        # the request lets OpenAI reuse its prompt cache, which is faster.
        stream = await _client.chat.completions.create(
            model=settings.OPENAI_MODEL,
            messages=[{"role": "system", "content": self._system_prompt}] + self._history,
            tools=self._tools,
            tool_choice=tool_choice,
            temperature=0.2,
            max_tokens=220,
            stream=True,
        )
        buffer = ""
        said = False
        first = True
        try:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if first and (delta.content or delta.tool_calls):
                    first = False
                    logger.info(
                        f"[{self.call_id}] OpenAI first word in "
                        f"{(time.monotonic() - started) * 1000:.0f}ms"
                    )
                for part in delta.tool_calls or []:
                    while len(calls) <= part.index:
                        calls.append({
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                    call = calls[part.index]
                    call["id"] = part.id or call["id"]
                    if part.function:
                        call["function"]["name"] += part.function.name or ""
                        call["function"]["arguments"] += part.function.arguments or ""
                if delta.tool_calls:
                    # From here until the function has run, the turn must not be
                    # cancelled: the caller already hears that it is being saved.
                    self.busy = True
                    name = calls[0]["function"]["name"]
                    if name == "hangup_call":
                        calls[0]["function"]["arguments"] = "{}"
                        return    # nothing more to wait for
                    if wait and not said and not buffer.strip() and name != "escalate_to_human":
                        said = True
                        yield wait
                if delta.content:
                    buffer += delta.content
                    *complete, buffer = _SENTENCE_END.split(buffer)
                    if not said and not complete and (m := _FIRST_CLAUSE.match(buffer)):
                        complete, buffer = [m[1]], m[2]
                    for sentence in complete:
                        if sentence := sentence.strip(" -*•"):
                            said = True
                            yield sentence
        finally:
            await stream.close()
        if buffer := buffer.strip(" -*•\n"):
            yield buffer

    def _trim_history(self) -> None:
        # Start at a caller message: a function result without its call makes
        # OpenAI reject the request.
        if len(self._history) > 40:
            start = len(self._history) - 40
            while start < len(self._history) and self._history[start]["role"] != "user":
                start += 1
            del self._history[:start]
            self._turn_start = max(0, self._turn_start - start)

    # ── functions ──────────────────────────────────────────────────────────

    async def _run_tools(self, text: str, calls: list[dict]) -> None:
        try:
            results = []
            for call in calls:
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                    result = await self._run_tool(call["function"]["name"], args)
                except Exception:
                    logger.exception(f"[{self.call_id}] Function failed: {call['function']['name']}")
                    result = {"status": "failed"}
                results.append({
                    "role": "tool", "tool_call_id": call["id"], "content": json.dumps(result),
                })
            self._history.append({"role": "assistant", "content": text or None, "tool_calls": calls})
            self._history.extend(results)
            self.saved = True
        finally:
            self.busy = False

    async def _run_tool(self, fn_name: str, fn_args: dict) -> dict:
        if fn_name == "hangup_call":
            self.should_hangup = True
            return {"status": "hangup_requested"}

        if fn_name == "escalate_to_human":
            self._escalated = True
            logger.warning(f"[{self.call_id}] ESCALATION: {fn_args}")
            # Store it and alert the staff on WhatsApp immediately
            caller_phone = fn_args.get("caller_phone") or ""
            await leads.capture(
                self.call_id, fn_name, self._caller_number(),
                {**fn_args, "phone": caller_phone if norm_phone(caller_phone) else ""},
            )
            _in_background(crm.push(
                "call.escalated", self.call_state, extra={"escalation": fn_args}
            ))
            return {"status": "staff_alerted", "call_transferred": False}

        if fn_name == "schedule_callback":
            result = await self._save_lead(fn_name, fn_args)
            caller_number = fn_args.get("phone") or self._caller_number() or "Unknown"
            preferred_time = fn_args.get("preferred_time", "To be confirmed")
            preferred_date = fn_args.get("preferred_date", "")
            # Old callback alert, only when the new staff alert is not set up,
            # so the clinic does not get two messages.
            if not result.pop("staff_alerted"):
                _in_background(send_callback_notification(
                    caller_number=caller_number,
                    preferred_time=preferred_time,
                    preferred_date=preferred_date,
                ))
            _in_background(crm.push("callback.requested", self.call_state, extra={
                "callback": {
                    "caller_number": caller_number,
                    "preferred_date": preferred_date,
                    "preferred_time": preferred_time,
                    "name": fn_args.get("name", ""),
                    "notes": fn_args.get("notes", ""),
                },
            }))
            return result

        if fn_name in (
            "book_appointment",
            "register_patient_inquiry",
            "international_patient_inquiry",
        ):
            result = await self._save_lead(fn_name, fn_args)
            result.pop("staff_alerted")
            return result

        return {"status": "unknown_function"}

    async def request_callback(self, reason: str) -> None:
        """Ask the staff to call this caller back when the call itself failed."""
        await self._run_tool("schedule_callback", {"name": "", "notes": reason})

    def _caller_number(self) -> str:
        """The patient's number. On outbound calls from_number is the clinic's own."""
        numbers = [
            self.call_state.get("from_number") or "",
            self.call_state.get("to_number") or "",
        ]
        if self.call_state.get("direction") == "outbound":
            numbers.reverse()
        own = norm_phone(settings.TELER_FROM_NUMBER)
        for number in numbers:
            if number and (not own or norm_phone(number) != own):
                return number
        return ""

    async def _save_lead(self, lead_type: str, data: dict) -> dict:
        # Auto-fill phone from the actual calling number — never ask the caller.
        caller_real = self._caller_number()
        phone = (data.get("phone") or "").strip()
        if not phone or phone.lower() in ("calling_number", "unknown", "n/a", "na", ""):
            data["phone"] = caller_real
        lead = {
            "type": lead_type,
            "data": data,
            "timestamp": time.time(),
        }
        self.call_state.setdefault("leads", []).append(lead)
        self.call_state["registered"] = True
        logger.info(f"[{self.call_id}] Lead saved [{lead_type}]: {data}")

        # Store in SQLite and queue the staff WhatsApp alert (app/leads/)
        staff_alerted = await leads.capture(self.call_id, lead_type, caller_real, data)

        # Real-time push so the CRM dashboard updates while the call is live
        _in_background(crm.push("lead.created", self.call_state, extra={"lead": lead}))

        return {
            "status": "registered",
            "lead_type": lead_type,
            "staff_alerted": staff_alerted,
        }