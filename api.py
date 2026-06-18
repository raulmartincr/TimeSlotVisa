"""
Flask web API and admin dashboard.

Routes
------
GET  /                           Enrollment landing page
POST /api/enroll                 Submit enrollment form (creates pending customer)
GET  /admin                      Admin dashboard  [basic-auth protected]
POST /api/admin/confirm/<id>     Confirm activation payment → status: active
POST /api/admin/pause/<id>       Pause a running agent
POST /api/admin/resume/<id>      Resume a paused agent
POST /api/admin/book/<id>        Confirm slot payment → booking_confirmed=1
GET  /api/admin/events/<id>      Recent event log for a customer (JSON)
GET  /status/<id>                Public customer status page

Payment webhooks
POST /api/webhook/payment         PayPhone / payment provider callback (stub)
POST /api/webhook/whatsapp        Twilio inbound WhatsApp messages (onboarding bot)
"""

import hashlib
import hmac
import os
import functools
import logging
from datetime import datetime

from flask import (
    Flask, request, jsonify, render_template,
    redirect, url_for, Response
)
from dotenv import load_dotenv

import database as db
from crypto import encrypt
from models import Customer, EventType

load_dotenv()

log = logging.getLogger("api")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", os.urandom(24).hex())


@app.template_filter("format_deadline")
def format_deadline(dt_str: str) -> str:
    """Format ISO UTC timestamp as a human-readable string for admin views."""
    if not dt_str:
        return "—"
    try:
        dt = datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%SZ")
        return dt.strftime("%d/%m/%Y %H:%M UTC")
    except (ValueError, TypeError):
        return dt_str

ADMIN_USER     = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

# Costa Rica has one facility — pre-fill it so customers don't have to know this
DEFAULT_FACILITY_ID = os.getenv("DEFAULT_FACILITY_ID", "")


# ── Auth ──────────────────────────────────────────────────────────────────────

def _require_admin(f):
    """HTTP Basic Auth decorator for admin routes."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not ADMIN_PASSWORD:
            return Response(
                "Set ADMIN_PASSWORD in .env before using the admin UI.",
                403,
            )
        auth = request.authorization
        if not auth or auth.username != ADMIN_USER or auth.password != ADMIN_PASSWORD:
            return Response(
                "Unauthorized",
                401,
                {"WWW-Authenticate": 'Basic realm="Visa Bot Admin"'},
            )
        return f(*args, **kwargs)
    return decorated


# ── Public routes ─────────────────────────────────────────────────────────────

@app.route("/")
def landing():
    return render_template("landing.html")


@app.route("/enroll")
def enroll_page():
    return render_template("index.html")


@app.route("/api/enroll", methods=["POST"])
def enroll():
    """
    Accepts JSON enrollment submission.
    Creates a customer with status=pending_payment.
    Returns the customer ID and SINPE payment instructions.
    """
    data = request.get_json(force=True)

    required = [
        "name", "contact_email", "portal_email", "portal_password",
        "schedule_id", "current_appointment_date", "target_date",
    ]
    missing = [f for f in required if not data.get(f, "").strip()]
    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    # Encrypt the portal password before storing
    try:
        password_enc = encrypt(data["portal_password"])
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    facility_id = data.get("facility_id", DEFAULT_FACILITY_ID).strip()
    if not facility_id:
        return jsonify({"error": "facility_id is required (or set DEFAULT_FACILITY_ID in .env)"}), 400

    cid = db.add_customer(
        name=data["name"].strip(),
        contact_email=data["contact_email"].strip(),
        contact_whatsapp=data.get("contact_whatsapp", "").strip(),
        portal_email=data["portal_email"].strip(),
        portal_password_enc=password_enc,
        schedule_id=data["schedule_id"].strip(),
        facility_id=facility_id,
        current_appointment_date=data["current_appointment_date"].strip(),
        target_date=data["target_date"].strip(),
        dry_run=False,  # real customers always run live
    )

    # Set initial status to pending (waiting for activation payment)
    db.update_status(cid, Customer.STATUS_PENDING)
    db.log_event(cid, EventType.STARTED, "Enrollment submitted via web form")

    activation_amount = os.getenv("ACTIVATION_FEE_CRC", "4000")
    sinpe_number      = os.getenv("SINPE_NUMBER", "")
    sinpe_concept     = cid[:6].upper()  # short reference for matching

    return jsonify({
        "customer_id": cid,
        "status": "pending_payment",
        "payment": {
            "amount_crc":   activation_amount,
            "sinpe_number": sinpe_number,
            "concept":      sinpe_concept,
            "instructions": (
                f"Realizá un SINPE Móvil de ₡{activation_amount} "
                f"al número {sinpe_number}, concepto: {sinpe_concept}. "
                f"Tu agente iniciará en minutos."
            ),
        },
    }), 201


# ── Payment webhook (stub) ────────────────────────────────────────────────────

@app.route("/api/webhook/payment", methods=["POST"])
def payment_webhook():
    """
    Stub for PayPhone / payment provider webhook.
    When wired up, this receives a POST with the payment reference,
    matches it to a customer, and activates their agent.

    TODO: verify webhook signature before trusting the payload.
    """
    data = request.get_json(force=True)
    reference = data.get("reference", "").upper()

    if not reference:
        return jsonify({"error": "Missing reference"}), 400

    # Find customer whose SINPE concept matches the reference
    all_customers = db.list_customers(status=Customer.STATUS_PENDING)
    matched = next(
        (c for c in all_customers if c.id[:6].upper() == reference),
        None,
    )

    if not matched:
        log.warning(f"Payment webhook: no pending customer for reference '{reference}'")
        return jsonify({"error": "Customer not found"}), 404

    db.update_status(matched.id, Customer.STATUS_ACTIVE)
    db.log_event(matched.id, EventType.STARTED, f"Payment confirmed via webhook (ref={reference})")
    log.info(f"Payment confirmed for customer {matched.id[:8]} via webhook")

    return jsonify({"status": "activated", "customer_id": matched.id}), 200


# ── Admin routes ──────────────────────────────────────────────────────────────

@app.route("/admin")
@_require_admin
def admin():
    customers = db.list_customers()
    stats = {
        "total":            len(customers),
        "pending":          sum(1 for c in customers if c.status == Customer.STATUS_PENDING),
        "active":           sum(1 for c in customers if c.status == Customer.STATUS_ACTIVE),
        "awaiting_payment": sum(1 for c in customers if c.status == Customer.STATUS_AWAITING_PAYMENT),
        "completed":        sum(1 for c in customers if c.status == Customer.STATUS_COMPLETED),
        "paused":           sum(1 for c in customers if c.status == Customer.STATUS_PAUSED),
        "failed":           sum(1 for c in customers if c.status == Customer.STATUS_FAILED),
    }
    return render_template("admin.html", customers=customers, stats=stats)


@app.route("/api/admin/confirm/<customer_id>", methods=["POST"])
@_require_admin
def admin_confirm(customer_id: str):
    """Manually confirm payment → activate the customer's agent."""
    customer = db.get_customer(customer_id)
    if not customer:
        return jsonify({"error": "Not found"}), 404

    db.update_status(customer_id, Customer.STATUS_ACTIVE)
    db.log_event(customer_id, EventType.STARTED, "Payment confirmed manually by admin")
    return jsonify({"status": "active"}), 200


@app.route("/api/admin/pause/<customer_id>", methods=["POST"])
@_require_admin
def admin_pause(customer_id: str):
    customer = db.get_customer(customer_id)
    if not customer:
        return jsonify({"error": "Not found"}), 404

    db.update_status(customer_id, Customer.STATUS_PAUSED)
    db.log_event(customer_id, EventType.STOPPED, "Paused by admin")
    return jsonify({"status": "paused"}), 200


@app.route("/api/admin/resume/<customer_id>", methods=["POST"])
@_require_admin
def admin_resume(customer_id: str):
    customer = db.get_customer(customer_id)
    if not customer:
        return jsonify({"error": "Not found"}), 404

    db.update_status(customer_id, Customer.STATUS_ACTIVE)
    db.log_event(customer_id, EventType.STARTED, "Resumed by admin")
    return jsonify({"status": "active"}), 200


@app.route("/api/admin/payment/<customer_id>", methods=["POST"])
@_require_admin
def admin_payment(customer_id: str):
    """
    Mark the service fee as received for an awaiting_payment customer.
    Transitions the customer to completed.
    """
    customer = db.get_customer(customer_id)
    if not customer:
        return jsonify({"error": "Not found"}), 404

    if customer.status != Customer.STATUS_AWAITING_PAYMENT:
        return jsonify({
            "error": f"Customer status is '{customer.status}', expected 'awaiting_payment'"
        }), 400

    db.confirm_service_payment(customer_id)
    db.log_event(
        customer_id,
        EventType.PAYMENT_RECEIVED,
        f"Service fee confirmed by admin — rescheduled to {customer.rescheduled_to}",
    )
    return jsonify({"status": "completed", "rescheduled_to": customer.rescheduled_to}), 200


@app.route("/api/admin/events/<customer_id>")
@_require_admin
def admin_events(customer_id: str):
    events = db.get_events(customer_id, limit=50)
    return jsonify(events), 200


# ── Customer status page (public, no auth) ───────────────────────────────────

@app.route("/status/<customer_id>")
def customer_status(customer_id: str):
    """
    Public status page — customers can check their agent without admin access.
    Shows status and last activity only; no sensitive data exposed.
    """
    customer = db.get_customer(customer_id)
    if not customer:
        return render_template("status.html", customer=None), 404

    recent_events = db.get_events(customer_id, limit=5)
    return render_template("status.html", customer=customer, events=recent_events)


# ── Twilio helpers ────────────────────────────────────────────────────────────

def _verify_twilio_signature(req) -> bool:
    """
    Validate the X-Twilio-Signature header on inbound webhook requests.
    Returns True unconditionally when TWILIO_WEBHOOK_SECRET is not set (dev mode).
    """
    secret = os.getenv("TWILIO_WEBHOOK_SECRET", "")
    if not secret:
        log.debug("TWILIO_WEBHOOK_SECRET not set — skipping signature check (dev mode)")
        return True
    try:
        from twilio.request_validator import RequestValidator  # type: ignore
        validator = RequestValidator(secret)
        return validator.validate(
            req.url,
            req.form.to_dict(),
            req.headers.get("X-Twilio-Signature", ""),
        )
    except ImportError:
        log.warning("twilio package not installed — skipping signature verification")
        return True
    except Exception as e:
        log.error(f"Twilio signature verification error: {e}")
        return False


# ── WhatsApp inbound webhook ──────────────────────────────────────────────────

@app.route("/api/webhook/whatsapp", methods=["POST"])
def whatsapp_webhook():
    """
    Receives inbound WhatsApp messages from Twilio and routes them through
    the onboarding state machine.

    Point your Twilio WhatsApp number's "A message comes in" webhook here.
    """
    if not _verify_twilio_signature(request):
        log.warning("WhatsApp webhook: invalid Twilio signature — request rejected")
        return Response("Forbidden", 403)

    from_  = request.form.get("From", "")   # e.g. "whatsapp:+50688887777"
    body   = request.form.get("Body", "").strip()
    phone  = from_.replace("whatsapp:", "").strip()

    if not phone:
        return Response("Bad Request", 400)

    base_url = request.host_url.rstrip("/")

    from whatsapp_bot import handle_message
    reply = handle_message(phone, body, base_url)

    # Escape XML special chars in the reply
    safe_reply = (
        reply
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )

    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Message>{safe_reply}</Message></Response>"
    )
    return Response(twiml, mimetype="text/xml")


# ── Dev server ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    db.init_db()
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug)
