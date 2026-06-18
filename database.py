"""
SQLite persistence layer.

Tables:
  customers  — one row per enrolled customer
  events     — append-only activity log per customer

migrate_db() adds new columns to existing databases safely — call it on startup
alongside init_db() so upgrades happen automatically.
"""

import json
import sqlite3
import uuid
import os
from datetime import datetime, timedelta
from typing import Optional

from models import Customer, EventType

DB_PATH = os.getenv("DB_PATH", "visa_bot.db")


# ── Schema ────────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id                       TEXT PRIMARY KEY,
    name                     TEXT NOT NULL,
    contact_email            TEXT NOT NULL,
    contact_whatsapp         TEXT NOT NULL DEFAULT '',
    portal_email             TEXT NOT NULL,
    portal_password_enc      TEXT NOT NULL,
    schedule_id              TEXT NOT NULL,
    facility_id              TEXT NOT NULL,
    current_appointment_date TEXT NOT NULL,
    target_date              TEXT NOT NULL,
    status                   TEXT NOT NULL DEFAULT 'active',
    dry_run                  INTEGER NOT NULL DEFAULT 1,
    reschedule_count         INTEGER NOT NULL DEFAULT 0,
    max_reschedules          INTEGER NOT NULL DEFAULT 2,
    found_date               TEXT,
    found_time               TEXT,
    found_at                 TEXT,
    payment_deadline         TEXT,
    booking_confirmed        INTEGER NOT NULL DEFAULT 0,
    rescheduled_to           TEXT,
    availability_json        TEXT NOT NULL DEFAULT '{}',
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    message     TEXT,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id)
);

CREATE TABLE IF NOT EXISTS whatsapp_sessions (
    phone      TEXT PRIMARY KEY,
    state      TEXT NOT NULL DEFAULT 'start',
    data       TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Columns added after initial release — applied by migrate_db()
_MIGRATIONS = [
    ("customers", "reschedule_count",  "INTEGER NOT NULL DEFAULT 0"),
    ("customers", "max_reschedules",   "INTEGER NOT NULL DEFAULT 2"),
    ("customers", "found_date",        "TEXT"),
    ("customers", "found_time",        "TEXT"),
    ("customers", "found_at",          "TEXT"),
    ("customers", "payment_deadline",  "TEXT"),
    ("customers", "booking_confirmed", "INTEGER NOT NULL DEFAULT 0"),
    ("customers", "availability_json", "TEXT NOT NULL DEFAULT '{}'"),
]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create tables if they don't exist. Safe to call every startup."""
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def migrate_db() -> None:
    """
    Add any missing columns to an existing database.
    Safe to run repeatedly — skips columns that already exist.
    """
    with _connect() as conn:
        for table, column, definition in _MIGRATIONS:
            existing = [
                row[1]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            ]
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_customer(row: sqlite3.Row) -> Customer:
    return Customer(
        id=row["id"],
        name=row["name"],
        contact_email=row["contact_email"],
        contact_whatsapp=row["contact_whatsapp"],
        portal_email=row["portal_email"],
        portal_password_enc=row["portal_password_enc"],
        schedule_id=row["schedule_id"],
        facility_id=row["facility_id"],
        current_appointment_date=row["current_appointment_date"],
        target_date=row["target_date"],
        status=row["status"],
        dry_run=row["dry_run"],
        reschedule_count=row["reschedule_count"],
        max_reschedules=row["max_reschedules"],
        found_date=row["found_date"],
        found_time=row["found_time"],
        found_at=row["found_at"],
        payment_deadline=row["payment_deadline"],
        booking_confirmed=row["booking_confirmed"],
        rescheduled_to=row["rescheduled_to"],
        availability_json=row["availability_json"] if "availability_json" in row.keys() else "{}",
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ── Customer CRUD ─────────────────────────────────────────────────────────────

def add_customer(
    name: str,
    contact_email: str,
    contact_whatsapp: str,
    portal_email: str,
    portal_password_enc: str,
    schedule_id: str,
    facility_id: str,
    current_appointment_date: str,
    target_date: str,
    dry_run: bool = True,
    max_reschedules: int = 2,
    availability_json: str = "{}",
) -> str:
    cid = str(uuid.uuid4())
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO customers (
                id, name, contact_email, contact_whatsapp,
                portal_email, portal_password_enc,
                schedule_id, facility_id,
                current_appointment_date, target_date,
                status, dry_run, max_reschedules,
                availability_json,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                cid, name, contact_email, contact_whatsapp,
                portal_email, portal_password_enc,
                schedule_id, facility_id,
                current_appointment_date, target_date,
                Customer.STATUS_ACTIVE, int(dry_run), max_reschedules,
                availability_json,
                now, now,
            ),
        )
    return cid


def get_customer(customer_id: str) -> Optional[Customer]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (customer_id,)
        ).fetchone()
    return _row_to_customer(row) if row else None


def list_customers(status: Optional[str] = None) -> list[Customer]:
    with _connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM customers WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM customers ORDER BY created_at DESC"
            ).fetchall()
    return [_row_to_customer(r) for r in rows]


def update_status(
    customer_id: str,
    status: str,
    rescheduled_to: Optional[str] = None,
) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE customers SET status=?, rescheduled_to=?, updated_at=? WHERE id=?",
            (status, rescheduled_to, _now(), customer_id),
        )


def update_appointment_date(customer_id: str, new_date: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE customers SET current_appointment_date=?, updated_at=? WHERE id=?",
            (new_date, _now(), customer_id),
        )


# ── Reschedule-first payment flow ─────────────────────────────────────────────

def set_awaiting_payment(
    customer_id: str,
    rescheduled_to: str,
    deadline_hours: int = 24,
) -> None:
    """
    Called immediately after a successful reschedule.
    Transitions status to awaiting_payment and records the new appointment date
    and the payment deadline (default 24 hours).
    """
    now      = datetime.utcnow()
    deadline = now + timedelta(hours=deadline_hours)
    with _connect() as conn:
        conn.execute(
            """
            UPDATE customers SET
                status           = ?,
                rescheduled_to   = ?,
                payment_deadline = ?,
                updated_at       = ?
            WHERE id = ?
            """,
            (
                Customer.STATUS_AWAITING_PAYMENT,
                rescheduled_to,
                deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
                _now(),
                customer_id,
            ),
        )


def confirm_service_payment(customer_id: str) -> None:
    """
    Service fee received for an awaiting_payment customer.
    Transitions to completed.
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE customers SET status=?, updated_at=? WHERE id=?",
            (Customer.STATUS_COMPLETED, _now(), customer_id),
        )


def increment_reschedule_count(customer_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE customers SET reschedule_count = reschedule_count + 1, updated_at=? WHERE id=?",
            (_now(), customer_id),
        )


# ── Event log ─────────────────────────────────────────────────────────────────

def log_event(customer_id: str, event_type: str, message: str = "") -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO events (customer_id, event_type, message, created_at) VALUES (?,?,?,?)",
            (customer_id, event_type, message, _now()),
        )


def get_events(customer_id: str, limit: int = 20) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT event_type, message, created_at FROM events "
            "WHERE customer_id=? ORDER BY id DESC LIMIT ?",
            (customer_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# ── WhatsApp onboarding sessions ──────────────────────────────────────────────

def get_whatsapp_session(phone: str) -> Optional[dict]:
    """Return {"state": str, "data": dict} or None if no session exists."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT state, data FROM whatsapp_sessions WHERE phone = ?", (phone,)
        ).fetchone()
    if not row:
        return None
    return {
        "state": row["state"],
        "data":  json.loads(row["data"]) if row["data"] else {},
    }


def create_whatsapp_session(phone: str) -> None:
    """Create a new session at state=start. No-op if already exists."""
    now = _now()
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO whatsapp_sessions "
            "(phone, state, data, created_at, updated_at) VALUES (?,?,?,?,?)",
            (phone, "start", "{}", now, now),
        )


def update_whatsapp_session(phone: str, state: str, data: dict) -> None:
    """Advance session to a new state with updated data payload."""
    with _connect() as conn:
        conn.execute(
            "UPDATE whatsapp_sessions SET state=?, data=?, updated_at=? WHERE phone=?",
            (state, json.dumps(data), _now(), phone),
        )


def reset_whatsapp_session(phone: str) -> None:
    """Reset session to start state, clearing all collected data."""
    create_whatsapp_session(phone)   # no-op if already exists
    with _connect() as conn:
        conn.execute(
            "UPDATE whatsapp_sessions SET state='start', data='{}', updated_at=? WHERE phone=?",
            (_now(), phone),
        )
