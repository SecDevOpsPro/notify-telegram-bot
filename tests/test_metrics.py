"""Tests for notify_bot.metrics — labels stay bounded and signals are recorded."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from prometheus_client import REGISTRY
from telegram import Update
from telegram.ext import Application, CommandHandler, ConversationHandler

from notify_bot import metrics


def _sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


async def _noop(*_: object) -> None:
    return None


def _command_update(text: str) -> MagicMock:
    update = MagicMock(spec=Update)
    update.callback_query = None
    update.effective_message.text = text
    return update


def _callback_update(data: str | None) -> MagicMock:
    update = MagicMock(spec=Update)
    update.callback_query.data = data
    return update


@pytest.fixture
def registered_commands() -> None:
    app = Application.builder().token("123:abc").build()
    app.add_handler(CommandHandler("plate", _noop))
    app.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("enroll", _noop)],
            states={0: [CommandHandler("skip", _noop)]},
            fallbacks=[CommandHandler("cancel", _noop)],
        )
    )
    metrics.register_commands(app)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("/plate CA1234AB", "/plate"),
        ("/Plate@notify_bot", "/plate"),
        ("/enroll", "/enroll"),
        ("/skip", "/skip"),
        ("/whatever", "/unknown"),
        ("CA1234AB", "message"),
    ],
)
def test_update_kind_for_messages(registered_commands: None, text: str, kind: str) -> None:
    assert metrics.update_kind(_command_update(text)) == kind


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        ("veh:del:CA1234AB", "callback:veh"),
        ("cmd:plate:X", "callback:cmd"),
        ("Robert'); DROP", "callback:other"),
        (None, "callback:other"),
    ],
)
def test_update_kind_for_callbacks(data: str | None, kind: str) -> None:
    assert metrics.update_kind(_callback_update(data)) == kind


def test_update_kind_for_non_update() -> None:
    assert metrics.update_kind(object()) == "other"


async def test_track_service_records_success_and_failure() -> None:
    @metrics.track_service("testsvc")
    async def fetch(*, ok: bool) -> int:
        if not ok:
            raise ValueError("boom")
        return 7

    ok_labels = {"service": "testsvc", "operation": "fetch", "outcome": "ok"}
    err_labels = {"service": "testsvc", "operation": "fetch", "outcome": "error"}
    before_ok = _sample("notify_bot_service_call_duration_seconds_count", ok_labels)
    before_err = _sample("notify_bot_service_call_duration_seconds_count", err_labels)

    assert await fetch(ok=True) == 7
    with pytest.raises(ValueError):
        await fetch(ok=False)

    assert _sample("notify_bot_service_call_duration_seconds_count", ok_labels) == before_ok + 1
    assert _sample("notify_bot_service_call_duration_seconds_count", err_labels) == before_err + 1
    assert (
        _sample(
            "notify_bot_service_errors_total",
            {"service": "testsvc", "operation": "fetch", "error": "ValueError"},
        )
        >= 1
    )
    assert fetch.__name__ == "fetch"


async def test_update_processor_times_updates_and_tracks_in_flight() -> None:
    processor = metrics.InstrumentedUpdateProcessor(4)
    assert _sample("notify_bot_updates_max_concurrent") == 4
    seen_in_flight: list[float] = []

    async def handle() -> None:
        seen_in_flight.append(_sample("notify_bot_updates_in_progress"))

    labels = {"kind": "other"}
    before = _sample("notify_bot_update_duration_seconds_count", labels)
    await processor.process_update(object(), handle())

    assert seen_in_flight == [1.0]
    assert _sample("notify_bot_updates_in_progress") == 0
    assert _sample("notify_bot_update_duration_seconds_count", labels) == before + 1


def test_record_update_error_labels_jobs() -> None:
    labels = {"kind": "job", "error": "RuntimeError"}
    before = _sample("notify_bot_update_errors_total", labels)
    metrics.record_update_error(None, RuntimeError("x"))
    assert _sample("notify_bot_update_errors_total", labels) == before + 1


async def test_event_loop_lag_monitor_observes() -> None:
    before = _sample("notify_bot_event_loop_lag_seconds_count")
    task = asyncio.create_task(metrics.monitor_event_loop_lag(interval=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    assert _sample("notify_bot_event_loop_lag_seconds_count") > before


async def test_db_lock_wait_is_recorded() -> None:
    from notify_bot import db

    before = _sample("notify_bot_db_lock_wait_seconds_count")
    await db.init_db()
    try:
        await db.get_all_approved_with_profiles()
    finally:
        await db.close_db()
    assert _sample("notify_bot_db_lock_wait_seconds_count") > before
