"""
CLI entry point for the Visa Bot.

Commands
--------
python run.py                          Start all active customers (multi-tenant)
python run.py --single                 Run one account from .env (for testing)
python run.py --discover               Discover SCHEDULE_ID / FACILITY_ID from .env account
python run.py --add                    Interactive prompt to enroll a new customer
python run.py --list                   Show all customers and their status
python run.py --log  <customer_id>     Show recent events for a customer
python run.py --stop <customer_id>     Pause a running agent
python run.py --keygen                 Generate a new ENCRYPTION_KEY
python run.py --serve                  Start the web UI (enrollment + admin)
python run.py --all                    Start agents + web UI together
"""

import os
import sys
import logging
import getpass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("run")


# ── Commands ──────────────────────────────────────────────────────────────────

def cmd_start_all() -> None:
    import database as db
    from manager import AgentManager
    db.init_db()
    AgentManager().run_forever()


def cmd_single() -> None:
    """Single-account mode using .env — useful for testing before adding to DB."""
    from config import single_account_config
    from bot import VisaAgent
    from notifier import notify

    cfg = single_account_config()

    def on_done(cfg, new_date, new_time):
        notify(
            f"Cita adelantada: {new_date.strftime('%d/%m/%Y')} a las {new_time}.\n"
            f"Revisá tu correo de confirmación."
        )

    agent = VisaAgent(cfg, on_rescheduled=on_done)
    agent.run()


def cmd_discover() -> None:
    """Log in with .env credentials and print schedule/facility IDs."""
    from config import single_account_config
    from bot import VisaAgent

    cfg = single_account_config()
    agent = VisaAgent(cfg)
    agent.login()
    agent.discover()


def cmd_add() -> None:
    """Interactively enroll a new customer into the database."""
    import database as db
    from crypto import encrypt

    db.init_db()

    print("\n── Add New Customer ─────────────────────────────")
    name             = input("Full name              : ").strip()
    contact_email    = input("Contact email          : ").strip()
    contact_whatsapp = input("WhatsApp (+506...)     : ").strip()
    portal_email     = input("Portal email           : ").strip()
    portal_password  = getpass.getpass("Portal password        : ")
    schedule_id      = input("Schedule ID            : ").strip()
    facility_id      = input("Facility ID            : ").strip()
    current_date     = input("Current appt (YYYY-MM-DD): ").strip()
    target_date      = input("Target date  (YYYY-MM-DD): ").strip()
    dry_run_input    = input("Dry run? [Y/n]         : ").strip().lower()
    dry_run          = dry_run_input != "n"

    password_enc = encrypt(portal_password)

    cid = db.add_customer(
        name=name,
        contact_email=contact_email,
        contact_whatsapp=contact_whatsapp,
        portal_email=portal_email,
        portal_password_enc=password_enc,
        schedule_id=schedule_id,
        facility_id=facility_id,
        current_appointment_date=current_date,
        target_date=target_date,
        dry_run=dry_run,
    )

    print(f"\n✓ Customer added. ID: {cid}")
    print(f"  To start their agent: python run.py --start {cid}")


def cmd_list() -> None:
    import database as db
    db.init_db()

    customers = db.list_customers()
    if not customers:
        print("No customers in database.")
        return

    print(f"\n{'ID':10}  {'Name':20}  {'Status':10}  {'Current Appt':14}  {'Target':12}  {'Dry':4}")
    print("─" * 80)
    for c in customers:
        dry = "yes" if c.dry_run else "no"
        cid = c.id[:8]
        rescheduled = f" → {c.rescheduled_to}" if c.rescheduled_to else ""
        print(
            f"{cid:10}  {c.name:20}  {c.status:10}  "
            f"{c.current_appointment_date:14}  {c.target_date:12}  {dry:4}"
            f"{rescheduled}"
        )
    print()


def cmd_log(customer_id: str) -> None:
    import database as db
    db.init_db()

    events = db.get_events(customer_id, limit=30)
    if not events:
        print(f"No events found for customer {customer_id}")
        return

    print(f"\nRecent events for {customer_id[:8]}:")
    print("─" * 60)
    for e in events:
        print(f"  {e['created_at']}  [{e['event_type']:18}]  {e['message']}")
    print()


def cmd_stop(customer_id: str) -> None:
    import database as db
    from manager import AgentManager
    db.init_db()
    # Note: --stop sends a signal to a running manager process via the DB.
    # For a simple single-process setup, update status and let the manager loop pick it up.
    db.update_status(customer_id, "paused")
    print(f"Customer {customer_id[:8]} marked as paused. Agent will stop on its next cycle.")


def cmd_serve() -> None:
    """Start the Flask web server (enrollment form + admin dashboard)."""
    import database as db
    from api import app
    db.init_db()
    port  = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    log.info(f"Web UI running on http://localhost:{port}")
    log.info(f"Admin dashboard:  http://localhost:{port}/admin")
    app.run(host="0.0.0.0", port=port, debug=debug)


def cmd_all() -> None:
    """Run agents + web UI in parallel (two threads)."""
    import threading
    import database as db
    db.init_db()

    web_thread = threading.Thread(target=cmd_serve, daemon=True, name="web")
    web_thread.start()
    cmd_start_all()  # blocks until shutdown


def cmd_keygen() -> None:
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    print(f"\nAdd this to your .env file:\n\n  ENCRYPTION_KEY={key}\n")
    print("Keep this key secret and never commit it to source control.")


# ── Dispatch ──────────────────────────────────────────────────────────────────

def main() -> None:
    args = sys.argv[1:]

    if not args:
        cmd_start_all()
    elif "--single" in args:
        cmd_single()
    elif "--discover" in args:
        cmd_discover()
    elif "--add" in args:
        cmd_add()
    elif "--list" in args:
        cmd_list()
    elif "--log" in args:
        idx = args.index("--log")
        if idx + 1 >= len(args):
            print("Usage: python run.py --log <customer_id>")
            sys.exit(1)
        cmd_log(args[idx + 1])
    elif "--stop" in args:
        idx = args.index("--stop")
        if idx + 1 >= len(args):
            print("Usage: python run.py --stop <customer_id>")
            sys.exit(1)
        cmd_stop(args[idx + 1])
    elif "--serve" in args:
        cmd_serve()
    elif "--all" in args:
        cmd_all()
    elif "--keygen" in args:
        cmd_keygen()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
