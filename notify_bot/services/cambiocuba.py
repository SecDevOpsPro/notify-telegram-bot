"""
Async client for the CambioCuba informal exchange-rate API.

The API is undocumented: these are the public, token-less endpoints its own web
frontend (img.cambiocuba.money) calls. Rates are CUP per unit of the currency.
Some sibling endpoints also return the raw offer messages, with usernames —
this module never requests those.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from notify_bot.errors import ServiceError
from notify_bot.metrics import track_service

logger = logging.getLogger(__name__)

_API = "https://api.cambiocuba.money/api"
_DAILY_STATS_URL = f"{_API}/v1/x-rates-all-days-stats-by-currency"
_BANK_RATES_URL = f"{_API}/formal_rates/banks-x-rates"

_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "en-US,en;q=0.9",
    "origin": "https://img.cambiocuba.money",
    "referer": "https://img.cambiocuba.money/",
    "user-agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
    ),
}

#: The daily-stats endpoint returns every day since 2021 (~450 KB per currency)
#: and has no date filter, so responses are cached and trimmed to recent days.
_CACHE_TTL = timedelta(minutes=15)
#: When a refresh fails, cached data up to this old is served instead.
MAX_CACHE_AGE = timedelta(hours=24)
_KEEP_DAYS = 400

_daily_cache: dict[str, RateHistory] = {}


def _now() -> datetime:
    return datetime.now(UTC)


class CambioCubaError(ServiceError):
    """The CambioCuba API failed or returned something unexpected."""


@dataclass(frozen=True, slots=True)
class DayStats:
    """
    One day of informal-market offers for a currency.

    ``buy_*`` are offers to buy the currency (bids), ``sell_*`` offers to sell it
    (asks). A side with no offers that day has a ``None`` median. Today's entry
    is still filling up.
    """

    day: date
    median: float
    low: float
    high: float
    offers: int
    buy_offers: int
    sell_offers: int
    buy_median: float | None
    sell_median: float | None


@dataclass(frozen=True, slots=True)
class RateHistory:
    """
    A currency's daily stats and when CambioCuba returned them.

    ``error`` is set when the latest refresh failed and these are cached days
    from an earlier fetch.
    """

    days: list[DayStats]
    fetched_at: datetime  # UTC
    error: CambioCubaError | None = None

    @property
    def from_cache(self) -> bool:
        """True when these days came from the cache after a failed refresh."""
        return self.error is not None


@dataclass(frozen=True, slots=True)
class BankRate:
    """A formal institution's rate for one currency: what it pays and what it charges."""

    institution: str
    effective: date
    buy: float
    sell: float


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _parse_day(entry: dict[str, Any]) -> DayStats:
    return DayStats(
        day=date.fromisoformat(entry["_id"]),
        median=float(entry["median"]),
        low=float(entry["min"]),
        high=float(entry["max"]),
        offers=int(entry["count_values"]),
        buy_offers=int(entry.get("compra") or 0),
        sell_offers=int(entry.get("venta") or 0),
        buy_median=_optional_float(entry.get("compra_median")),
        sell_median=_optional_float(entry.get("venta_median")),
    )


async def _get_list(what: str, url: str, params: dict[str, str] | None = None) -> list[Any]:
    """GET *url* and return its JSON array; every failure carries the response when there is one."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, params=params, headers=_HEADERS)
    except httpx.HTTPError as exc:
        raise CambioCubaError(f"CambioCuba connection error: {exc}") from exc
    if resp.status_code != 200:
        raise CambioCubaError(f"CambioCuba returned HTTP {resp.status_code}", response=resp)
    try:
        data = resp.json()
    except ValueError as exc:
        raise CambioCubaError("CambioCuba returned non-JSON", response=resp) from exc
    if not isinstance(data, list):
        raise CambioCubaError(f"CambioCuba {what}: expected a list", response=resp)
    return data


def last_fetched(currency: str) -> datetime | None:
    """When CambioCuba last answered for *currency* in this process, or ``None`` if never."""
    cached = _daily_cache.get(currency)
    return cached.fetched_at if cached else None


async def get_daily_stats(currency: str) -> RateHistory:
    """
    Daily stats for *currency* (CambioCuba code: ``USD``, ``ECU``, ``CAD``…), oldest first.

    Covers up to the last ``_KEEP_DAYS`` days. Entries the API returns without
    a usable median are skipped. A result younger than ``_CACHE_TTL`` is reused
    as is. When a refresh fails, the cached result is returned instead — with
    ``error`` set — as long as it is younger than ``MAX_CACHE_AGE``.

    Raises:
        CambioCubaError: when the refresh fails and there is no usable cached data.
    """
    cached = _daily_cache.get(currency)
    if cached and _now() - cached.fetched_at < _CACHE_TTL:
        return cached

    try:
        days = await fetch_daily_stats(currency)
    except CambioCubaError as exc:
        if cached and _now() - cached.fetched_at < MAX_CACHE_AGE:
            logger.warning("CambioCuba %s failed; serving cached data: %s", currency, exc)
            return replace(cached, error=exc)
        raise

    fresh = RateHistory(days=days, fetched_at=_now())
    _daily_cache[currency] = fresh
    return fresh


@track_service("cambiocuba")
async def fetch_daily_stats(currency: str) -> list[DayStats]:
    """Download and parse *currency*'s daily stats, uncached (see :func:`get_daily_stats`)."""
    data = await _get_list(f"daily stats for {currency}", _DAILY_STATS_URL, {"cur": currency})

    days: list[DayStats] = []
    for entry in data:
        try:
            stats = _parse_day(entry)
        except (KeyError, TypeError, ValueError):
            logger.debug("Skipping malformed CambioCuba entry for %s: %r", currency, entry)
            continue
        if stats.median > 0:
            days.append(stats)
    if not days:
        logger.warning(
            "CambioCuba returned no usable days for %s (%d entries)", currency, len(data)
        )
    days.sort(key=lambda d: d.day)
    return days[-_KEEP_DAYS:]


@track_service("cambiocuba")
async def get_bank_rates(currency: str) -> list[BankRate]:
    """
    Formal rates (BPA, BANDEC, BANMET, CADECA…) for *currency* (ISO code: ``USD``, ``EUR``).

    An institution can appear more than once (different modalities or dates);
    entries are returned newest first.

    Raises:
        CambioCubaError: on connection errors, non-2xx responses or a non-list body.
    """
    data = await _get_list("bank rates", _BANK_RATES_URL)

    rates: list[BankRate] = []
    for entry in data:
        try:
            rate = entry["rates"][currency]
            rates.append(
                BankRate(
                    institution=str(entry["name"]),
                    effective=date.fromisoformat(entry["effective_date"]),
                    buy=float(rate["buy"]),
                    sell=float(rate["sell"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    rates.sort(key=lambda r: r.effective, reverse=True)
    return rates
