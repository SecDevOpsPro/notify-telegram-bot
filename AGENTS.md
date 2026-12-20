# AGENTS.md

Guidance for AI coding agents working in this repository.

> **Keep this file current.** If your change adds/removes/moves a module,
> changes a core convention (e.g. the DB connection model, error handling,
> access control), or alters setup/test/lint commands, update the relevant
> section of this file in the same change — don't leave it to a separate ask.
>
> **Keep the diagrams current too.** Adding, removing or moving a module,
> command, service or table changes the architecture: update the Mermaid
> diagrams and structure trees in `README.md` (Architecture, Project Structure)
> and `docs/plan.md` (Architecture Overview, Package Structure, Database
> Schema) in the same change.

## What this is

A private Telegram bot (`notify_bot`) that checks Bulgarian government
services (MVR obligations, e-vignette, Sofia parking sticker, wheel clamps)
and Cuban exchange rates, and sends a daily scheduled report to approved
users. Python 3.12, `python-telegram-bot`, async SQLite via `aiosqlite`.

See `README.md` for features/commands and the architecture diagram, and
`docs/plan.md` / `docs/api-sofiatraffic.md` for deeper reference.

## Setup & commands

Dependency and task management goes through `uv` and `mise`.

```sh
uv sync                              # install deps
uv run python -m notify_bot.run_bot  # run the bot (needs TOKEN, ADMIN_TELEGRAM_ID)
uv run pytest tests/                 # run tests
uv run ruff format .                 # format
uv run ruff check .                  # lint
uv run mypy notify_bot               # type-check
```

Translations (gettext, via Babel):

```sh
mise run i18n-update    # extract _() strings into locale/notify_bot.pot, merge into each .po
mise run i18n-compile   # build the .mo catalogs the bot loads (git-ignored; Docker builds them)
```

Equivalent `mise` tasks exist: `mise run tests`, `mise run format`, `mise run lint`
(format + `ruff check --fix`), `mise run typecheck`. CI fails when
`locale/notify_bot.pot` is out of date — run `mise run i18n-update` after adding
or changing a `_()` string.

Required env vars for local runs: `TOKEN`, `ADMIN_TELEGRAM_ID`. See
`notify_bot/config.py` for the full list (all config is env-var driven,
no config files read at runtime — `config.json.tpl` is only a template for
Docker Compose's env file).

## Code layout

```
notify_bot/
  run_bot.py       entry point, PTB Application wiring
  config.py        all env-var config in one place
  db.py            async SQLite layer, single shared connection
  errors.py        format_error() — verbose detail for admin/debug users only
  metrics.py       Prometheus golden-signal metrics, @track_service, /metrics server
  egn.py           is_egn() — tells a Bulgarian EGN from other 10-digit national IDs (LNCH)
  formatting.py    align_fields() — label/value rows that line up in Telegram's proportional font
  payment_buttons.py  build_copy_keyboard() — tap-to-copy (copy_text) buttons for one fine's IBAN/BIC/reason/amount;
                   build_fines_keyboard() — the daily report's /driver and per-plate /plate shortcut buttons
  middlewares.py   @require_approved decorator
  updates.py       require() to narrow PTB's optional Update fields; HandlerCallback type
  report_checks.py the daily report's check names and labels, and which ones apply to a user
  i18n.py          _() / ngettext() over gettext; the language is a per-request context var (use_language)
  labels.py        translated display labels for the codes services return (zone, engine, color, law…)
  locale/          gettext catalogs: notify_bot.pot and <lang>/LC_MESSAGES/notify_bot.po
  handlers/        one module per command group (language.py: /language + per-update language)
  services/        one module per external API (mvr, bgtoll, sofiatraffic, cambiocuba, boleron,
                   quickchart — renders charts to PNG); parsing.py turns API values into codes
  scheduler/       daily report job
```

New external integrations go in `services/`, new commands in `handlers/`,
wired up in `run_bot.py`.

## Conventions to preserve

- **Single shared SQLite connection.** `db.py` intentionally uses one
  long-lived `aiosqlite` connection guarded by `_connection_lock`, not a
  connection-per-call or a pool. Read the module docstring in `db.py`
  before touching connection handling — this was a deliberate fix for a
  concurrency bug, not an oversight.
- **Vehicles and the main vehicle.** A user has up to `db.MAX_VEHICLES` rows
  in `user_vehicles`; `user_profiles.vehicle_plate` names the main
  (preferred) one. Change it only through the `db` vehicle functions
  (`save_vehicle`, `set_preferred_vehicle`, `delete_vehicle`), which keep it
  pointing at an existing vehicle. Plate commands resolve their plate with
  `obligations._pick_vehicle` (argument, else main vehicle).
- **Table timestamps.** Every table has `created_at` and `updated_at` columns
  from the moment it's created, so neither needs a migration later.
- **Daily report opt-outs.** `/alerts` stores only what a user switched off, in
  `report_opt_outs` by plate (`''` for personal checks), so checks default to on.
  A new report check needs an entry in `report_checks.py` and an enabled test in
  `scheduler.jobs._build_report`. A disabled check makes no API call and appears
  only in its message's "Hidden" footer.
- **API values are codes, not text.** A service parses a fixed set of API
  values (zone, status, engine, color, …) into a `StrEnum` or structured value
  via `services/parsing.py`, and keeps the raw string when it doesn't recognize
  one (`Zone | str | None`). Translation happens at render time in `labels.py`
  with `_()`; an unknown raw value is shown as-is. Free text and payment data
  (fine descriptions, insurer, IBAN, payment reason) are never translated.
  Bulgarian strings used to match API data are not display text — never wrap
  them in `_()`.
- **Every user-facing string is translatable.** Wrap it in `_()` from
  `notify_bot.i18n` (`ngettext()` for counts), with named placeholders formatted
  after translation: `_("Plate {plate}").format(plate=plate)` — never an f-string
  inside `_()`. Don't build translated text at import time (module constants);
  build it inside the function that renders the message. The current language is
  set per update by the `language.py` pre-handler (group -1) and per user in the
  daily report; a message sent to *another* user (e.g. the admin, or a user being
  approved) must be rendered with `use_language()` in the recipient's language.
  Log messages, callback data and metric labels stay in English.
- **Async everywhere.** HTTP calls use `httpx` (async), never `requests`,
  to avoid blocking the event loop.
- **Error visibility split.** `errors.format_error()` gives full exception
  detail only to the admin / users in `config.DEBUG_USER_IDS`; everyone
  else gets a terse message. Keep new error paths going through it rather
  than leaking tracebacks to regular users. Service exceptions subclass
  `errors.ServiceError` — pass `response=resp` (or chain the
  `httpx.HTTPStatusError`) so debug users see the request, status and body.
  Add any new sensitive query parameter to `errors._REDACTED_PARAMS`.
- **Access control.** Commands that touch user data go through
  `@require_approved` (`middlewares.py`). Public commands (`/start`,
  `/help`, `/request`, `/change`) intentionally skip it.
- **Typed handlers.** `mypy notify_bot` must stay clean. PTB types
  `update.message`, `update.effective_user`, `update.callback_query` and
  `context.user_data` as optional — narrow them once at the top of a handler
  with `require(update.message, "message")` (`updates.py`) rather than
  dereferencing them directly or adding `# type: ignore`. DB rows are
  `TypedDict`s (`db.UserRow`, `db.ProfileRow`, `db.VehicleRow`, `db.ReportTarget`), not bare
  `dict`s; use `HandlerCallback[T]` to annotate decorators that wrap handlers.
- **Service API shape.** A `services/` function taking two same-typed
  credential strings (EGN vs licence number, plate vs talon) takes them
  keyword-only (`def check_fines(*, driver_licence_no, egn)`) — a swap is
  invisible to mypy otherwise, and the argument order differs between APIs.
  Result dataclasses are `frozen=True, slots=True`; keep raw API entries
  (`mvr.RawObligation`) and display strings (`mvr._RenderedGroup`) as
  separate types.
- **Metrics.** Every public async function in `services/` carries
  `@track_service("<module>")` (latency, outcome, error class). A caching
  wrapper leaves it to the uncached call it wraps (`cambiocuba.get_daily_stats`
  → `fetch_daily_stats`), so cache hits don't count as API calls and a cached
  fallback doesn't hide a failed request. Keep label
  values bounded — command names, callback prefixes, exception class names;
  never user IDs, plates or free text. Adding a metric or renaming one means
  updating the Grafana dashboard in `deploy/observability/grafana/dashboards/`.
- **Config is env-var only**, centralized in `config.py` — don't read
  `os.environ` directly from handlers/services.
- Secrets (`.sops.yaml` present) are managed with `sops`/`age`; never
  commit decrypted secrets or real tokens.

## Testing

- Tests live in `tests/`, mirroring the module they cover
  (`test_db.py`, `test_mvr.py`, etc.), using `pytest` + `pytest-asyncio`
  (`asyncio_mode = "auto"`) and `pytest-mock`.
- `DATABASE_PATH` can be overridden via env var for test isolation — see
  `conftest.py`.
- Run the targeted test file while iterating, then the full suite
  (`uv run pytest tests/`) before finishing.

## PR/CI expectations

- CI (`.github/workflows/pr-tests.yaml`) builds the package with `uv build`
  and runs `pytest tests/` on every PR to `main`. Keep changes passing
  `ruff check .` and the test suite (and, ideally, `mypy notify_bot`).
- Dependencies are pinned in `pyproject.toml`/`uv.lock` and kept current by
  Renovate (`renovate.json5`) — avoid hand-editing version pins unless
  necessary.
