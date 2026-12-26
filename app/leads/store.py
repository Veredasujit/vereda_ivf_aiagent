"""
SQLite storage.

  leads   one row per call and lead type, holding everything the caller gave
  outbox  WhatsApp messages, pending until the gateway accepts them

The outbox lives on disk, so a message survives a restart or a gateway outage.
"""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id       TEXT NOT NULL,
    lead_type     TEXT NOT NULL,
    name          TEXT,
    phone         TEXT,
    caller_number TEXT,
    city          TEXT,
    details       TEXT NOT NULL,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    UNIQUE (call_id, lead_type)
);
CREATE TABLE IF NOT EXISTS outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id         INTEGER NOT NULL,
    to_number       TEXT NOT NULL,
    text            TEXT NOT NULL,
    audience        TEXT NOT NULL DEFAULT 'staff',
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error      TEXT,
    created_at      REAL NOT NULL,
    sent_at         REAL
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox (status, next_attempt_at);
"""


class LeadStore:

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)    # patient details: readable by this user only
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(outbox)")}
        if "audience" not in columns:    # database made by an earlier version
            self._db.execute("ALTER TABLE outbox ADD COLUMN audience TEXT NOT NULL DEFAULT 'staff'")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ── leads ──────────────────────────────────────────────────────────────

    def save_lead(
        self, call_id: str, lead_type: str, caller_number: str, details: dict
    ) -> tuple[dict, bool, bool]:
        """
        Insert the lead, or merge new details into the one from the same call.
        Returns (lead, is_new, changed).
        """
        new = {k: v for k, v in details.items() if v not in (None, "")}
        now = time.time()

        with self._lock:
            row = self._db.execute(
                "SELECT * FROM leads WHERE call_id=? AND lead_type=?", (call_id, lead_type)
            ).fetchone()
            old = json.loads(row["details"]) if row else {}
            merged = {**old, **new}

            if row is None or merged != old:
                self._db.execute(
                    "INSERT INTO leads (call_id, lead_type, name, phone, caller_number,"
                    " city, details, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT (call_id, lead_type) DO UPDATE SET name=excluded.name,"
                    " phone=excluded.phone, city=excluded.city, details=excluded.details,"
                    " updated_at=excluded.updated_at",
                    (
                        call_id, lead_type,
                        merged.get("name") or merged.get("caller_name"),
                        merged.get("phone") or caller_number,
                        caller_number, merged.get("city"),
                        json.dumps(merged, ensure_ascii=False), now, now,
                    ),
                )
            saved = dict(self._db.execute(
                "SELECT * FROM leads WHERE call_id=? AND lead_type=?", (call_id, lead_type)
            ).fetchone())

        saved["details"] = merged
        return saved, row is None, merged != old

    def list_leads(self, limit: int = 1000) -> tuple[list[dict], int]:
        """Newest leads with their WhatsApp messages, plus the total count."""
        with self._lock:
            total = self._db.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            leads = [dict(r) for r in self._db.execute(
                "SELECT * FROM leads ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            )]
            messages = self._db.execute(
                "SELECT lead_id, to_number, audience, status, attempts, last_error, sent_at"
                " FROM outbox WHERE lead_id IN"
                " (SELECT id FROM leads ORDER BY created_at DESC, id DESC LIMIT ?)"
                " ORDER BY id",
                (limit,),
            ).fetchall()

        by_lead: dict[int, dict] = {}
        for row in messages:
            # The latest message per receiver is the one that counts.
            receiver = (row["audience"], row["to_number"])
            by_lead.setdefault(row["lead_id"], {})[receiver] = dict(row)
        for lead in leads:
            lead["details"] = json.loads(lead["details"])
            lead["messages"] = list(by_lead.get(lead["id"], {}).values())
        return leads, total

    def retry_failed(self, lead_id: int) -> int:
        """Queue the failed messages of one lead again. Returns how many."""
        with self._lock:
            return self._db.execute(
                "UPDATE outbox SET status='pending', attempts=0, next_attempt_at=?"
                " WHERE lead_id=? AND status='failed' AND id IN"
                " (SELECT MAX(id) FROM outbox WHERE lead_id=? GROUP BY to_number, audience)",
                (time.time(), lead_id, lead_id),
            ).rowcount

    # ── outbox ─────────────────────────────────────────────────────────────

    def queue_message(
        self, lead_id: int, to_number: str, audience: str, text: str, delay: float
    ) -> None:
        """Queue a message, or replace the text of one that has not gone out yet."""
        now = time.time()
        with self._lock:
            updated = self._db.execute(
                "UPDATE outbox SET text=? WHERE lead_id=? AND to_number=? AND audience=?"
                " AND status='pending'",
                (text, lead_id, to_number, audience),
            ).rowcount
            if not updated:
                self._db.execute(
                    "INSERT INTO outbox (lead_id, to_number, audience, text, next_attempt_at,"
                    " created_at) VALUES (?,?,?,?,?,?)",
                    (lead_id, to_number, audience, text, now + delay, now),
                )

    def has_sent(self, lead_id: int, to_number: str, audience: str) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM outbox WHERE lead_id=? AND to_number=? AND audience=? AND status='sent'",
                (lead_id, to_number, audience),
            ).fetchone() is not None

    def due_messages(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM outbox WHERE status='pending' AND next_attempt_at<=?"
                " ORDER BY next_attempt_at LIMIT ?",
                (time.time(), limit),
            )]

    def mark_sent(self, message: dict) -> None:
        # If the text changed while it was being sent, the row stays pending
        # and the newer text goes out next.
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET status='sent', sent_at=?, attempts=attempts+1,"
                " last_error=NULL WHERE id=? AND text=?",
                (time.time(), message["id"], message["text"]),
            )

    def mark_retry(self, message_id: int, error: str, delay: float) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=?, next_attempt_at=? WHERE id=?",
                (error[:500], time.time() + delay, message_id),
            )

    def mark_failed(self, message_id: int, error: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                (error[:500], message_id),
            )
