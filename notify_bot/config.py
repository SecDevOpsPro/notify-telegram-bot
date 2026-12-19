"""Central configuration — all settings read from environment variables."""

from __future__ import annotations

import os
from datetime import time

# ── Telegram ──────────────────────────────────────────────────────────────────
TOKEN: str = os.environ.get("TOKEN", "")

#: Telegram user ID of the bot owner / administrator.
ADMIN_TELEGRAM_ID: int = int(os.environ.get("ADMIN_TELEGRAM_ID", "0"))


def is_admin(user_id: int) -> bool:
    return ADMIN_TELEGRAM_ID != 0 and user_id == ADMIN_TELEGRAM_ID


#: Extra Telegram user IDs that get admin-level verbose error detail without
#: being full admins.  Seeded from the env var at startup, then mutable at
#: runtime via /debug and /undebug — kept in-memory (not the DB) so it still
#: works when the failure being reported *is* a DB error.
DEBUG_USER_IDS: set[int] = {
    int(_id) for _id in os.environ.get("DEBUG_USER_IDS", "").split(",") if _id.strip()
}


def is_debug_user(user_id: int) -> bool:
    return is_admin(user_id) or user_id in DEBUG_USER_IDS


def add_debug_user(user_id: int) -> None:
    DEBUG_USER_IDS.add(user_id)


def remove_debug_user(user_id: int) -> bool:
    """Return True if *user_id* was present and got removed."""
    try:
        DEBUG_USER_IDS.remove(user_id)
        return True
    except KeyError:
        return False


# ── Storage ───────────────────────────────────────────────────────────────────
DATABASE_PATH: str = os.environ.get("DATABASE_PATH", "/app/data/bot.db")

# ── Logging ───────────────────────────────────────────────────────────────────

#: File that keeps only the most recent ERROR+ log records, rotated so it never
#: grows unbounded. Lives on the same persisted volume as the database.
LOG_FILE_PATH: str = os.environ.get("LOG_FILE_PATH", "/app/data/errors.log")

_raw_log_max_bytes: str = os.environ.get("LOG_FILE_MAX_BYTES", "100000")
try:
    LOG_FILE_MAX_BYTES: int = int(_raw_log_max_bytes)
except ValueError as _e:
    raise ValueError(
        f"Invalid LOG_FILE_MAX_BYTES={_raw_log_max_bytes!r}. Expected an integer number of bytes."
    ) from _e

_raw_log_backup_count: str = os.environ.get("LOG_FILE_BACKUP_COUNT", "1")
try:
    LOG_FILE_BACKUP_COUNT: int = int(_raw_log_backup_count)
except ValueError as _e:
    raise ValueError(
        f"Invalid LOG_FILE_BACKUP_COUNT={_raw_log_backup_count!r}. Expected an integer."
    ) from _e

# ── Metrics ───────────────────────────────────────────────────────────────────

_raw_metrics_port: str = os.environ.get("METRICS_PORT", "8000")
try:
    #: Port of the Prometheus ``/metrics`` endpoint. ``0`` disables it.
    METRICS_PORT: int = int(_raw_metrics_port)
except ValueError as _e:
    raise ValueError(f"Invalid METRICS_PORT={_raw_metrics_port!r}. Expected an integer.") from _e

#: Interface the metrics endpoint binds to.
METRICS_ADDR: str = os.environ.get("METRICS_ADDR", "0.0.0.0")

# ── Scheduler ─────────────────────────────────────────────────────────────────
_raw_time: str = os.environ.get("DAILY_REPORT_TIME", "08:00")
try:
    _h, _m = _raw_time.split(":")
    #: UTC time at which the daily obligations report is sent to all approved users.
    DAILY_REPORT_TIME: time = time(int(_h), int(_m))
except (ValueError, TypeError) as _e:
    raise ValueError(
        f"Invalid DAILY_REPORT_TIME={_raw_time!r}. Expected HH:MM format (e.g. '08:00')."
    ) from _e

# ── Language ──────────────────────────────────────────────────────────────────

#: Language for users who haven't chosen one with /language and whose Telegram
#: app language the bot doesn't support.  One of ``i18n.LANGUAGES``.
DEFAULT_LANGUAGE: str = os.environ.get("DEFAULT_LANGUAGE", "en").strip().lower()

# ── MVR ───────────────────────────────────────────────────────────────────────

#: Session cookie for the MVR e-services API.  Rotate via env var when the
#: cookie expires (symptom: MVR checks return empty results or auth errors).
MVR_SESSION_ID: str = os.environ.get("MVR_SESSION_ID", "6cbf5ff2-9070-4aa8-896d-479bb79ad3a8")

# ── Proxy / Cloudflare bypass ──────────────────────────────────────────────────

#: Optional FlareSolverr base URL (e.g. ``http://flaresolverr:8191``).
#: When set, the Sofia Traffic service uses its REST API to bypass Cloudflare
#: challenges instead of making direct HTTP requests.
FLARESOLVERR_URL: str = os.environ.get("FLARESOLVERR_URL", "").rstrip("/")

# ── Charts ───────────────────────────────────────────────────────────────────

#: QuickChart base URL used to render /change's history chart. Point it at a
#: self-hosted instance (e.g. ``http://quickchart:3400``) to avoid the public one.
QUICKCHART_URL: str = os.environ.get("QUICKCHART_URL", "https://quickchart.io").rstrip("/")

# ── Boleron.bg ───────────────────────────────────────────────────────────

#: Firebase anonymous-auth API key for boleron.bg.
#: This key is public (embedded in boleron.bg's JS bundle) and used only for
#: anonymous sign-in.  Override via env var to rotate without a code change.
BOLERON_FIREBASE_API_KEY: str = os.environ.get(
    "BOLERON_FIREBASE_API_KEY", "AIzaSyAIBi31AoSZshgiHGTjwYe2TiWrl-TNrbQ"
)
