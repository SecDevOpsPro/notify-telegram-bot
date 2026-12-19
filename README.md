# notify-telegram-bot

A private Telegram bot for Bulgarian government service checks and daily
notifications.  Supports multiple approved users, each with their own
stored profile (national ID, driving licence, vehicle plate).

---

## Features

- **User enrollment & admin approval** — users request access; the admin
  approves/denies via inline Telegram buttons.
- **MVR obligations** — check traffic fines and document obligations via the
  Bulgarian Motor Vehicle Administration API.
- **Road e-vignette** — check e-vignette status via [bgtoll.bg](https://check.bgtoll.bg/).
- **Sofia parking sticker** — check city parking zone sticker via
  [sofiatraffic.bg](https://www.sofiatraffic.bg/en/parking).
- **Wheel-clamp check** — check whether your car is clamped in Sofia.
- **Cuban exchange rates** — informal-market rates from CambioCuba with buy/sell spread,
  trend, offer pressure, CADECA rates and a 90-day QuickChart chart; `/change detailed` adds
  crypto (public, no approval needed).
- **Daily scheduled report** — automatic morning check of obligations,
  vignette, parking sticker, and clamp status for all approved users.
- **Metrics & dashboard** — Prometheus `/metrics` endpoint covering the four golden
  signals (latency, traffic, errors, saturation), plus an opt-in Prometheus +
  Grafana stack with a provisioned dashboard. See [Observability](#observability).

---

## Commands

### Public (no approval required)

| Command | Description |
|---|---|
| `/start` | Welcome message and current access status |
| `/help` | Full command reference |
| `/request` | Send an access request to the admin |
| `/language` | Choose the bot's language (English, Български, Español) |
| `/change` | Cuban exchange rates (USD, EUR, CAD, MXN, CLA) |
| `/change detailed` | The same, plus a separate crypto section (USDT, BTC, TRX) |

### Approved users only

| Command | Description |
|---|---|
| `/enroll` | Wizard to save national ID, driving licence, and your main vehicle (plate + talon) |
| `/vehicles` | List your vehicles, choose the main one, remove one |
| `/addvehicle` | Add another vehicle (up to a maximum) |
| `/alerts` | Choose what your daily report includes, per vehicle |
| `/myinfo` | Show your saved data and vehicles |
| `/driver` | Check driving licence obligations (MVR API) |
| `/plate [PLATE]` | Check vehicle obligations (MVR API) |
| `/vignette [PLATE]` | Check road e-vignette status (bgtoll.bg) |
| `/sticker [PLATE]` | Check Sofia parking sticker (sofiatraffic.bg) |
| `/clamp [PLATE]` | Check wheel-clamp status (sofiatraffic.bg) |

`[PLATE]` is optional — if omitted, your main vehicle is used and the reply
lists your other vehicles. The daily report checks every saved vehicle, except
for the checks you switch off with `/alerts`; each message lists its hidden ones.

### Admin only

| Command | Description |
|---|---|
| `/approve <user_id>` | Approve a pending user |
| `/deny <user_id>` | Deny a pending user |
| `/pending` | List users awaiting approval |
| `/users` | List all approved users |

---

## Quick Start

### Docker Compose (recommended)

1. Copy `config.json.tpl` to `config.json` and fill in your values, **or** set
   environment variables directly.
2. Create a `data/` directory for SQLite persistence:
   ```sh
   mkdir -p data
   ```
3. Start the bot:
   ```sh
   docker compose up -d
   ```

### Local development

```sh
# Install dependencies
uv sync

# Set required environment variables
export TOKEN="your-telegram-bot-token"
export ADMIN_TELEGRAM_ID="your-telegram-user-id"
export DATABASE_PATH="./data/bot.db"
export LOG_FILE_PATH="./data/errors.log"

# Run the bot
uv run python -m notify_bot.run_bot

# Run tests
uv run pytest tests/
```

---

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `TOKEN` | ✅ | — | Telegram Bot API token (from @BotFather) |
| `ADMIN_TELEGRAM_ID` | ✅ | `0` | Your Telegram user ID (integer) |
| `DEBUG_USER_IDS` | | — | Comma-separated user IDs that get full error detail, like the admin |
| `DATABASE_PATH` | | `/app/data/bot.db` | SQLite database file path |
| `LOG_FILE_PATH` | | `/app/data/errors.log` | Error log file path |
| `DAILY_REPORT_TIME` | | `08:00` | Daily report time in `HH:MM` UTC |
| `DEFAULT_LANGUAGE` | | `en` | Language (`en`, `bg`, `es`) for users who haven't picked one with `/language` and whose Telegram app language isn't supported |
| `LOGLEVEL` | | `INFO` | Python logging level |
| `QUICKCHART_URL` | | `https://quickchart.io` | QuickChart instance that renders the `/change` chart; point at a self-hosted one if preferred |
| `METRICS_PORT` | | `8000` | Port of the Prometheus `/metrics` endpoint (`0` disables it) |
| `METRICS_ADDR` | | `0.0.0.0` | Interface the metrics endpoint binds to |

---

## Observability

The bot serves Prometheus metrics on `:8000/metrics` (`notify_bot/metrics.py`):

| Signal | Metric | Notes |
|---|---|---|
| Traffic | `notify_bot_update_duration_seconds_count{kind}` | `kind` = `/command`, `callback:<prefix>`, `message`, `other` |
| | `notify_bot_service_call_duration_seconds_count{service,operation}` | One per external API call (mvr, bgtoll, boleron, sofiatraffic, cambiocuba, quickchart) |
| Latency | `notify_bot_update_duration_seconds` | Histogram per update |
| | `notify_bot_service_call_duration_seconds` | Histogram per service call, retries included |
| Errors | `notify_bot_update_errors_total{kind,error}` | Exceptions that reached the global error handler (`kind="job"` for jobs) |
| | `…service_call_duration_seconds_count{outcome="error"}`, `notify_bot_service_errors_total{error}` | Failed service calls, by exception class |
| | `notify_bot_daily_reports_total{outcome}` | `sent` / `empty` / `failed` per user report |
| Saturation | `notify_bot_updates_in_progress` / `notify_bot_updates_max_concurrent` | In-flight updates vs PTB's limit |
| | `notify_bot_event_loop_lag_seconds` | Blocking work in the event loop |
| | `notify_bot_db_lock_wait_seconds` | Waits on the single shared SQLite connection |
| | `process_*` | CPU, RSS memory, open FDs |

Run Prometheus and Grafana next to the bot:

```sh
docker compose --profile observability up -d
```

Grafana is at <http://localhost:3000> (login `admin`/`admin`, override with
`GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`) with the **Notify Bot — Golden
Signals** dashboard as home. Prometheus is at <http://localhost:9090>. Both bind
to localhost only. Config lives in `deploy/observability/`.

---

## Architecture

```mermaid
graph TD
    TG([Telegram API])

    subgraph bot["notify_bot package"]
        RB[run_bot.py — entry point]
        DB[(SQLite via aiosqlite)]
        MX[metrics.py — Prometheus /metrics]
        LB[labels.py — translated labels for API codes, via i18n.py]

        subgraph handlers["handlers/"]
            HC[common.py — /start /help /request]
            HLA[language.py — /language, per-update language]
            HA[admin.py — /approve /deny /pending /users]
            HE[enroll.py — /enroll wizard /myinfo /unenroll]
            HV[vehicles.py — /vehicles /addvehicle]
            HL[alerts.py — /alerts]
            HO[obligations.py — /driver /plate /vignette /sticker /clamp /gtp /mtpl /fines /vehicle]
            HM[menu.py — /help menu buttons]
            HU[eur.py — /change]
        end

        subgraph services["services/"]
            SMVR[mvr.py — MVR Obligations API]
            SCC[cambiocuba.py — CambioCuba API]
            SQC[quickchart.py — QuickChart chart rendering]
            SBG[bgtoll.py — e-Vignette API]
            SST[sofiatraffic.py — Sofia Parking API]
            SBO[boleron.py — GTP / MTPL / fines / vehicle data API]
            SPA[parsing.py — API values to language-neutral codes]
        end

        subgraph scheduler["scheduler/"]
            JQ[jobs.py — daily_obligations_report]
        end
    end

    TG <-->|polling| RB
    RB --> handlers & JQ
    handlers --> DB
    HLA --> LB
    HO --> SMVR & SBG & SST & SBO
    HU --> SCC & SQC
    JQ --> SMVR & SBG & SST & SBO & DB
    HO & JQ & SMVR --> LB
    SBG & SST & SBO --> SPA
    RB & services & DB & JQ -.-> MX
    PR([Prometheus]) -->|scrape :8000| MX
    GF([Grafana]) --> PR
```

---

## Project Structure

```
notify_bot/
  __init__.py
  run_bot.py           — entry point
  config.py            — env var reading
  db.py                — async SQLite CRUD (aiosqlite)
  metrics.py           — Prometheus metrics (golden signals) and /metrics server
  middlewares.py       — @require_approved decorator
  report_checks.py     — the daily report's checks and which ones apply to a user
  i18n.py              — gettext translation: _(), ngettext(), use_language()
  labels.py            — translated display labels for the codes services return
  locale/              — gettext catalogs: notify_bot.pot, <lang>/LC_MESSAGES/notify_bot.po
  handlers/
    common.py          — /start, /help, /request
    language.py        — /language, and the pre-handler that sets each update's language
    admin.py           — /approve, /deny, /pending, /users
    enroll.py          — /enroll wizard, /myinfo, /unenroll
    vehicles.py        — /vehicles, /addvehicle
    alerts.py          — /alerts
    obligations.py     — /driver, /plate, /vignette, /sticker, /clamp, /gtp, /mtpl, /fines, /vehicle
    menu.py            — /help menu buttons
    eur.py             — /change
  services/
    mvr.py             — MVR Obligations API (httpx async)
    cambiocuba.py      — CambioCuba exchange rate API
    quickchart.py      — QuickChart chart rendering (PNG)
    bgtoll.py          — e-Vignette API (bgtoll.bg)
    sofiatraffic.py    — Sofia parking APIs (sofiatraffic.bg)
    boleron.py         — GTP, MTPL, fines and vehicle data (boleron.bg)
    parsing.py         — API values (Bulgarian or coded) to language-neutral enums
  scheduler/
    jobs.py            — daily_obligations_report job
deploy/observability/
  prometheus.yml       — scrape config for the bot
  grafana/             — datasource + dashboard provisioning, notify-bot.json dashboard
docs/
  plan.md              — architecture & reference (Mermaid diagrams)
  api-sofiatraffic.md  — Sofia Traffic API reference
tests/
  conftest.py
  test_db.py
  test_mvr.py
  test_middlewares.py
  test_bgtoll.py
  test_sofiatraffic.py
```

---

## API Notes

- **MVR API** — `https://e-uslugi.mvr.bg/api/Obligations/AND` — public REST API
  from the Bulgarian Motor Vehicle Administration.
- **bgtoll API** — `https://check.bgtoll.bg/check/vignette/plate/{country}/{plate}` —
  may be blocked by Cloudflare from server IPs.
- **Sofia Traffic API** — `https://www.sofiatraffic.bg/bg/parking/{endpoint}/{plate}` —
  requires a Laravel CSRF token; may be blocked by Cloudflare.

See [docs/api-sofiatraffic.md](docs/api-sofiatraffic.md) for the full Sofia
Traffic API reference including the CSRF flow.

---

## License

MIT — see [LICENSE](LICENSE).
