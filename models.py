"""
Data models shared across the application.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


@dataclass
class CustomerConfig:
    """
    Runtime config passed into VisaAgent — one per customer.
    Decoupled from env vars so many agents run concurrently.
    """
    customer_id:              str
    portal_email:             str
    portal_password:          str
    schedule_id:              str
    facility_id:              str
    current_appointment_date: date
    target_date:              date
    dry_run:                  bool = True
    poll_min:                 int  = 30
    poll_max:                 int  = 90
    notify_whatsapp:          str  = ""
    notify_email:             str  = ""
    blocked_weekdays:         list = field(default_factory=list)
    blocked_before_time:       str  = ""
    blocked_after_time:        str  = ""
    blocked_date_ranges:       list = field(default_factory=list)
    blocked_datetime_windows:  list = field(default_factory=list)

    def label(self) -> str:
        return f"[{self.customer_id[:8]}|{self.portal_email}]"


@dataclass
class Customer:
    """Database row. Plain-text password never stored — only the encrypted form."""
    id:                       str
    name:                     str
    contact_email:            str
    contact_whatsapp:         str
    portal_email:             str
    portal_password_enc:      str
    schedule_id:              str
    facility_id:              str
    current_appointment_date: str
    target_date:              str
    status:                   str
    dry_run:                  int
    # Reschedule safety
    reschedule_count:         int  = 0
    max_reschedules:          int  = 2   # portal allows 3; we stop at 2 as a safety buffer
    # Hold-to-book fields
    found_date:               Optional[str] = None   # YYYY-MM-DD
    found_time:               Optional[str] = None   # HH:MM
    found_at:                 Optional[str] = None   # ISO UTC timestamp
    payment_deadline:         Optional[str] = None   # ISO UTC timestamp (found_at + 30min)
    booking_confirmed:        int  = 0               # 1 when payment received, triggers booking
    # Result
    rescheduled_to:           Optional[str] = None
    availability_json:        str           = "{}"
    created_at:               str  = field(default_factory=lambda: _now())
    updated_at:               str  = field(default_factory=lambda: _now())

    # Status constants
    STATUS_PENDING          = "pending_payment"    # enrolled, waiting for activation fee
    STATUS_ACTIVE           = "active"             # fee paid, agent monitoring
    STATUS_AWAITING_PAYMENT = "awaiting_payment"   # rescheduled, waiting for service fee
    STATUS_COMPLETED        = "completed"          # service fee confirmed, all done
    STATUS_PAUSED           = "paused"
    STATUS_FAILED           = "failed"
    STATUS_SLOT_FOUND       = "awaiting_payment"   # alias used in WhatsApp status replies


class EventType:
    STARTED          = "started"
    CHECKED          = "checked"
    SLOT_FOUND       = "slot_found"       # fired just before immediate reschedule
    RESCHEDULED      = "rescheduled"
    PAYMENT_RECEIVED = "payment_received"
    RESCHEDULE_LIMIT = "reschedule_limit"
    ERROR            = "error"
    STOPPED          = "stopped"
    SESSION_REFRESH  = "session_refresh"


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
