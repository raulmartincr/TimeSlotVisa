"""
Multi-tenant agent manager.

Loads all active customers from the database, decrypts their credentials,
and runs one VisaAgent thread per customer. Handles:
  - Thread lifecycle (start, monitor, restart on crash)
  - Post-reschedule DB updates and notifications
  - Graceful shutdown on SIGINT / SIGTERM
"""

import signal
import logging
import threading
from datetime import date
from typing import Dict

import database as db
import notifier
from bot import VisaAgent, PollingCoordinator
from models import CustomerConfig, Customer, EventType
from crypto import decrypt

log = logging.getLogger("manager")


def _build_config(c: Customer) -> CustomerConfig:
    """Decrypt credentials and build a runtime CustomerConfig from a DB row."""
    import json as _json
    avail = _json.loads(c.availability_json or "{}")
    return CustomerConfig(
        customer_id=              c.id,
        portal_email=             c.portal_email,
        portal_password=          decrypt(c.portal_password_enc),
        schedule_id=              c.schedule_id,
        facility_id=              c.facility_id,
        current_appointment_date= date.fromisoformat(c.current_appointment_date),
        target_date=              date.fromisoformat(c.target_date),
        dry_run=                  bool(c.dry_run),
        notify_whatsapp=          c.contact_whatsapp,
        notify_email=             c.contact_email,
        blocked_weekdays=          avail.get("blocked_weekdays", []),
        blocked_before_time=       avail.get("blocked_before_time", ""),
        blocked_after_time=        avail.get("blocked_after_time", ""),
        blocked_date_ranges=       avail.get("blocked_date_ranges", []),
        blocked_datetime_windows=  avail.get("blocked_datetime_windows", []),
    )


# ── Callbacks ─────────────────────────────────────────────────────────────────

def _on_rescheduled(cfg: CustomerConfig, new_date: date, new_time: str) -> None:
    """
    Fired after a successful reschedule.
    Single notification: confirms the change happened and requests service payment.
    """
    import os
    days_saved    = (cfg.current_appointment_date - new_date).days
    service_fee   = os.getenv("SERVICE_FEE_CRC", "21000")
    sinpe_number  = os.getenv("SINPE_NUMBER", "[número SINPE]")
    sinpe_concept = cfg.customer_id[:6].upper()

    message = (
        f"¡Buenas noticias! Adelantamos tu cita al "
        f"{new_date.strftime('%d de %B de %Y')} a las {new_time} "
        f"({days_saved} días antes). "
        f"En unos minutos vas a recibir el correo de confirmación del portal.\n\n"
        f"Para completar el servicio, realizá un SINPE Móvil:\n"
        f"  Número: {sinpe_number}\n"
        f"  Monto:  ₡{service_fee}\n"
        f"  Concepto: {sinpe_concept}\n\n"
        f"¿Consultas? Respondé este mensaje."
    )
    notifier.notify(message, phone=cfg.notify_whatsapp, email=cfg.notify_email)

    # Admin notification — set ADMIN_NOTIFY_WHATSAPP and/or ADMIN_NOTIFY_EMAIL in .env
    admin_phone = os.getenv("ADMIN_NOTIFY_WHATSAPP", "")
    admin_email = os.getenv("ADMIN_NOTIFY_EMAIL", "")
    if admin_phone or admin_email:
        admin_msg = (
            f"[VISA-BOT] Cita reagendada\n"
            f"Cliente: {cfg.customer_id[:8]} | {cfg.portal_email}\n"
            f"Nueva fecha: {new_date.strftime('%d %b %Y')} {new_time} "
            f"({days_saved} días antes)\n"
            f"Referencia cobro: {sinpe_concept} | ₡{service_fee}"
        )
        notifier.notify(admin_msg, phone=admin_phone, email=admin_email)


def _on_error(cfg: CustomerConfig, error_msg: str) -> None:
    """Called by VisaAgent on an unrecoverable error."""
    db.log_event(cfg.customer_id, EventType.ERROR, error_msg)


# ── Manager ───────────────────────────────────────────────────────────────────

class AgentManager:

    def __init__(self) -> None:
        self._threads:     Dict[str, threading.Thread] = {}
        self._agents:      Dict[str, VisaAgent]        = {}
        self._shutdown     = threading.Event()
        self._coordinator  = PollingCoordinator()   # shared across all agents

    # ── Thread management ─────────────────────────────────────────────────────

    def _start_agent(self, customer: Customer) -> None:
        """Spin up a VisaAgent for one customer in a daemon thread."""
        cfg = _build_config(customer)
        agent = VisaAgent(
            cfg,
            on_rescheduled=_on_rescheduled,
            on_error=_on_error,
            coordinator=self._coordinator,
        )
        self._coordinator.register(agent)

        t = threading.Thread(
            target=agent.run,
            name=f"agent-{customer.id[:8]}",
            daemon=True,
        )
        self._agents[customer.id]  = agent
        self._threads[customer.id] = t
        t.start()

        db.log_event(customer.id, EventType.STARTED, "Agent thread started")
        log.info(f"Started agent for {customer.name} ({customer.id[:8]})")

    def _restart_dead_threads(self) -> None:
        """Check all threads; restart any that have died unexpectedly."""
        for customer_id, thread in list(self._threads.items()):
            if not thread.is_alive():
                customer = db.get_customer(customer_id)
                if customer and customer.status == Customer.STATUS_ACTIVE:
                    log.warning(
                        f"Thread for {customer_id[:8]} died unexpectedly, restarting..."
                    )
                    db.log_event(customer_id, EventType.ERROR, "Thread died, restarting")
                    self._start_agent(customer)

    # ── Public API ────────────────────────────────────────────────────────────

    def start_all(self) -> None:
        """Load all active customers from the DB and start their agents."""
        customers = db.list_customers(status=Customer.STATUS_ACTIVE)
        if not customers:
            log.warning("No active customers found in the database.")
            return

        log.info(f"Starting agents for {len(customers)} active customer(s)...")
        for c in customers:
            self._start_agent(c)

    def start_one(self, customer_id: str) -> None:
        """Start an agent for a single customer by ID."""
        customer = db.get_customer(customer_id)
        if not customer:
            raise ValueError(f"Customer {customer_id} not found")
        if customer.status != Customer.STATUS_ACTIVE:
            raise ValueError(
                f"Customer status is '{customer.status}', expected 'active'"
            )
        self._start_agent(customer)

    def stop_one(self, customer_id: str) -> None:
        """Gracefully stop a running agent."""
        agent = self._agents.get(customer_id)
        if agent:
            agent.stop()
            db.update_status(customer_id, Customer.STATUS_PAUSED)
            db.log_event(customer_id, EventType.STOPPED, "Stopped by operator")
            log.info(f"Stop signal sent to agent {customer_id[:8]}")
        else:
            log.warning(f"No running agent found for {customer_id[:8]}")

    def _reconcile(self) -> None:
        """
        Called every 30 s in the main loop. Handles three cases:
          1. Thread died for an active customer → restart it
          2. New active customer appeared in DB (e.g. payment just confirmed) → start it
          3. Customer was paused/completed → nothing to do (thread already stopped itself)
        """
        active_customers = db.list_customers(status=Customer.STATUS_ACTIVE)
        active_ids = {c.id for c in active_customers}

        # Start agents for active customers with no running thread
        for customer in active_customers:
            thread = self._threads.get(customer.id)
            if thread is None or not thread.is_alive():
                if thread is not None:
                    log.warning(f"Thread for {customer.id[:8]} died, restarting...")
                    db.log_event(customer.id, EventType.ERROR, "Thread died, restarting")
                self._start_agent(customer)

        # Clean up thread references for customers no longer active
        for cid in list(self._threads.keys()):
            if cid not in active_ids:
                t = self._threads[cid]
                if not t.is_alive():
                    agent = self._agents.pop(cid, None)
                    if agent:
                        self._coordinator.unregister(agent)
                    del self._threads[cid]

    def run_forever(self) -> None:
        """
        Start all active agents and watch them until shutdown is requested.
        Also picks up newly activated customers (e.g. payment confirmed via web UI).
        Handles SIGINT (Ctrl-C) and SIGTERM gracefully.
        """
        def _handle_signal(sig, frame):
            log.info("Shutdown signal received, stopping all agents...")
            for agent in self._agents.values():
                agent.stop()
            self._coordinator.stop()
            self._shutdown.set()

        signal.signal(signal.SIGINT,  _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        self._coordinator.start()
        self.start_all()

        log.info("Manager running. Press Ctrl-C to stop.")
        while not self._shutdown.is_set():
            self._reconcile()
            self._shutdown.wait(timeout=30)

        log.info("All agents stopped. Manager exiting.")
