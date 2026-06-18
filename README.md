# TimeSlotVisa

Automated US visa appointment rescheduling agent for ais.usvisa-info.com (Costa Rica).

## What it does

Monitors the US visa appointment portal for earlier available dates and automatically reschedules when a better slot is found. Supports multiple customers simultaneously with a multi-tenant architecture.

## Features

- **Multi-tenant** — one agent thread per customer, all managed by a central `AgentManager`
- **Coordinated polling** — round-robin scheduling to minimize detection risk
- **Rambo mode** — aggressive polling during the known slot-release window (1:56–2:10 PM CST)
- **Reschedule safety** — stops before hitting the portal's 3-move hard limit
- **Encrypted credentials** — customer portal passwords stored with Fernet (AES-128-CBC)
- **WhatsApp notifications** — via Twilio (customer + admin alerts)
- **Web UI** — enrollment form + admin dashboard (Flask)
- **WhatsApp onboarding bot** — conversational enrollment flow
- **Docker ready** — `docker-compose up` for production deployment

## Quick start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Copy and fill in environment variables
cp .env.example .env
# Generate an encryption key:
python run.py --keygen

# 3. Test with a single account
python run.py --single

# 4. Multi-tenant mode
python run.py --add          # enroll a customer
python run.py                # start all agents

# 5. Web UI + agents together
python run.py --all
```

## CLI commands

| Command | Description |
|---------|-------------|
| `python run.py` | Start all active customer agents |
| `python run.py --single` | Run one account from .env (testing) |
| `python run.py --discover` | Find SCHEDULE_ID / FACILITY_ID |
| `python run.py --add` | Enroll a new customer interactively |
| `python run.py --list` | Show all customers and status |
| `python run.py --log <id>` | Recent events for a customer |
| `python run.py --stop <id>` | Pause a running agent |
| `python run.py --serve` | Start web UI only |
| `python run.py --all` | Web UI + agents together |
| `python run.py --keygen` | Generate ENCRYPTION_KEY |

## Deployment

```bash
docker-compose up -d
docker-compose logs -f worker
```

## Architecture

```
run.py          → CLI entry point
manager.py      → AgentManager (thread lifecycle, reconciliation loop)
bot.py          → VisaAgent (login, poll, reschedule) + PollingCoordinator
database.py     → SQLite persistence (customers, events, whatsapp sessions)
api.py          → Flask web UI + admin + webhooks
notifier.py     → WhatsApp (Twilio) + email + console notifications
whatsapp_bot.py → Conversational onboarding state machine
crypto.py       → Fernet encryption for passwords at rest
config.py       → Single-account config from .env (testing mode)
models.py       → CustomerConfig, Customer, EventType dataclasses
```

## License

Private — all rights reserved.
