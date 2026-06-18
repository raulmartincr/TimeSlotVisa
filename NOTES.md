# Visa Bot — Project Notes

## Post-launch items to revisit

### Scout/Reschedule agent split

**Current approach:** One `VisaAgent` per customer. Each agent uses the customer's own portal credentials to both monitor available dates and reschedule. All agents run 24/7.

**Architecture to consider after going live:** Split into two agent types, similar to visagente.com's Agente V / Agente R model:

- **Scout agent** — a single agent running on an operator-owned dummy portal account. Monitors available dates for the target facility 24/7. Since available dates are facility-wide (not account-specific), one scout can serve all customers simultaneously. If the scout gets blocked or flagged, no customer accounts are affected.
- **Reschedule agent** — one per customer, dormant until the scout signals a candidate. Wakes up, logs in with the customer's real credentials, and books the slot.

**Why it's worth revisiting once live:**
- At scale (many customers), the current model generates N simultaneous sessions from the same IP, one per customer — a detectable pattern.
- If the portal flags or bans an account, it's currently a customer's real appointment account that gets hit.
- The scout model isolates risk: the dummy account absorbs the detection exposure.

**Key assumption to validate before building:**
The dates API (`/schedule/{schedule_id}/appointment/days/{facility_id}.json`) must return the same available dates regardless of which authenticated account queries it. This is very likely true (dates are facility-level, not account-level), but needs to be confirmed by comparing results from two different accounts against the same facility.

**Main tradeoff:** The scout architecture adds a 2–5 second login delay between detection and rescheduling (the customer session is cold when the scout signals). This makes the race condition for hot slots slightly worse unless customer sessions are kept warm in the background — which adds complexity.

**Decision:** Keep single-agent model for launch. Revisit once live customer volume makes the shared-IP exposure a real concern.

**Additional efficiency note:** The scout model also reduces portal traffic by N×. With 10 customers under the current model, 10 GET requests hit the same endpoint every 30–90s. A single scout would make 1 request at the same frequency — same detection speed, 10× lower volume. This is a compounding reason to adopt the scout architecture at scale.

---

### Targeted cross-customer slot signaling

**Current approach:** When any agent finds candidate dates, it broadcasts a wake-up signal to ALL active agents (competitive mode). They are spread over 10 seconds to avoid detection. At low customer counts this is fine.

**Consideration at 50+ concurrent clients:** Replace the broadcast with targeted signaling. When Agent A finds available dates, a background thread checks every other agent's criteria (`current_appointment_date`, `target_date`, availability constraints) and wakes only those whose customer could actually use one of the found dates. Agents with no matching dates stay asleep.

**Why it matters at scale:** With 50 customers, a broadcast generates up to 50 portal requests every time any agent finds a slot. Targeted signaling reduces that to only the agents with a genuine match — potentially 5–10 instead of 50. Lower portal traffic, lower detection risk.

**Zero-delay guarantee:** The targeted check runs on a daemon thread. The finder agent proceeds to book its own slot immediately — no waiting for the cross-customer check to complete.

**Implementation note:** All data needed for the check (each agent's date range and constraints) is already in memory on the `VisaAgent.cfg` objects held by the `PollingCoordinator`. No extra DB queries required. Add `signal_matching_agents(found_dates, exclude_id)` to `PollingCoordinator` and call it from `VisaAgent.run()` via `threading.Thread(daemon=True)` just before the booking step.

**Decision:** Skip for launch. Revisit alongside the scout/reschedule split when concurrent client count approaches 50.

---

## Pre-launch checklist

### Environment variables needed

| Variable | How to get it |
|---|---|
| `ENCRYPTION_KEY` | `python run.py --keygen` |
| `FLASK_SECRET_KEY` | any long random string |
| `ADMIN_PASSWORD` | choose one |
| `SINPE_NUMBER` | operator's phone number |
| `SERVICE_FEE_CRC` | agreed fee, e.g. `21000` |
| `DEFAULT_FACILITY_ID` | `python run.py --discover` (needs a test portal account) |
| `SCHEDULE_ID` | from the portal URL for the test account's appointment |
| Portal test account email + password | for `--discover` and smoke-testing |
| `TWILIO_ACCOUNT_SID` | Twilio console |
| `TWILIO_AUTH_TOKEN` | Twilio console |
| `TWILIO_FROM` | WhatsApp-enabled Twilio number |
| `TWILIO_WEBHOOK_SECRET` | set in Twilio console, copy here |
| `ADMIN_NOTIFY_WHATSAPP` | your own WhatsApp number in E.164 (e.g. `+50688887777`) |
| `ADMIN_NOTIFY_EMAIL` | your own email address for admin alerts |

### Unfinished integrations

- **WhatsApp onboarding bot** — code is built; needs Twilio credentials wired up and the webhook URL registered in the Twilio console.
- **Payment webhook** (`POST /api/webhook/payment`) — stub only. Needs a real payment provider (e.g. PayPhone) integration to flip customer status from `pending_payment` → `active`.

### Deployment (once credentials are ready)

```bash
# On the VPS
docker-compose up -d
docker-compose logs -f worker   # watch agent startup
```

All services (Flask web + AgentManager worker) share a single SQLite volume defined in `docker-compose.yml`.
