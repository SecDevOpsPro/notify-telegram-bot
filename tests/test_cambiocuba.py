"""Tests for the CambioCuba rates client (notify_bot/services/cambiocuba.py)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest

from notify_bot.services import cambiocuba
from notify_bot.services.cambiocuba import (
    BankRate,
    CambioCubaError,
    DayStats,
    get_bank_rates,
    get_daily_stats,
)

_REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def _empty_cache():
    cambiocuba._daily_cache.clear()
    yield
    cambiocuba._daily_cache.clear()


def _client_returning(handler):
    def factory(**kwargs):
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(cambiocuba.httpx, "AsyncClient", side_effect=factory)


_DAY = {
    "_id": "2026-12-19",
    "avg": 972.78,
    "compra": 90,
    "compra_median": 965.0,
    "count_values": 189,
    "fecha": "2026-12-19",
    "max": 1100.0,
    "median": 970.0,
    "min": 925.0,
    "mode": 970.0,
    "mode_freq": 67,
    "venta": 99,
    "venta_median": 974.0,
}


async def test_daily_stats_parses_sorts_and_skips_unusable_days():
    one_sided = {**_DAY, "_id": "2026-12-18", "venta": 0, "venta_median": None}
    empty = {**_DAY, "_id": "2026-12-17", "median": 0}
    broken = {"_id": "2026-12-16"}
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[_DAY, one_sided, empty, broken])

    with _client_returning(handler):
        history = await get_daily_stats("USD")

    days = history.days
    assert not history.from_cache
    assert [d.day for d in days] == [date(2026, 12, 18), date(2026, 12, 19)]
    assert days[1] == DayStats(
        day=date(2026, 12, 19),
        median=970.0,
        low=925.0,
        high=1100.0,
        offers=189,
        buy_offers=90,
        sell_offers=99,
        buy_median=965.0,
        sell_median=974.0,
    )
    assert days[0].sell_median is None
    assert seen[0].url.params["cur"] == "USD"


async def test_daily_stats_are_cached_per_currency():
    calls: list[str] = []

    def handler(request):
        calls.append(request.url.params["cur"])
        return httpx.Response(200, json=[_DAY])

    with _client_returning(handler):
        await get_daily_stats("USD")
        await get_daily_stats("USD")
        await get_daily_stats("ECU")

    assert calls == ["USD", "ECU"]


class _Clock:
    """Stands in for cambiocuba._now so tests can move time forward."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _flaky(*, fail: list[bool]):
    """A handler that answers 200 or 503 per call, in order."""
    outcomes = iter(fail)

    def handler(request):
        return (
            httpx.Response(503, text="down") if next(outcomes) else httpx.Response(200, json=[_DAY])
        )

    return handler


async def test_daily_stats_refetch_after_the_cache_expires():
    clock = _Clock()
    calls: list[str] = []

    def handler(request):
        calls.append(request.url.params["cur"])
        return httpx.Response(200, json=[_DAY])

    with patch.object(cambiocuba, "_now", clock), _client_returning(handler):
        await get_daily_stats("USD")
        clock.now += timedelta(minutes=16)
        history = await get_daily_stats("USD")

    assert calls == ["USD", "USD"]
    assert history.fetched_at == clock.now


async def test_failed_refresh_serves_cached_data_with_the_error():
    clock = _Clock()
    with patch.object(cambiocuba, "_now", clock), _client_returning(_flaky(fail=[False, True])):
        first = await get_daily_stats("USD")
        clock.now += timedelta(hours=3)
        history = await get_daily_stats("USD")

    assert history.from_cache
    assert isinstance(history.error, CambioCubaError)
    assert history.error.response is not None
    assert history.days == first.days
    assert history.fetched_at == first.fetched_at
    # The failure doesn't replace the cache: the next call still sees the original fetch.
    assert cambiocuba.last_fetched("USD") == first.fetched_at


async def test_failed_refresh_raises_when_the_cache_is_too_old():
    clock = _Clock()
    with patch.object(cambiocuba, "_now", clock), _client_returning(_flaky(fail=[False, True])):
        await get_daily_stats("USD")
        clock.now += cambiocuba.MAX_CACHE_AGE + timedelta(minutes=1)
        with pytest.raises(CambioCubaError):
            await get_daily_stats("USD")

    assert cambiocuba.last_fetched("USD") is not None


async def test_last_fetched_is_none_before_any_success():
    with _client_returning(_flaky(fail=[True])):
        with pytest.raises(CambioCubaError):
            await get_daily_stats("USD")
    assert cambiocuba.last_fetched("USD") is None


async def test_daily_stats_http_error_keeps_response():
    with _client_returning(lambda request: httpx.Response(503, text="down")):
        with pytest.raises(CambioCubaError) as info:
            await get_daily_stats("USD")
    assert info.value.response is not None
    assert info.value.response.status_code == 503


async def test_daily_stats_rejects_non_list_body_and_keeps_response():
    with _client_returning(lambda request: httpx.Response(200, json={"message": "nope"})):
        with pytest.raises(CambioCubaError, match="expected a list") as info:
            await get_daily_stats("USD")
    assert info.value.response is not None
    assert info.value.response.json() == {"message": "nope"}


async def test_bank_rates_reject_non_list_body_and_keep_response():
    with _client_returning(lambda request: httpx.Response(200, json={"message": "nope"})):
        with pytest.raises(CambioCubaError, match="bank rates: expected a list") as info:
            await get_bank_rates("USD")
    assert info.value.response is not None


async def test_daily_stats_with_no_usable_days_are_logged(caplog):
    with _client_returning(lambda request: httpx.Response(200, json=[{"_id": "2026-12-19"}])):
        history = await get_daily_stats("USD")
    assert history.days == []
    assert "no usable days for USD" in caplog.text


async def test_daily_stats_connection_error():
    def handler(request):
        raise httpx.ConnectError("refused")

    with _client_returning(handler):
        with pytest.raises(CambioCubaError):
            await get_daily_stats("USD")


async def test_bank_rates_for_one_currency_newest_first():
    payload = [
        {
            "effective_date": "2026-11-28",
            "name": "CADECA",
            "rates": {"USD": {"buy": 975.0, "sell": 1010.0}},
        },
        {
            "effective_date": "2026-12-19",
            "name": "CADECA",
            "rates": {"USD": {"buy": 967.0, "sell": 985.0}, "EUR": {"buy": 1007, "sell": 1017}},
        },
        {"effective_date": "2026-12-13", "name": "BPA", "rates": {"EUR": {"buy": 1, "sell": 2}}},
    ]
    with _client_returning(lambda request: httpx.Response(200, json=payload)):
        rates = await get_bank_rates("USD")

    assert rates == [
        BankRate(institution="CADECA", effective=date(2026, 12, 19), buy=967.0, sell=985.0),
        BankRate(institution="CADECA", effective=date(2026, 11, 28), buy=975.0, sell=1010.0),
    ]
