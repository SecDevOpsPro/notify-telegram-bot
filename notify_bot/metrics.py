"""Prometheus metrics — the four golden signals for the bot.

* **Traffic** — ``notify_bot_update_duration_seconds_count`` (updates handled, by
  ``kind``) and ``notify_bot_service_call_duration_seconds_count`` (external API calls).
* **Latency** — the same two histograms' buckets.
* **Errors** — ``notify_bot_update_errors_total`` (exceptions that escaped a handler
  or job) and the ``outcome="error"`` series of the service histogram, broken down
  by exception class in ``notify_bot_service_errors_total``.
* **Saturation** — ``notify_bot_updates_in_progress`` against
  ``notify_bot_updates_max_concurrent``, ``notify_bot_event_loop_lag_seconds``,
  ``notify_bot_db_lock_wait_seconds`` (the single shared SQLite connection is
  the bot's one serialisation point), plus the default ``process_*`` collectors.

Exposed over HTTP by :func:`start_server` (port ``config.METRICS_PORT``).

Label values are kept to a bounded set: commands the bot registered, the
callback-data prefix, and exception class names — never user IDs, plates or
free text.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, ParamSpec, TypeVar

from prometheus_client import Counter, Gauge, Histogram, Info, start_http_server
from telegram import Update
from telegram.ext import (
    Application,
    BaseHandler,
    CommandHandler,
    ConversationHandler,
    SimpleUpdateProcessor,
)

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

# Telegram round-trips dominate update latency; external gov APIs (and the
# FlareSolverr path) can take tens of seconds.
_UPDATE_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 60, 120)
_SERVICE_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 70, 120)
_FAST_BUCKETS = (0.0005, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)

# ── Metric definitions ────────────────────────────────────────────────────────

BUILD_INFO = Info("notify_bot_build", "Bot build information")

UPDATE_DURATION = Histogram(
    "notify_bot_update_duration_seconds",
    "Time spent handling one Telegram update, by kind (/command, callback:<prefix>, …)",
    ["kind"],
    buckets=_UPDATE_BUCKETS,
)
UPDATE_ERRORS = Counter(
    "notify_bot_update_errors_total",
    "Exceptions that escaped a handler or job and reached the global error handler",
    ["kind", "error"],
)
UPDATES_IN_PROGRESS = Gauge(
    "notify_bot_updates_in_progress", "Telegram updates currently being handled"
)
UPDATES_MAX_CONCURRENT = Gauge(
    "notify_bot_updates_max_concurrent", "Concurrency limit of the update processor"
)

SERVICE_DURATION = Histogram(
    "notify_bot_service_call_duration_seconds",
    "Duration of one external service call (including the service's own retries)",
    ["service", "operation", "outcome"],
    buckets=_SERVICE_BUCKETS,
)
SERVICE_ERRORS = Counter(
    "notify_bot_service_errors_total",
    "Failed external service calls, by exception class",
    ["service", "operation", "error"],
)

DB_LOCK_WAIT = Histogram(
    "notify_bot_db_lock_wait_seconds",
    "Time spent waiting for the shared SQLite connection lock",
    buckets=_FAST_BUCKETS,
)
EVENT_LOOP_LAG = Histogram(
    "notify_bot_event_loop_lag_seconds",
    "How late the event loop woke a 1-second sleep (blocking work shows up here)",
    buckets=_FAST_BUCKETS,
)

DAILY_REPORTS = Counter(
    "notify_bot_daily_reports_total",
    "Per-user daily reports, by outcome (sent, empty, failed)",
    ["outcome"],
)
DAILY_REPORT_LAST_RUN = Gauge(
    "notify_bot_daily_report_last_run_timestamp_seconds",
    "Unix time the daily report dispatcher last ran",
)
DAILY_REPORT_USERS = Gauge(
    "notify_bot_daily_report_users", "Users scheduled by the last daily report run"
)

# ── Update classification ─────────────────────────────────────────────────────

_known_commands: frozenset[str] = frozenset()
_CALLBACK_PREFIX = re.compile(r"[a-z_]{1,16}")


def _handler_commands(handler: BaseHandler[Any, Any, Any]) -> set[str]:
    if isinstance(handler, CommandHandler):
        return set(handler.commands)
    if isinstance(handler, ConversationHandler):
        found: set[str] = set()
        nested = [*handler.entry_points, *handler.fallbacks]
        for state_handlers in handler.states.values():
            nested.extend(state_handlers)
        for inner in nested:
            found |= _handler_commands(inner)
        return found
    return set()


def register_commands(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Remember the commands the bot handles, so only those become label values."""
    global _known_commands
    commands: set[str] = set()
    for group in application.handlers.values():
        for handler in group:
            commands |= _handler_commands(handler)
    _known_commands = frozenset(c.lower() for c in commands)


def update_kind(update: object) -> str:
    """A bounded label for *update*: ``/cmd``, ``callback:<prefix>``, ``message`` or ``other``."""
    if not isinstance(update, Update):
        return "other"
    if update.callback_query is not None:
        prefix = (update.callback_query.data or "").split(":", 1)[0]
        return f"callback:{prefix}" if _CALLBACK_PREFIX.fullmatch(prefix) else "callback:other"
    message = update.effective_message
    if message is None:
        return "other"
    text = message.text or ""
    if text.startswith("/"):
        command = text.split(maxsplit=1)[0][1:].split("@", 1)[0].lower()
        return f"/{command}" if command in _known_commands else "/unknown"
    return "message"


def record_update_error(update: object, error: BaseException | None) -> None:
    kind = update_kind(update) if update is not None else "job"
    UPDATE_ERRORS.labels(kind, type(error).__name__ if error else "None").inc()


class InstrumentedUpdateProcessor(SimpleUpdateProcessor):
    """PTB update processor that times every update and tracks in-flight count."""

    __slots__ = ()

    def __init__(self, max_concurrent_updates: int) -> None:
        super().__init__(max_concurrent_updates)
        UPDATES_MAX_CONCURRENT.set(max_concurrent_updates)

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        start = time.perf_counter()
        UPDATES_IN_PROGRESS.inc()
        try:
            await coroutine
        finally:
            UPDATES_IN_PROGRESS.dec()
            UPDATE_DURATION.labels(update_kind(update)).observe(time.perf_counter() - start)


# ── External services ─────────────────────────────────────────────────────────


def track_service(
    service: str,
) -> Callable[[Callable[P, Coroutine[Any, Any, R]]], Callable[P, Coroutine[Any, Any, R]]]:
    """Decorate a public ``services/`` coroutine to record its latency and failures."""

    def decorator(
        fn: Callable[P, Coroutine[Any, Any, R]],
    ) -> Callable[P, Coroutine[Any, Any, R]]:
        operation = fn.__name__

        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            start = time.perf_counter()
            outcome = "cancelled"
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                outcome = "error"
                SERVICE_ERRORS.labels(service, operation, type(exc).__name__).inc()
                raise
            else:
                outcome = "ok"
                return result
            finally:
                SERVICE_DURATION.labels(service, operation, outcome).observe(
                    time.perf_counter() - start
                )

        return wrapper

    return decorator


# ── Event loop lag ────────────────────────────────────────────────────────────

_LAG_INTERVAL = 1.0


async def monitor_event_loop_lag(interval: float = _LAG_INTERVAL) -> None:
    """Forever: sleep *interval* and record how late the loop woke us."""
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(interval)
        EVENT_LOOP_LAG.observe(max(0.0, loop.time() - start - interval))


# ── HTTP exposition ───────────────────────────────────────────────────────────


def start_server(port: int, addr: str, version: str) -> None:
    """Serve ``/metrics`` on *addr*:*port* from a daemon thread. Port 0 disables it."""
    BUILD_INFO.info({"version": version})
    if port <= 0:
        logger.info("Metrics endpoint disabled (METRICS_PORT=%s)", port)
        return
    try:
        start_http_server(port, addr=addr)
    except OSError as exc:
        logger.warning("Could not start metrics endpoint on %s:%s: %s", addr, port, exc)
        return
    logger.info("Metrics endpoint listening on %s:%s/metrics", addr, port)
