"""
Visa appointment agent for ais.usvisa-info.com (Costa Rica).

New in this version:
  - Hold-to-book: slot is found and stored; actual reschedule waits for payment
    confirmation (booking_confirmed flag in DB).
  - Reschedule counter: stops before hitting the portal's 3-move hard limit.
  - Exponential backoff: consecutive errors back off progressively (cap 10 min).
"""

import time
import random
import logging
import threading
from datetime import datetime, date, timezone, timedelta
from typing import Optional, Callable

import requests
from bs4 import BeautifulSoup

import database as db
from models import Customer, CustomerConfig, EventType

BASE_URL = "https://ais.usvisa-info.com"
COUNTRY  = "en-cr"
SERVICE  = "niv"

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language":    "es-CR,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept":             "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding":    "gzip, deflate, br",
    "Sec-CH-UA":          '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-CH-UA-Mobile":   "?0",
    "Sec-CH-UA-Platform": '"Windows"',
    # Page-navigation defaults; XHR calls override these per-request
    "Sec-Fetch-Site":     "same-origin",
    "Sec-Fetch-Mode":     "navigate",
    "Sec-Fetch-Dest":     "document",
    "Sec-Fetch-User":     "?1",
}

# Exponential backoff: delay = poll_max * 2^n, capped here
_MAX_BACKOFF_SECONDS = 600   # 10 minutes

# ── Rambo mode ────────────────────────────────────────────────────────────────
# Aggressive polling during the known portal slot-release window.
# One agent rotates every ~15 s; burst fires all agents when a slot is found.
_RAMBO_TZ          = timezone(timedelta(hours=-6))  # America/Costa_Rica — UTC-6, no DST
_PRE_RAMBO_START   = (13, 51)  # 1:51 PM — session warmup begins
_RAMBO_START       = (13, 56)  # 1:56 PM — Rambo rotation begins
_RAMBO_END         = (14, 10)  # 2:10 PM — Rambo window ends
_RAMBO_NORMAL_GAP  = 15        # seconds between agents in single-agent rotation
_RAMBO_GAP_JITTER  = 1         # ± seconds added to each rotation gap
_RAMBO_BURST_WAIT  = 1         # seconds between each agent during a burst

# ── Coordinated polling ───────────────────────────────────────────────────────
_ROUND_ROBIN_GAP    = 30   # seconds between each agent's turn in normal mode
_PRE_RAMBO_GAP      = 20   # faster round-robin during session warmup
_COMPETITIVE_DUR    = 300  # 5 minutes of competitive mode after a slot is found (non-Rambo)
_COMPETITIVE_SPREAD = 10   # spread competitive burst over N seconds (anti-detection)


class PollingCoordinator:
    """
    Single background thread that drives all VisaAgent poll cycles.

    Normal mode      — one agent per _ROUND_ROBIN_GAP seconds (round-robin).
    Pre-Rambo        — faster round-robin (_PRE_RAMBO_GAP) to warm sessions.
    Rambo (1:56–2:10)— single-agent rotation every _RAMBO_NORMAL_GAP ± 1 s.
                       Minute-mark guarantee: fires one agent when the minute
                       counter changes within the window.
                       Burst: when trigger_rambo_burst() is called, signals all
                       agents one per second (randomised order); reverts after.
    Competitive      — outside Rambo, when a slot is found: spreads all agents
                       over _COMPETITIVE_SPREAD seconds, repeats every 3 s for
                       _COMPETITIVE_DUR seconds.
    """

    def __init__(self, normal_gap: int = _ROUND_ROBIN_GAP) -> None:
        self._normal_gap          = normal_gap
        self._agents: list        = []
        self._competitive_until:  float = 0.0
        self._stopped             = threading.Event()
        self._wakeup              = threading.Event()   # interrupt coordinator sleep
        self._rambo_burst_pending = False               # burst triggered in Rambo window
        self._last_rambo_minute   = -1                  # last minute a minute-mark fired
        self._thread: Optional[threading.Thread] = None

    # ── Registration ──────────────────────────────────────────────────────────

    def register(self, agent: "VisaAgent") -> None:
        self._agents.append(agent)

    def unregister(self, agent: "VisaAgent") -> None:
        self._agents = [a for a in self._agents if a is not agent]

    # ── State ─────────────────────────────────────────────────────────────────

    def is_competitive(self) -> bool:
        return time.time() < self._competitive_until

    def set_competitive(self) -> None:
        """Outside Rambo: slot found — wake all agents and enter competitive mode."""
        self._competitive_until = time.time() + _COMPETITIVE_DUR
        for agent in self._agents:
            agent._go_event.set()
        self._wakeup.set()

    def trigger_rambo_burst(self) -> None:
        """In Rambo window: slot found — schedule a burst of all agents."""
        self._rambo_burst_pending = True
        self._wakeup.set()

    # ── Coordinator loop ──────────────────────────────────────────────────────

    def _run(self) -> None:
        idx               = 0
        rambo_last_signal = 0.0

        while not self._stopped.is_set():
            agents = list(self._agents)
            if not agents:
                self._stopped.wait(timeout=5)
                continue

            now_cr       = datetime.now(_RAMBO_TZ)
            t            = (now_cr.hour, now_cr.minute)
            weekday      = now_cr.weekday()
            in_pre_rambo = _PRE_RAMBO_START <= t < _RAMBO_START and weekday < 5
            in_rambo     = _RAMBO_START     <= t <= _RAMBO_END  and weekday < 5

            if in_rambo:
                # ── Burst mode ────────────────────────────────────────────────
                if self._rambo_burst_pending:
                    self._rambo_burst_pending = False
                    burst_order = list(agents)
                    random.shuffle(burst_order)
                    for agent in burst_order:
                        if self._stopped.is_set():
                            break
                        agent._go_event.set()
                        self._stopped.wait(timeout=_RAMBO_BURST_WAIT)
                    rambo_last_signal = time.time()
                    self._wakeup.clear()
                    continue

                # ── Minute-mark guarantee ─────────────────────────────────────
                # Fires one agent each time the minute counter changes — ensures
                # a check happens within 1 s of each :00 boundary.
                if now_cr.minute != self._last_rambo_minute:
                    self._last_rambo_minute = now_cr.minute
                    agents[idx % len(agents)]._go_event.set()
                    idx += 1
                    rambo_last_signal = time.time()

                # ── 15 ± 1 s single-agent rotation ───────────────────────────
                elif time.time() - rambo_last_signal >= (
                    _RAMBO_NORMAL_GAP + random.randint(-_RAMBO_GAP_JITTER, _RAMBO_GAP_JITTER)
                ):
                    agents[idx % len(agents)]._go_event.set()
                    idx += 1
                    rambo_last_signal = time.time()

                # Sleep ≤ 1 s so we catch minute boundaries within 1 second
                self._wakeup.wait(timeout=1)
                self._wakeup.clear()

            elif in_pre_rambo:
                # Faster rotation — warm up all sessions before Rambo starts
                agents[idx % len(agents)]._go_event.set()
                idx += 1
                self._wakeup.wait(timeout=_PRE_RAMBO_GAP)
                self._wakeup.clear()

            elif self.is_competitive():
                # Spread agents over _COMPETITIVE_SPREAD seconds (anti-detection)
                burst_order = list(agents)
                random.shuffle(burst_order)
                gap = _COMPETITIVE_SPREAD / max(len(burst_order), 1)
                for agent in burst_order:
                    if self._stopped.is_set():
                        break
                    agent._go_event.set()
                    self._stopped.wait(timeout=gap)
                self._wakeup.wait(timeout=3)
                self._wakeup.clear()

            else:
                # Normal round-robin
                agents[idx % len(agents)]._go_event.set()
                idx += 1
                self._wakeup.wait(timeout=self._normal_gap)
                self._wakeup.clear()

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="coordinator", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._wakeup.set()     # unblock any _wakeup.wait()
        for agent in self._agents:
            agent._go_event.set()


class VisaAgent:

    def __init__(
        self,
        cfg: CustomerConfig,
        on_rescheduled: Optional[Callable[[CustomerConfig, date, str], None]] = None,
        on_error:       Optional[Callable[[CustomerConfig, str], None]] = None,
        coordinator:    Optional["PollingCoordinator"] = None,
    ) -> None:
        """
        cfg             — per-customer runtime config
        on_rescheduled  — (cfg, new_date, new_time) fired after a successful reschedule;
                          used to send the customer a confirmation + payment request
        on_error        — (cfg, message) fired on unrecoverable errors
        coordinator     — shared PollingCoordinator from AgentManager; None = no
                          coordination (single-agent mode, tests — uses own sleep)
        """
        self.cfg  = cfg
        self.log  = logging.getLogger(f"agent.{cfg.customer_id[:8]}")
        self._on_rescheduled = on_rescheduled
        self._on_error       = on_error
        self._coordinator    = coordinator

        # Set by PollingCoordinator to signal this agent's turn (or wake it early)
        self._go_event = threading.Event()

        self.session = requests.Session()
        self.session.headers.update(_HEADERS)

        self._stop_requested    = False
        self._consecutive_errors = 0

    def stop(self) -> None:
        self._stop_requested = True

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _url(self, path: str) -> str:
        return f"{BASE_URL}/{COUNTRY}/{SERVICE}/{path}"

    def _csrf(self, url: str) -> str:
        r = self.session.get(url, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        meta = soup.find("meta", {"name": "csrf-token"})
        if meta and meta.get("content"):
            return meta["content"]
        inp = soup.find("input", {"name": "authenticity_token"})
        if inp and inp.get("value"):
            return inp["value"]
        raise RuntimeError(f"CSRF token not found on {url}")

    def _session_valid(self) -> bool:
        url = self._url(f"schedule/{self.cfg.schedule_id}/continue_actions")
        try:
            r = self.session.get(url, allow_redirects=False, timeout=10)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def _backoff_delay(self) -> int:
        """Return the current back-off delay in seconds."""
        if self._consecutive_errors == 0:
            return random.randint(self.cfg.poll_min, self.cfg.poll_max)
        delay = min(
            self.cfg.poll_max * (2 ** self._consecutive_errors),
            _MAX_BACKOFF_SECONDS,
        )
        return int(delay)

    def _is_rambo_window(self) -> bool:
        """True during the known portal slot-release window (weekdays 1:59–2:06 PM CR).
        In Rambo mode all jitter/masking is disabled and polling runs at _RAMBO_DELAY.
        Update _RAMBO_START / _RAMBO_END in the module constants to change the window.
        """
        now = datetime.now(_RAMBO_TZ)
        if now.weekday() >= 5:          # Saturday=5, Sunday=6
            return False
        t = (now.hour, now.minute)
        return _RAMBO_START <= t <= _RAMBO_END

    def _is_pre_rambo_window(self) -> bool:
        """True during the session-warmup window before Rambo (weekdays 1:51–1:56 PM CR)."""
        now = datetime.now(_RAMBO_TZ)
        if now.weekday() >= 5:
            return False
        t = (now.hour, now.minute)
        return _PRE_RAMBO_START <= t < _RAMBO_START

    def _is_blocked_date(self, d: date) -> bool:
        """True if this date is excluded by the customer's availability preferences."""
        if d.weekday() in self.cfg.blocked_weekdays:
            return True
        for start_str, end_str in self.cfg.blocked_date_ranges:
            try:
                if date.fromisoformat(start_str) <= d <= date.fromisoformat(end_str):
                    return True
            except ValueError:
                pass
        return False

    def _filter_times(self, times: list[str], d: date) -> list[str]:
        """Remove times outside the customer's availability window for the given date."""
        result = times
        if self.cfg.blocked_before_time:
            result = [t for t in result if t >= self.cfg.blocked_before_time]
        if self.cfg.blocked_after_time:
            result = [t for t in result if t <= self.cfg.blocked_after_time]
        date_str = d.isoformat()
        for window in self.cfg.blocked_datetime_windows:
            if window.get("date") == date_str:
                from_t = window.get("from", "00:00")
                to_t   = window.get("to",   "23:59")
                result = [t for t in result if not (from_t <= t <= to_t)]
        return result

    # ── Authentication ────────────────────────────────────────────────────────

    def login(self) -> None:
        self.log.info(f"{self.cfg.label()} Authenticating...")
        login_url = self._url("users/sign_in")
        csrf = self._csrf(login_url)

        r = self.session.post(
            login_url,
            data={
                "user[email]":        self.cfg.portal_email,
                "user[password]":     self.cfg.portal_password,
                "authenticity_token": csrf,
                "policy_confirmed":   "1",
            },
            headers={"Referer": login_url},
            allow_redirects=True,
            timeout=20,
        )

        if "sign_in" in r.url or r.status_code == 401:
            raise RuntimeError(
                f"{self.cfg.label()} Login failed — verify portal credentials"
            )

        self.log.info(f"{self.cfg.label()} Authenticated")
        db.log_event(self.cfg.customer_id, EventType.SESSION_REFRESH, "Login successful")

    def _ensure_session(self) -> None:
        if not self._session_valid():
            self.log.warning(f"{self.cfg.label()} Session expired, re-authenticating...")
            self.login()

    # ── Discovery ─────────────────────────────────────────────────────────────

    def discover(self) -> None:
        self.log.info("=== Discovering IDs ===")
        r = self.session.get(self._url("account"), timeout=20)
        soup = BeautifulSoup(r.text, "html.parser")

        found: set[str] = set()
        for a_tag in soup.find_all("a", href=True):
            href: str = a_tag["href"]
            if "/schedule/" in href:
                parts = href.split("/")
                try:
                    idx = parts.index("schedule")
                    sid = parts[idx + 1]
                    if sid.isdigit() and sid not in found:
                        found.add(sid)
                        self.log.info(f"  SCHEDULE_ID: {sid}")
                except (ValueError, IndexError):
                    pass

        sid = self.cfg.schedule_id or (next(iter(found)) if found else None)
        if not sid:
            self.log.warning("No schedule ID found.")
            return

        r2 = self.session.get(self._url(f"schedule/{sid}/appointment"), timeout=20)
        soup2 = BeautifulSoup(r2.text, "html.parser")
        sel = soup2.find("select", {"id": "appointments_consulate_id"})
        if sel:
            self.log.info("  Available facilities:")
            for opt in sel.find_all("option"):
                fid = opt.get("value", "").strip()
                if fid:
                    self.log.info(f"    FACILITY_ID={fid}  →  {opt.text.strip()}")
        else:
            hidden = soup2.find("input", {"name": "appointments[consulate_id]"})
            if hidden:
                self.log.info(f"  Single facility: FACILITY_ID={hidden.get('value')}")

    # ── Slot checking ─────────────────────────────────────────────────────────

    def available_dates(self) -> Optional[list[date]]:
        url = self._url(
            f"schedule/{self.cfg.schedule_id}/appointment"
            f"/days/{self.cfg.facility_id}.json"
        )
        r = self.session.get(
            url,
            params={"appointments[expedite]": "false"},
            headers={
                "Accept":           "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer":          self._url(f"schedule/{self.cfg.schedule_id}/appointment"),
                "Sec-Fetch-Site":   "same-origin",
                "Sec-Fetch-Mode":   "cors",
                "Sec-Fetch-Dest":   "empty",
                "Sec-Fetch-User":   None,   # suppress the navigate default
            },
            timeout=15,
        )
        if r.status_code in (302, 401):
            return None
        r.raise_for_status()
        return sorted(
            datetime.strptime(d["date"], "%Y-%m-%d").date()
            for d in r.json()
            if d.get("business_day")
        )

    def available_times(self, appt_date: date) -> list[str]:
        url = self._url(
            f"schedule/{self.cfg.schedule_id}/appointment"
            f"/times/{self.cfg.facility_id}.json"
        )
        r = self.session.get(
            url,
            params={
                "date":                   appt_date.isoformat(),
                "appointments[expedite]": "false",
            },
            headers={
                "Accept":           "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer":          self._url(f"schedule/{self.cfg.schedule_id}/appointment"),
                "Sec-Fetch-Site":   "same-origin",
                "Sec-Fetch-Mode":   "cors",
                "Sec-Fetch-Dest":   "empty",
                "Sec-Fetch-User":   None,   # suppress the navigate default
            },
            timeout=15,
        )
        r.raise_for_status()
        return r.json().get("available_times", [])

    # ── Rescheduling ──────────────────────────────────────────────────────────

    def reschedule(self, new_date: date, new_time: str) -> bool:
        if self.cfg.dry_run:
            self.log.info(
                f"{self.cfg.label()} [DRY RUN] Would reschedule to "
                f"{new_date} at {new_time}"
            )
            return True

        appt_url = self._url(f"schedule/{self.cfg.schedule_id}/appointment")
        csrf = self._csrf(appt_url)

        r = self.session.post(
            appt_url,
            data={
                "authenticity_token":                    csrf,
                "appointments[consulate_id]":            self.cfg.facility_id,
                "appointments[facility_date]":           new_date.isoformat(),
                "appointments[facility_time]":           new_time,
                "appointments[confirmed_limit_message]": "1",
                "appointments[visa_type_id]":            "",
            },
            headers={"Referer": appt_url},
            allow_redirects=True,
            timeout=20,
        )

        if r.status_code in (200, 302):
            self.log.info(f"{self.cfg.label()} Rescheduled to {new_date} at {new_time}")
            return True

        self.log.error(
            f"{self.cfg.label()} Reschedule failed HTTP {r.status_code}: "
            f"{r.text[:300]}"
        )
        return False

    # ── Hold-to-book helpers ──────────────────────────────────────────────────

    def _deadline_passed(self, deadline_str: str) -> bool:
        try:
            deadline = datetime.strptime(deadline_str, "%Y-%m-%dT%H:%M:%SZ")
            return datetime.utcnow() > deadline
        except (ValueError, TypeError):
            return True  # malformed deadline → treat as expired

    def _seconds_to_deadline(self, deadline_str: str) -> int:
        try:
            deadline = datetime.strptime(deadline_str, "%Y-%m-%dT%H:%M:%SZ")
            return max(0, int((deadline - datetime.utcnow()).total_seconds()))
        except (ValueError, TypeError):
            return 0

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        self.log.info(
            f"{self.cfg.label()} Starting | "
            f"current={self.cfg.current_appointment_date} | "
            f"target≤{self.cfg.target_date} | "
            f"dry_run={self.cfg.dry_run}"
        )

        # Startup jitter: spread agents across the first poll window so they don't
        # all hit the portal simultaneously when the manager starts them in bulk.
        # Skipped during Rambo mode — we want all agents firing immediately.
        if self.cfg.poll_max > 1 and not self._is_rambo_window():
            jitter = random.randint(0, self.cfg.poll_max)
            self.log.info(f"{self.cfg.label()} Startup jitter: {jitter}s")
            time.sleep(jitter)

        self.login()

        while not self._stop_requested:
            try:
                # Re-read every iteration — picks up admin pauses and status changes
                customer = db.get_customer(self.cfg.customer_id)

                if not customer:
                    self.log.error(f"{self.cfg.label()} Customer not found in DB, stopping.")
                    return

                # Only active customers are monitored
                if customer.status != Customer.STATUS_ACTIVE:
                    self.log.info(
                        f"{self.cfg.label()} Status is '{customer.status}', stopping agent."
                    )
                    return

                # ── Reschedule limit check ─────────────────────────────────────
                if customer.reschedule_count >= customer.max_reschedules:
                    self.log.warning(
                        f"{self.cfg.label()} Reschedule limit reached "
                        f"({customer.reschedule_count}/{customer.max_reschedules}). Stopping."
                    )
                    db.update_status(customer.id, Customer.STATUS_FAILED)
                    db.log_event(
                        customer.id, EventType.RESCHEDULE_LIMIT,
                        f"Stopped: used {customer.reschedule_count} of "
                        f"{customer.max_reschedules} allowed reschedules"
                    )
                    if self._on_error:
                        self._on_error(
                            self.cfg,
                            f"Reschedule limit reached ({customer.reschedule_count}/"
                            f"{customer.max_reschedules}). Contact customer."
                        )
                    return

                # ── Monitor and reschedule immediately on find ─────────────────
                self._ensure_session()
                dates = self.available_dates()

                if dates is None:
                    self.log.warning(f"{self.cfg.label()} Session issue, retrying...")
                    time.sleep(15)
                    continue

                candidates = [
                    d for d in dates
                    if d < self.cfg.current_appointment_date
                    and d <= self.cfg.target_date
                    and not self._is_blocked_date(d)
                ]

                db.log_event(
                    self.cfg.customer_id, EventType.CHECKED,
                    f"Checked {len(dates)} dates — "
                    f"{'found ' + str(len(candidates)) + ' candidates' if candidates else 'no earlier slots'}"
                )

                if not candidates:
                    earliest = dates[0].isoformat() if dates else "none"
                    self.log.info(
                        f"{self.cfg.label()} No earlier slots. Portal earliest: {earliest}"
                    )
                else:
                    # Alert coordinator: candidates found
                    if self._coordinator:
                        if self._is_rambo_window():
                            self._coordinator.trigger_rambo_burst()
                        else:
                            self._coordinator.set_competitive()

                    # Try candidates in order (earliest first) until one has valid times
                    booked = False
                    for best_date in candidates:
                        days_saved = (self.cfg.current_appointment_date - best_date).days
                        self.log.info(
                            f"{self.cfg.label()} Trying candidate: {best_date} "
                            f"(saves {days_saved} days)"
                        )

                        # Intra-poll jitter — skipped during Rambo / competitive
                        if not self._is_rambo_window() and not (
                            self._coordinator and self._coordinator.is_competitive()
                        ):
                            time.sleep(random.uniform(1.0, 4.0))

                        times = self._filter_times(self.available_times(best_date), best_date)
                        if not times:
                            self.log.info(
                                f"{self.cfg.label()} {best_date}: no times pass "
                                f"availability constraints — trying next candidate"
                            )
                            continue

                        best_time = times[0]
                        db.log_event(
                            self.cfg.customer_id, EventType.SLOT_FOUND,
                            f"Found {best_date} at {best_time} — rescheduling immediately"
                        )

                        success = self.reschedule(best_date, best_time)

                        if success:
                            db.increment_reschedule_count(customer.id)
                            db.set_awaiting_payment(customer.id, best_date.isoformat())
                            db.update_appointment_date(customer.id, best_date.isoformat())
                            db.log_event(
                                customer.id, EventType.RESCHEDULED,
                                f"Rescheduled to {best_date} at {best_time}"
                            )
                            if self._on_rescheduled:
                                self._on_rescheduled(self.cfg, best_date, best_time)
                            booked = True
                            break  # Job done — admin collects payment separately
                        else:
                            self.log.error(
                                f"{self.cfg.label()} Reschedule to {best_date} failed "
                                f"— slot may have been taken; trying next candidate"
                            )
                            db.log_event(
                                customer.id, EventType.ERROR,
                                f"Reschedule to {best_date} failed — slot unavailable or HTTP error"
                            )

                    if booked:
                        return

                self._consecutive_errors = 0

            except requests.HTTPError as e:
                self._consecutive_errors += 1
                self.log.error(f"{self.cfg.label()} HTTP error: {e}")
                db.log_event(self.cfg.customer_id, EventType.ERROR, str(e))
                if self._on_error:
                    self._on_error(self.cfg, str(e))

            except requests.RequestException as e:
                self._consecutive_errors += 1
                self.log.error(f"{self.cfg.label()} Network error: {e}")
                db.log_event(self.cfg.customer_id, EventType.ERROR, str(e))

            except Exception as e:
                self._consecutive_errors += 1
                self.log.error(f"{self.cfg.label()} Unexpected: {e}", exc_info=True)
                db.log_event(self.cfg.customer_id, EventType.ERROR, str(e))
                if self._on_error:
                    self._on_error(self.cfg, str(e))

            if self._coordinator and self._consecutive_errors == 0:
                # Coordinator owns all timing (normal, pre-Rambo, Rambo, competitive)
                if self._is_rambo_window():
                    mode = "RAMBO"
                elif self._coordinator.is_competitive():
                    mode = "COMPETITIVE"
                elif self._is_pre_rambo_window():
                    mode = "PRE-RAMBO"
                else:
                    mode = "round-robin"
                self.log.info(f"{self.cfg.label()} [{mode}] waiting for coordinator...")
                self._go_event.clear()
                self._go_event.wait()

            else:
                # Single-agent mode (tests / --single) OR error recovery
                delay = self._backoff_delay()
                if self._consecutive_errors > 0:
                    self.log.info(
                        f"{self.cfg.label()} Backing off {delay}s "
                        f"(error #{self._consecutive_errors})..."
                    )
                else:
                    self.log.info(f"{self.cfg.label()} Next check in {delay}s...")
                time.sleep(delay)
