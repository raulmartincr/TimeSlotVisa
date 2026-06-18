"""
WhatsApp onboarding bot via Twilio.

State machine that walks a new customer through enrollment over WhatsApp.
Conversation state is persisted in the whatsapp_sessions DB table so the bot
survives process restarts.

Wire Twilio to: POST /api/webhook/whatsapp
No Twilio credentials are needed to develop or test — handle_message() takes
plain strings and returns plain strings; the Flask route wraps the reply in TwiML.

Supported keywords (any state):
  /cancelar  — restart the enrollment conversation
"""

import json
import logging
import os
import re
from datetime import datetime, date as _date, timedelta
from typing import Optional

import database as db
from crypto import encrypt
from models import Customer, EventType

log = logging.getLogger("whatsapp_bot")

# ── States ────────────────────────────────────────────────────────────────────

S_START            = "start"
S_ASK_NAME         = "ask_name"
S_ASK_EMAIL        = "ask_contact_email"
S_ASK_PORTAL_EMAIL = "ask_portal_email"
S_ASK_PORTAL_PW    = "ask_portal_password"
S_ASK_SCHEDULE_ID  = "ask_schedule_id"
S_ASK_CURRENT_DATE = "ask_current_date"
S_ASK_TARGET_DATE  = "ask_target_date"
S_ASK_AVAILABILITY   = "ask_availability"
S_CONFIRM          = "confirm"
S_DONE             = "done"

_CANCEL_WORDS = {"cancelar", "/cancelar", "cancel", "reiniciar", "restart"}

_YES_WORDS = {"sí", "si", "yes", "s", "y", "ok", "correcto", "confirmar", "confirmo"}
_NO_WORDS  = {"no", "n", "nope", "incorrecto", "mal"}


# ── Validation ────────────────────────────────────────────────────────────────

def _is_email(s: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", s))


def _is_date(s: str) -> bool:
    try:
        datetime.strptime(s.strip(), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _is_schedule_id(s: str) -> bool:
    return s.strip().isdigit() and len(s.strip()) >= 6


# ── Confirmation summary ──────────────────────────────────────────────────────

def _parse_availability_text(text: str, today: str, cutoff_date: str) -> dict:
    """
    Regex-based parser for natural-language availability constraints.
    Handles Spanish and English. No external API required.

    Recognised patterns
    -------------------
    Recurring weekday  : "no los viernes", "not on mondays"
    After time         : "después de la 1pm", "after 13:00"
    Before time        : "antes de las 9", "before 9am"
    Between times      : "entre las 10 y las 14", "between 10am and 2pm"
    Date range         : "del 5 al 12 de julio", "July 5 to 12"
    Specific date+window: "martes 13 entre las 10 y las 2", "Tuesday the 13th between 10am and 2pm"
    """
    t = text.lower().strip()
    result: dict = {}

    WEEKDAYS = {
        "lunes": 0, "monday": 0,
        "martes": 1, "tuesday": 1, "tues": 1,
        "miércoles": 2, "miercoles": 2, "wednesday": 2, "wed": 2,
        "jueves": 3, "thursday": 3, "thurs": 3,
        "viernes": 4, "friday": 4, "fri": 4,
        "sábado": 5, "sabado": 5, "saturday": 5, "sat": 5,
        "domingo": 6, "sunday": 6, "sun": 6,
    }
    MONTHS = {
        "enero": 1, "january": 1, "jan": 1,
        "febrero": 2, "february": 2, "feb": 2,
        "marzo": 3, "march": 3, "mar": 3,
        "abril": 4, "april": 4, "apr": 4,
        "mayo": 5, "may": 5,
        "junio": 6, "june": 6, "jun": 6,
        "julio": 7, "july": 7, "jul": 7,
        "agosto": 8, "august": 8, "aug": 8,
        "septiembre": 9, "september": 9, "sep": 9, "sept": 9,
        "octubre": 10, "october": 10, "oct": 10,
        "noviembre": 11, "november": 11, "nov": 11,
        "diciembre": 12, "december": 12, "dec": 12,
    }

    today_year  = int(today[:4])
    today_month = int(today[5:7])

    def _parse_time(s: str) -> Optional[str]:
        m = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', s)
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        ampm = m.group(3)
        if ampm == "pm" and h < 12:
            h += 12
        elif ampm == "am" and h == 12:
            h = 0
        return f"{h:02d}:{mi:02d}" if 0 <= h <= 23 and 0 <= mi <= 59 else None

    def _infer_date(dom: int, month_hint: Optional[int]) -> Optional[str]:
        """Return the nearest YYYY-MM-DD within [today, cutoff_date] for the given day-of-month."""
        for year in [today_year, today_year + 1]:
            for mo in ([month_hint] if month_hint else [today_month, today_month % 12 + 1]):
                try:
                    candidate = f"{year}-{mo:02d}-{dom:02d}"
                    if today <= candidate <= cutoff_date:
                        return candidate
                except ValueError:
                    pass
        return None

    # ── 1. Specific date detection (must run before weekday scan) ─────────────
    # "13 de julio" / "martes 13 de julio" / "july 13" / "tuesday july 13th"
    specific_date: Optional[str] = None

    m = re.search(r'(\d{1,2})\s+de\s+(\w+)', t)           # "13 de julio"
    if m:
        specific_date = _infer_date(int(m.group(1)), MONTHS.get(m.group(2)))

    if not specific_date:
        m = re.search(r'(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?', t)   # "july 13th"
        if m and m.group(1) in MONTHS:
            specific_date = _infer_date(int(m.group(2)), MONTHS[m.group(1)])

    if not specific_date:
        # "martes 13" — weekday + bare number
        for day_name in WEEKDAYS:
            dm = re.search(r'\b' + re.escape(day_name) + r'\s+(\d{1,2})\b', t)
            if dm:
                specific_date = _infer_date(int(dm.group(1)), None)
                break

    # ── 2. Between-times pattern ──────────────────────────────────────────────
    between = re.search(
        r'(?:entre\s+las?\s+|between\s+)(.{2,10}?)\s+(?:y\s+las?\s+|and\s+)(.{2,10})(?:\s|$|[,.])',
        t,
    )
    between_from = _parse_time(between.group(1)) if between else None
    between_to   = _parse_time(between.group(2)) if between else None

    # ── 3. Weekdays (only if no specific date captures that day) ─────────────
    blocked_days = []
    for day_name, day_num in WEEKDAYS.items():
        if re.search(r'\b' + re.escape(day_name) + r'\b', t):
            # Skip if this weekday appears as part of a specific-date reference
            if specific_date or re.search(r'\b' + re.escape(day_name) + r'\s+\d{1,2}\b', t):
                continue
            blocked_days.append(day_num)
    if blocked_days:
        result["blocked_weekdays"] = list(set(blocked_days))

    # ── 4. Apply time constraints ─────────────────────────────────────────────
    if specific_date and between_from and between_to:
        # Specific date + time window → datetime window
        result.setdefault("blocked_datetime_windows", []).append(
            {"date": specific_date, "from": between_from, "to": between_to}
        )
    elif between_from and between_to:
        # General time window → daily before/after
        result["blocked_before_time"] = between_from
        result["blocked_after_time"]  = between_to
    else:
        # Individual after / before patterns
        m = re.search(r'(?:después\s+de\s+las?\s+|after\s+)(\S+(?:\s+[apm]+)?)', t)
        if m:
            tv = _parse_time(m.group(1))
            if tv:
                result["blocked_after_time"] = tv

        m = re.search(r'(?:antes\s+de\s+las?\s+|before\s+)(\S+(?:\s+[apm]+)?)', t)
        if m:
            tv = _parse_time(m.group(1))
            if tv:
                result["blocked_before_time"] = tv

    # ── 5. Date range: "del 5 al 12 de julio" / "july 5 to 12" ──────────────
    dr = re.search(
        r'del?\s+(\d{1,2})\s+(?:de\s+(\w+)\s+)?(?:al?|hasta)\s+(?:el\s+)?(\d{1,2})(?:\s+de\s+(\w+))?',
        t,
    )
    if dr:
        m1 = MONTHS.get(dr.group(2)) if dr.group(2) else None
        m2 = MONTHS.get(dr.group(4)) if dr.group(4) else m1
        start = _infer_date(int(dr.group(1)), m1)
        end   = _infer_date(int(dr.group(3)), m2)
        if start and end:
            result.setdefault("blocked_date_ranges", []).append([start, end])

    if not dr:
        # English: "july 5 to 12" or "july 5-12"
        dr = re.search(r'(\w+)\s+(\d{1,2})\s*(?:to|-)\s*(\d{1,2})', t)
        if dr and dr.group(1) in MONTHS:
            mo = MONTHS[dr.group(1)]
            start = _infer_date(int(dr.group(2)), mo)
            end   = _infer_date(int(dr.group(3)), mo)
            if start and end:
                result.setdefault("blocked_date_ranges", []).append([start, end])

    log.debug(f"Parsed availability: {result}")
    return result


def _format_availability(avail: dict) -> str:
    """Return a human-readable bullet list of parsed availability constraints, or empty string."""
    day_names = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    lines = []
    if avail.get("blocked_weekdays"):
        days_str = ", ".join(day_names[d] for d in avail["blocked_weekdays"] if 0 <= d <= 6)
        lines.append(f"Sin citas los: {days_str}")
    if avail.get("blocked_before_time"):
        lines.append(f"No antes de las: {avail['blocked_before_time']}")
    if avail.get("blocked_after_time"):
        lines.append(f"No después de las: {avail['blocked_after_time']}")
    if avail.get("blocked_date_ranges"):
        for r in avail["blocked_date_ranges"]:
            lines.append(f"Bloqueado del {r[0]} al {r[1]}")
    if avail.get("blocked_datetime_windows"):
        for w in avail["blocked_datetime_windows"]:
            lines.append(f"Bloqueado el {w['date']} de {w['from']} a {w['to']}")
    if not lines:
        return ""
    return "\n*Limitantes entendidas:*\n" + "\n".join(f"  • {l}" for l in lines)


def _confirmation_message(data: dict) -> str:
    avail_section = _format_availability(data.get("availability", {}))
    return (
        "Confirmá tu información:\n\n"
        f"*Nombre:* {data.get('name', '—')}\n"
        f"*Correo contacto:* {data.get('contact_email', '—')}\n"
        f"*Correo portal:* {data.get('portal_email', '—')}\n"
        f"*Schedule ID:* {data.get('schedule_id', '—')}\n"
        f"*Cita actual:* {data.get('current_date', '—')}\n"
        f"*Buscar antes de:* {data.get('target_date', '—')}"
        f"{avail_section}\n\n"
        "¿Es correcto? Respondé *sí* para continuar o *no* para empezar de nuevo."
    )


# ── Enroll helper ─────────────────────────────────────────────────────────────

def _enroll_customer(phone: str, data: dict, base_url: str) -> str:
    """Create the Customer record, return SINPE payment instructions."""
    try:
        password_enc = encrypt(data["portal_password"])
    except Exception as e:
        log.error(f"Encryption failed for WhatsApp enrollment {phone}: {e}")
        return (
            "Hubo un error al guardar tus datos. "
            "Por favor intentá de nuevo más tarde o usá el formulario web."
        )

    facility_id = os.getenv("DEFAULT_FACILITY_ID", "")
    if not facility_id:
        log.warning("DEFAULT_FACILITY_ID not set — customer enrolled without facility_id")

    cid = db.add_customer(
        name=data["name"],
        contact_email=data["contact_email"],
        contact_whatsapp=phone,
        portal_email=data["portal_email"],
        portal_password_enc=password_enc,
        schedule_id=data["schedule_id"],
        facility_id=facility_id,
        current_appointment_date=data["current_date"],
        target_date=data["target_date"],
        dry_run=False,
        availability_json=json.dumps(data.get("availability", {})),
    )
    db.update_status(cid, Customer.STATUS_PENDING)
    db.log_event(cid, EventType.STARTED, "Enrolled via WhatsApp")
    db.update_whatsapp_session(phone, S_DONE, {"customer_id": cid})

    activation_amount = os.getenv("ACTIVATION_FEE_CRC", "4000")
    sinpe_number      = os.getenv("SINPE_NUMBER", "[número pendiente]")
    sinpe_concept     = cid[:6].upper()
    status_url        = f"{base_url}/status/{cid}" if base_url else f"/status/{cid}"

    return (
        f"Registro exitoso!\n\n"
        f"Para activar tu agente, realizá un *SINPE Móvil*:\n\n"
        f"Número: *{sinpe_number}*\n"
        f"Monto: *₡{activation_amount}*\n"
        f"Concepto: *{sinpe_concept}*\n\n"
        f"Incluí el concepto exacto para que podamos identificar tu pago. "
        f"Tu agente arrancará en minutos.\n\n"
        f"Estado de tu agente: {status_url}"
    )


# ── Status reply for already-enrolled customers ───────────────────────────────

def _status_reply(phone: str, base_url: str) -> str:
    session = db.get_whatsapp_session(phone)
    if session:
        data = session["data"] if isinstance(session["data"], dict) else {}
        cid  = data.get("customer_id")
        if cid:
            customer = db.get_customer(cid)
            if customer:
                status_url = f"{base_url}/status/{cid}" if base_url else f"/status/{cid}"
                labels = {
                    Customer.STATUS_PENDING:    "esperando confirmación de pago de activación",
                    Customer.STATUS_ACTIVE:     "buscando activamente",
                    Customer.STATUS_SLOT_FOUND: "¡encontramos una cita! Esperando confirmación de pago",
                    Customer.STATUS_COMPLETED:  f"cita reagendada a {customer.rescheduled_to}",
                    Customer.STATUS_PAUSED:     "pausado temporalmente",
                    Customer.STATUS_FAILED:     "error — contactanos",
                }
                label = labels.get(customer.status, customer.status)
                return (
                    f"Estado de tu agente: *{label}*\n\n"
                    f"Cita actual: {customer.current_appointment_date}\n"
                    f"Buscar antes de: {customer.target_date}\n\n"
                    f"Más detalles: {status_url}"
                )

    return (
        "No encontré una cuenta activa para tu número.\n\n"
        "Si querés registrarte, escribí cualquier mensaje para comenzar."
    )


# ── Main entry point ──────────────────────────────────────────────────────────

def handle_message(phone: str, body: str, base_url: str = "") -> str:
    """
    Process one inbound WhatsApp message and return the reply text.

    phone    : E.164 number, e.g. "+50688887777"
    body     : message text from the customer
    base_url : app root URL for building status links, e.g. "https://myapp.com"

    Returns plain text — the caller (Flask route) wraps it in TwiML.
    """
    text = body.strip()

    # Cancel / restart at any point
    if text.lower() in _CANCEL_WORDS:
        db.reset_whatsapp_session(phone)
        return (
            "Ok, empezamos de nuevo.\n\n"
            "Hola! Soy el asistente de *Visa Bot CR*. "
            "Te ayudo a adelantar tu cita de visa americana.\n\n"
            "¿Cuál es tu nombre completo?"
        )

    # Load or create session
    session = db.get_whatsapp_session(phone)
    if not session:
        db.create_whatsapp_session(phone)
        session = {"state": S_START, "data": {}}

    state = session["state"]
    data  = session["data"] if isinstance(session["data"], dict) else {}

    # ── S_START: any first message triggers the welcome prompt ───────────────
    if state == S_START:
        db.update_whatsapp_session(phone, S_ASK_NAME, data)
        return (
            "Hola! Soy el asistente de *Visa Bot CR*. "
            "Te ayudo a adelantar tu cita de visa americana.\n\n"
            "¿Cuál es tu nombre completo?"
        )

    # ── Collect name ─────────────────────────────────────────────────────────
    if state == S_ASK_NAME:
        if len(text) < 2:
            return "Por favor ingresá tu nombre completo."
        data["name"] = text
        db.update_whatsapp_session(phone, S_ASK_EMAIL, data)
        return "¿Cuál es tu correo electrónico de contacto?"

    # ── Collect contact email ─────────────────────────────────────────────────
    if state == S_ASK_EMAIL:
        if not _is_email(text):
            return "Ese no parece un correo válido. Intentá de nuevo (ej: juan@gmail.com):"
        data["contact_email"] = text.lower()
        db.update_whatsapp_session(phone, S_ASK_PORTAL_EMAIL, data)
        return (
            "¿Cuál es el correo con el que entrás al portal de la embajada?\n"
            "(ais.usvisa-info.com)"
        )

    # ── Collect portal email ─────────────────────────────────────────────────
    if state == S_ASK_PORTAL_EMAIL:
        if not _is_email(text):
            return "Ese no parece un correo válido. Intentá de nuevo:"
        data["portal_email"] = text.lower()
        db.update_whatsapp_session(phone, S_ASK_PORTAL_PW, data)
        return (
            "¿Cuál es tu contraseña del portal?\n"
            "(Se guarda encriptada y solo se usa para acceder al portal en tu nombre.)"
        )

    # ── Collect portal password ──────────────────────────────────────────────
    if state == S_ASK_PORTAL_PW:
        if len(text) < 4:
            return "La contraseña parece muy corta. Intentá de nuevo:"
        data["portal_password"] = text
        db.update_whatsapp_session(phone, S_ASK_SCHEDULE_ID, data)
        return (
            "¿Cuál es tu *Schedule ID*?\n\n"
            "Es el número en la URL al reagendar en el portal:\n"
            "ais.usvisa-info.com/es-cr/niv/schedule/*XXXXXXXX*/appointment"
        )

    # ── Collect schedule ID ──────────────────────────────────────────────────
    if state == S_ASK_SCHEDULE_ID:
        if not _is_schedule_id(text):
            return "El Schedule ID debe ser solo números (ej: 12345678). Intentá de nuevo:"
        data["schedule_id"] = text.strip()
        db.update_whatsapp_session(phone, S_ASK_CURRENT_DATE, data)
        return (
            "¿Cuál es la fecha de tu cita actual?\n"
            "Formato: AAAA-MM-DD (ej: 2027-06-15)"
        )

    # ── Collect current appointment date ─────────────────────────────────────
    if state == S_ASK_CURRENT_DATE:
        if not _is_date(text):
            return "Fecha inválida. Usá el formato AAAA-MM-DD (ej: 2027-06-15):"
        data["current_date"] = text.strip()
        db.update_whatsapp_session(phone, S_ASK_TARGET_DATE, data)
        return (
            "¿Hasta qué fecha querés que busquemos?\n"
            "Solo reagendaremos si encontramos algo *antes* de esta fecha.\n"
            "Formato: AAAA-MM-DD (ej: 2026-09-01)"
        )

    # ── Collect target date ──────────────────────────────────────────────────
    if state == S_ASK_TARGET_DATE:
        if not _is_date(text):
            return "Fecha inválida. Usá el formato AAAA-MM-DD (ej: 2026-09-01):"
        target  = datetime.strptime(text.strip(), "%Y-%m-%d")
        current = datetime.strptime(data["current_date"], "%Y-%m-%d")
        if target >= current:
            return (
                f"La fecha límite debe ser anterior a tu cita actual "
                f"({data['current_date']}). Intentá de nuevo:"
            )
        data["target_date"] = text.strip()
        db.update_whatsapp_session(phone, S_ASK_AVAILABILITY, data)
        return (
            "¿Hay alguna limitante de cuándo podrías ir a una cita que agendemos "
            "entre hoy y tu cita agendada actualmente?\n\n"
            "Respondé *no* si podés ir en cualquier momento.\n"
            "O describilo libremente, por ejemplo:\n"
            "  _No puedo los viernes_\n"
            "  _No después de la 1pm_\n"
            "  _El martes 13 entre las 10am y 2pm no puedo_"
        )

    # ── Collect availability constraints (single open-ended question) ─────────
    if state == S_ASK_AVAILABILITY:
        _no = {"no", "n", "ninguno", "ninguna", "none", "nope", "nada",
               "sin restricciones", "no hay", "no tengo", "cualquier momento"}
        if text.lower().strip() in _no:
            data["availability"] = {}
        else:
            today    = datetime.utcnow().strftime("%Y-%m-%d")
            cutoff   = data.get("current_date", today)
            data["availability"] = _parse_availability_text(text, today, cutoff)
        db.update_whatsapp_session(phone, S_CONFIRM, data)
        return _confirmation_message(data)

    # ── Confirmation ─────────────────────────────────────────────────────────
    if state == S_CONFIRM:
        if text.lower() in _YES_WORDS:
            return _enroll_customer(phone, data, base_url)
        if text.lower() in _NO_WORDS:
            db.update_whatsapp_session(phone, S_ASK_NAME, {})
            return "Entendido. Empezamos de nuevo.\n\n¿Cuál es tu nombre completo?"
        return (
            "Por favor respondé *sí* para confirmar o *no* para empezar de nuevo.\n\n"
            + _confirmation_message(data)
        )

    # ── Already enrolled ─────────────────────────────────────────────────────
    if state == S_DONE:
        return _status_reply(phone, base_url)

    # Fallback: reset to start
    db.reset_whatsapp_session(phone)
    return "Algo salió mal. Empezamos de nuevo.\n\n¿Cuál es tu nombre completo?"
