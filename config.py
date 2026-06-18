"""
Single-account configuration from environment variables.

Used by `run.py --single` for quick testing of one account without
going through the full database flow.

For multi-tenant production use, credentials live in the database
and CustomerConfig objects are built by manager.py.
"""

import os
from datetime import date, datetime
from dotenv import load_dotenv
from models import CustomerConfig

load_dotenv()


def _require(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val:
        raise ValueError(
            f"Missing required env var: {key}\n"
            f"Copy .env.example → .env and fill in your values."
        )
    return val


def _date(key: str) -> date:
    raw = _require(key)
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{key} must be YYYY-MM-DD, got: {raw!r}")


def single_account_config() -> CustomerConfig:
    """Build a CustomerConfig from .env for single-account testing."""
    return CustomerConfig(
        customer_id=              "env-single",
        portal_email=             _require("PORTAL_EMAIL"),
        portal_password=          _require("PORTAL_PASSWORD"),
        schedule_id=              _require("SCHEDULE_ID"),
        facility_id=              _require("FACILITY_ID"),
        current_appointment_date= _date("CURRENT_APPOINTMENT_DATE"),
        target_date=              _date("TARGET_DATE"),
        dry_run=                  os.getenv("DRY_RUN", "true").lower() == "true",
        poll_min=                 int(os.getenv("POLL_MIN_SECONDS", "30")),
        poll_max=                 int(os.getenv("POLL_MAX_SECONDS", "90")),
        notify_whatsapp=          os.getenv("NOTIFY_WHATSAPP", ""),
        notify_email=             os.getenv("NOTIFY_EMAIL", ""),
    )
