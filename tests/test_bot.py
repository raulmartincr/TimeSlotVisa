"""
Unit tests for bot.py

The portal is fully mocked — no real credentials needed.
Run with:  python -m pytest tests/ -v
       or: python -m unittest discover tests/
"""

import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch, PropertyMock
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from models import CustomerConfig, Customer, EventType


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_cfg(**overrides) -> CustomerConfig:
    defaults = dict(
        customer_id              = "test-uuid-1234",
        portal_email             = "test@example.com",
        portal_password          = "secret",
        schedule_id              = "99999999",
        facility_id              = "123",
        current_appointment_date = date(2027, 6, 1),
        target_date              = date(2026, 9, 1),
        dry_run                  = True,
        poll_min                 = 1,
        poll_max                 = 1,
    )
    defaults.update(overrides)
    return CustomerConfig(**defaults)


def _make_db_customer(status=Customer.STATUS_ACTIVE, **overrides) -> Customer:
    defaults = dict(
        id="test-uuid-1234",
        name="Test User",
        contact_email="test@example.com",
        contact_whatsapp="",
        portal_email="test@example.com",
        portal_password_enc="encrypted",
        schedule_id="99999999",
        facility_id="123",
        current_appointment_date="2027-06-01",
        target_date="2026-09-01",
        status=status,
        dry_run=1,
        reschedule_count=0,
        max_reschedules=2,
        found_date=None,
        found_time=None,
        found_at=None,
        payment_deadline=None,
        booking_confirmed=0,
        rescheduled_to=None,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    defaults.update(overrides)
    return Customer(**defaults)


# ── Test: Agent initialisation ────────────────────────────────────────────────

class TestAgentInit(unittest.TestCase):

    def test_label(self):
        cfg = _make_cfg()
        self.assertIn("test-uui", cfg.label())
        self.assertIn("test@example.com", cfg.label())

    def test_backoff_no_errors(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg())
            agent._consecutive_errors = 0
            delay = agent._backoff_delay()
            self.assertEqual(delay, 1)  # poll_min == poll_max == 1

    def test_backoff_grows_with_errors(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg())
            delays = []
            for n in range(1, 6):
                agent._consecutive_errors = n
                delays.append(agent._backoff_delay())
            # Each delay should be >= the previous
            for i in range(1, len(delays)):
                self.assertGreaterEqual(delays[i], delays[i - 1])

    def test_backoff_capped(self):
        from bot import VisaAgent, _MAX_BACKOFF_SECONDS
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg(poll_max=90))
            agent._consecutive_errors = 100
            self.assertLessEqual(agent._backoff_delay(), _MAX_BACKOFF_SECONDS)


# ── Test: Available dates parsing ─────────────────────────────────────────────

class TestAvailableDates(unittest.TestCase):

    def _agent_with_mock_session(self, json_response, status_code=200):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg())

        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.json.return_value = json_response
        mock_resp.raise_for_status = MagicMock()
        agent.session = MagicMock()
        agent.session.get.return_value = mock_resp
        return agent

    def test_parses_business_days(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = self._agent_with_mock_session([
                {"date": "2026-03-10", "business_day": True},
                {"date": "2026-03-11", "business_day": True},
                {"date": "2026-03-12", "business_day": False},  # excluded
            ])
            result = agent.available_dates()
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], date(2026, 3, 10))

    def test_returns_sorted(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = self._agent_with_mock_session([
                {"date": "2026-05-01", "business_day": True},
                {"date": "2026-03-01", "business_day": True},
                {"date": "2026-04-01", "business_day": True},
            ])
            result = agent.available_dates()
        self.assertEqual(result, sorted(result))

    def test_session_expired_returns_none(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = self._agent_with_mock_session([], status_code=302)
            result = agent.available_dates()
        self.assertIsNone(result)

    def test_empty_portal_returns_empty_list(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = self._agent_with_mock_session([])
            result = agent.available_dates()
        self.assertEqual(result, [])


# ── Test: Candidate filtering ─────────────────────────────────────────────────

class TestCandidateFiltering(unittest.TestCase):

    def _candidates(self, available, current, target):
        return [
            d for d in available
            if d < current and d <= target
        ]

    def test_filters_earlier_within_target(self):
        current = date(2027, 6, 1)
        target  = date(2026, 9, 1)
        available = [
            date(2026, 3, 1),   # ✓ before current AND before target
            date(2026, 9, 1),   # ✓ exactly on target
            date(2026, 10, 1),  # ✗ after target
            date(2027, 7, 1),   # ✗ after current
        ]
        result = self._candidates(available, current, target)
        self.assertEqual(len(result), 2)
        self.assertIn(date(2026, 3, 1), result)
        self.assertIn(date(2026, 9, 1), result)

    def test_no_candidates_when_all_later(self):
        current   = date(2026, 3, 1)
        target    = date(2026, 6, 1)
        available = [date(2026, 8, 1), date(2027, 1, 1)]
        result = self._candidates(available, current, target)
        self.assertEqual(result, [])

    def test_returns_earliest_first(self):
        current   = date(2027, 1, 1)
        target    = date(2026, 12, 1)
        available = sorted([
            date(2026, 6, 1),
            date(2026, 4, 1),
            date(2026, 8, 1),
        ])
        result = self._candidates(available, current, target)
        self.assertEqual(result[0], date(2026, 4, 1))


# ── Test: Reschedule (dry run) ────────────────────────────────────────────────

class TestReschedule(unittest.TestCase):

    def test_dry_run_returns_true_without_posting(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg(dry_run=True))
            agent.session = MagicMock()
            result = agent.reschedule(date(2026, 3, 15), "08:00")
        self.assertTrue(result)
        agent.session.post.assert_not_called()

    def test_live_reschedule_posts_correct_fields(self):
        from bot import VisaAgent
        with patch("bot.db"):
            agent = VisaAgent(_make_cfg(dry_run=False))

        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get_resp.text = '<meta name="csrf-token" content="tok123"/>'
        mock_get_resp.raise_for_status = MagicMock()

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200

        agent.session = MagicMock()
        agent.session.get.return_value  = mock_get_resp
        agent.session.post.return_value = mock_post_resp

        result = agent.reschedule(date(2026, 3, 15), "09:30")

        self.assertTrue(result)
        call_data = agent.session.post.call_args[1]["data"]
        self.assertEqual(call_data["appointments[facility_date]"], "2026-03-15")
        self.assertEqual(call_data["appointments[facility_time]"], "09:30")
        self.assertEqual(call_data["authenticity_token"], "tok123")


# ── Test: Deadline helpers ────────────────────────────────────────────────────

class TestDeadlineHelpers(unittest.TestCase):

    def _agent(self):
        from bot import VisaAgent
        with patch("bot.db"):
            return VisaAgent(_make_cfg())

    def test_past_deadline_is_passed(self):
        agent    = self._agent()
        past     = (datetime.utcnow() - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(agent._deadline_passed(past))

    def test_future_deadline_is_not_passed(self):
        agent  = self._agent()
        future = (datetime.utcnow() + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertFalse(agent._deadline_passed(future))

    def test_malformed_deadline_treated_as_passed(self):
        agent = self._agent()
        self.assertTrue(agent._deadline_passed("not-a-date"))
        self.assertTrue(agent._deadline_passed(None))

    def test_seconds_to_deadline_positive_for_future(self):
        agent  = self._agent()
        future = (datetime.utcnow() + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        secs   = agent._seconds_to_deadline(future)
        self.assertGreater(secs, 0)
        self.assertLessEqual(secs, 120)


# ── Test: Reschedule limit ────────────────────────────────────────────────────

class TestRescheduleLimit(unittest.TestCase):

    def test_agent_stops_at_limit(self):
        """Agent should stop and mark customer failed when limit is reached."""
        from bot import VisaAgent

        cfg = _make_cfg(dry_run=True)
        stopped_statuses = []

        with patch("bot.db") as mock_db:
            mock_db.get_customer.return_value = _make_db_customer(
                reschedule_count=2,
                max_reschedules=2,
            )
            mock_db.update_status.side_effect = lambda cid, status, **kw: stopped_statuses.append(status)
            mock_db.log_event = MagicMock()

            agent = VisaAgent(cfg)
            agent.login = MagicMock()   # skip real HTTP login
            agent.run()

        self.assertIn(Customer.STATUS_FAILED, stopped_statuses)


# ── Test: Immediate reschedule on slot found ──────────────────────────────────

class TestImmediateReschedule(unittest.TestCase):

    def _agent_with_slot(self, dry_run=True, **customer_overrides):
        """Helper: active customer, one candidate slot available."""
        from bot import VisaAgent
        cfg = _make_cfg(dry_run=dry_run)
        with patch("bot.db") as mock_db:
            mock_db.get_customer.return_value = _make_db_customer(
                status=Customer.STATUS_ACTIVE,
                reschedule_count=0,
                max_reschedules=2,
                **customer_overrides,
            )
            mock_db.increment_reschedule_count = MagicMock()
            mock_db.set_awaiting_payment       = MagicMock()
            mock_db.update_appointment_date    = MagicMock()
            mock_db.log_event                  = MagicMock()
            yield cfg, mock_db

    def test_found_slot_triggers_immediate_reschedule(self):
        """When a candidate is found, reschedule() is called right away."""
        from bot import VisaAgent
        rescheduled = []

        cfg = _make_cfg(dry_run=True)
        with patch("bot.db") as mock_db:
            mock_db.get_customer.return_value = _make_db_customer(
                status=Customer.STATUS_ACTIVE,
                reschedule_count=0,
                max_reschedules=2,
            )
            mock_db.increment_reschedule_count = MagicMock()
            mock_db.set_awaiting_payment       = MagicMock()
            mock_db.update_appointment_date    = MagicMock()
            mock_db.log_event                  = MagicMock()

            agent = VisaAgent(cfg, on_rescheduled=lambda c, d, t: rescheduled.append((d, t)))
            agent.login           = MagicMock()
            agent.available_dates = MagicMock(return_value=[date(2026, 4, 15)])
            agent.available_times = MagicMock(return_value=["08:00"])
            agent.run()

        self.assertEqual(len(rescheduled), 1)
        self.assertEqual(rescheduled[0], (date(2026, 4, 15), "08:00"))

    def test_status_set_to_awaiting_payment_after_reschedule(self):
        """After a successful reschedule, set_awaiting_payment is called."""
        from bot import VisaAgent
        awaiting_calls = []

        cfg = _make_cfg(dry_run=True)
        with patch("bot.db") as mock_db:
            mock_db.get_customer.return_value = _make_db_customer(
                status=Customer.STATUS_ACTIVE,
                reschedule_count=0,
                max_reschedules=2,
            )
            mock_db.increment_reschedule_count = MagicMock()
            mock_db.set_awaiting_payment = MagicMock(
                side_effect=lambda cid, d: awaiting_calls.append(d)
            )
            mock_db.update_appointment_date = MagicMock()
            mock_db.log_event               = MagicMock()

            agent = VisaAgent(cfg)
            agent.login           = MagicMock()
            agent.available_dates = MagicMock(return_value=[date(2026, 4, 15)])
            agent.available_times = MagicMock(return_value=["08:00"])
            agent.run()

        self.assertEqual(len(awaiting_calls), 1)
        self.assertEqual(awaiting_calls[0], "2026-04-15")

    def test_no_candidates_does_not_reschedule(self):
        """When all available dates are later than current, nothing is rescheduled."""
        from bot import VisaAgent

        cfg = _make_cfg(dry_run=True)
        with patch("bot.db") as mock_db, patch("bot.time") as mock_time:
            mock_time.sleep = MagicMock()
            mock_db.get_customer.side_effect = [
                _make_db_customer(status=Customer.STATUS_ACTIVE,
                                  reschedule_count=0, max_reschedules=2),
                _make_db_customer(status=Customer.STATUS_PAUSED),  # exits on 2nd check
            ]
            mock_db.log_event            = MagicMock()
            mock_db.set_awaiting_payment = MagicMock()

            agent = VisaAgent(cfg)
            agent.login           = MagicMock()
            # All dates are AFTER current_appointment_date (2027-06-01)
            agent.available_dates = MagicMock(return_value=[date(2027, 8, 1)])
            agent.available_times = MagicMock(return_value=["08:00"])
            agent.run()

        mock_db.set_awaiting_payment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
