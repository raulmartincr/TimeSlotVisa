"""
Notification abstraction.

Default behaviour: always prints to console so the bot works with zero
external accounts. Additional channels (WhatsApp, email) fire when:
  - The matching env vars are configured, AND
  - A destination (phone / email) is supplied by the caller.

Usage:
    notify("Your slot was found!", phone="+50688887777", email="you@example.com")

To switch channels: no code changes needed — just set the env vars.
"""
import logging
import os

log = logging.getLogger(__name__)


def notify(message: str, phone: str = "", email: str = "") -> None:
    """
    Send a notification via all available channels.

    phone  : customer's WhatsApp number in E.164 format (e.g. "+50688887777")
    email  : customer's email address
    """
    _console(message)

    if phone:
        try:
            _whatsapp(message, phone)
        except Exception as e:
            log.warning(f"WhatsApp notification to {phone} failed: {e}")

    if email:
        try:
            _email(message, email)
        except Exception as e:
            log.warning(f"Email notification to {email} failed: {e}")


# ── Implementations ───────────────────────────────────────────────────────────

def _console(message: str) -> None:
    """Prints to stdout. Works everywhere, no setup required."""
    border = "=" * 60
    print(f"\n{border}\n  NOTIFICACION\n  {message}\n{border}\n")
    log.info(f"[NOTIFY] {message}")


def _whatsapp(message: str, to: str) -> None:
    """
    Send via Twilio WhatsApp.
    Env vars required: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM
    """
    sid   = os.getenv("TWILIO_ACCOUNT_SID", "")
    token = os.getenv("TWILIO_AUTH_TOKEN",  "")
    from_ = os.getenv("TWILIO_FROM",        "")

    if not all([sid, token, from_]):
        log.debug("Twilio env vars not configured — skipping WhatsApp notification")
        return

    from twilio.rest import Client  # type: ignore
    client = Client(sid, token)
    client.messages.create(
        from_=f"whatsapp:{from_}",
        to=f"whatsapp:{to}",
        body=message,
    )
    log.info(f"WhatsApp sent to {to}")


def _email(message: str, to: str) -> None:
    """
    Send via SMTP (Gmail example).
    Env vars required: SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD
    """
    import smtplib
    from email.mime.text import MIMEText

    host     = os.getenv("SMTP_HOST",     "")
    port     = int(os.getenv("SMTP_PORT", "465"))
    user     = os.getenv("SMTP_USER",     "")
    password = os.getenv("SMTP_PASSWORD", "")

    if not all([host, user, password]):
        log.debug("SMTP env vars not configured — skipping email notification")
        return

    msg = MIMEText(message, "plain", "utf-8")
    msg["Subject"] = "Cita de Visa — Actualización"
    msg["From"]    = user
    msg["To"]      = to

    with smtplib.SMTP_SSL(host, port) as server:
        server.login(user, password)
        server.send_message(msg)

    log.info(f"Email sent to {to}")
