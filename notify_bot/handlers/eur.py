"""Exchange rate handler — /change command (public, no approval required)."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from babel.dates import format_date
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from notify_bot.errors import format_error
from notify_bot.i18n import _, current_language, ngettext
from notify_bot.services.cambiocuba import (
    MAX_CACHE_AGE,
    BankRate,
    DayStats,
    get_bank_rates,
    get_daily_stats,
    last_fetched,
)
from notify_bot.services.quickchart import render_chart
from notify_bot.updates import require

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Currency:
    label: str  # shown to users
    code: str  # CambioCuba currency code
    unit: str = "CUP"  # what one quoted rate buys, after the number; see _unit_text()


#: Shown by plain /change, in display order. CLA is USD on a Clásica card.
_FIAT: tuple[_Currency, ...] = (
    _Currency("USD", "USD"),
    _Currency("EUR", "ECU"),
    _Currency("CAD", "CAD"),
    _Currency("MXN", "MXN"),
    _Currency("CLA", "CLA"),
)
#: Added by /change detailed, in their own section. BTC offers quote dollars
#: paid in bitcoin ("861 CUP por 1 USD"), not the price of one bitcoin.
_CRYPTO: tuple[_Currency, ...] = (
    _Currency("USDT", "USDT_TRC20", "CUP per USDT"),
    _Currency("BTC", "BTC", "CUP per USD paid in BTC"),
    _Currency("TRX", "TRX", "CUP per TRX"),
)
_DETAILED_ARG = "detailed"


def _detailed_keyboard() -> InlineKeyboardMarkup:
    """ "cmd:<name>:<arg>" is dispatched by menu.menu_callback as ``/change detailed``."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    _("🪙 Rates + crypto"), callback_data=f"cmd:change:{_DETAILED_ARG}"
                )
            ]
        ]
    )


def _unit_text(unit: str) -> str:
    """A ``_Currency.unit`` in the current language."""
    units = {
        "CUP per USDT": _("CUP per USDT"),
        "CUP per USD paid in BTC": _("CUP per USD paid in BTC"),
        "CUP per TRX": _("CUP per TRX"),
    }
    return units.get(unit, unit)


#: Currencies with buy/sell detail, offer pressure, CADECA rates and a chart line.
_MAIN = ("USD", "EUR")
_CHART_COLORS = {"USD": "#2e7d32", "EUR": "#1565c0"}
_CHART_DAYS = 90

#: Below this many offers a day's median is too noisy; show the EMA instead
#: (elTOQUE's documented method: EMA of the last 30 daily medians).
_MIN_OFFERS = 10
_EMA_DAYS = 30
#: One side needs this many times the other's offers to count as pressure.
_PRESSURE_RATIO = 1.2
_CAPTION_LIMIT = 1024


@dataclass(frozen=True, slots=True)
class _Summary:
    label: str
    unit: str
    day: date
    rate: float
    smoothed: bool
    offers: int
    buy: float | None
    sell: float | None
    buy_offers: int
    sell_offers: int
    change_1d: float | None  # percent, None when smoothed or unknown
    change_30d: float | None
    cached_age: str | None = None  # "25 min ago" when shown from the cache after a failed refresh


def _ema(values: list[float], span: int) -> float:
    alpha = 2 / (span + 1)
    ema = values[0]
    for value in values[1:]:
        ema = alpha * value + (1 - alpha) * ema
    return ema


def _pct(new: float, old: float) -> float:
    return (new - old) / old * 100


def _median_on_or_before(days: list[DayStats], target: date) -> float | None:
    for stats in reversed(days):
        if stats.day <= target:
            return stats.median
    return None


def summarize(
    label: str, days: list[DayStats], *, unit: str = "CUP", cached_age: str | None = None
) -> _Summary:
    """Today's rate for one currency, its spread, and its 1-day / 30-day change."""
    today = days[-1]
    smoothed = today.offers < _MIN_OFFERS
    if smoothed:
        window = [d.median for d in days if d.day > today.day - timedelta(days=_EMA_DAYS)]
        rate = _ema(window, _EMA_DAYS)
        change_1d = change_30d = None
    else:
        rate = today.median
        yesterday = days[-2].median if len(days) > 1 else None
        month_ago = _median_on_or_before(days, today.day - timedelta(days=30))
        change_1d = _pct(rate, yesterday) if yesterday else None
        change_30d = _pct(rate, month_ago) if month_ago else None
    return _Summary(
        label=label,
        unit=unit,
        day=today.day,
        rate=rate,
        smoothed=smoothed,
        offers=today.offers,
        buy=today.buy_median,
        sell=today.sell_median,
        buy_offers=today.buy_offers,
        sell_offers=today.sell_offers,
        change_1d=change_1d,
        change_30d=change_30d,
        cached_age=cached_age,
    )


def _num(value: float) -> str:
    """970.0 → ``970``, 52.264 → ``52.26``."""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _change(pct: float | None) -> str:
    if pct is None:
        return "—"
    if round(pct, 1) == 0:
        return _("no change")
    return f"{'▲' if pct > 0 else '▼'} {abs(pct):.1f}%"


def _short_date(day: date) -> str:
    return format_date(day, "d MMM", locale=current_language())


def _offers(count: int) -> str:
    return ngettext("{n} offer", "{n} offers", count).format(n=count)


def _pressure_note(s: _Summary) -> str | None:
    """A line when one side of the market clearly outnumbers the other."""
    if s.buy_offers > s.sell_offers * _PRESSURE_RATIO:
        return _("📈 More buyers than sellers")
    if s.sell_offers > s.buy_offers * _PRESSURE_RATIO:
        return _("📉 More sellers than buyers")
    return None


def _fields(fields: list[tuple[str, str]]) -> list[str]:
    """Plain ``Label: value`` lines. No padding: column alignment depends on the client's font."""
    return [f"{label}: {value}" for label, value in fields]


def _currency_block(s: _Summary) -> list[str]:
    """
    A currency with enough offers: its rate, change and (for USD/EUR) both sides of the market.

    "Buyers pay" is the median price in offers to buy the currency — roughly what
    you get selling it; "Sellers ask" is the median in offers to sell it — roughly
    what you pay buying it.
    """
    fields = [
        (_("Rate"), f"<code>{_num(s.rate)}</code> {s.unit}"),
        (_("1 day"), _change(s.change_1d)),
        (_("30 days"), _change(s.change_30d)),
    ]
    title = f"<b>{s.label}</b>"
    if s.cached_age:
        title += " " + _("(cached {age})").format(age=s.cached_age)
    if s.label not in _MAIN:
        fields.append((_("Offers"), str(s.offers)))
        return [title, *_fields(fields)]

    if s.buy is not None:
        fields.append((_("Buyers pay"), f"{_num(s.buy)} ({_offers(s.buy_offers)})"))
    if s.sell is not None:
        fields.append((_("Sellers ask"), f"{_num(s.sell)} ({_offers(s.sell_offers)})"))
    lines = [title, *_fields(fields)]
    if note := _pressure_note(s):
        lines.append(note)
    return lines


def _smoothed_block(smoothed: list[_Summary]) -> list[str]:
    fields = [
        (
            s.label,
            f"~<code>{_num(s.rate)}</code> {s.unit} · {_offers(s.offers)}"
            + (" " + _("(cached)") if s.cached_age else ""),
        )
        for s in smoothed
    ]
    title = _("<b>Few offers today</b> ({days}-day average)").format(days=_EMA_DAYS)
    return [title, *_fields(fields)]


def _cadeca_block(bank_rates: dict[str, list[BankRate]]) -> list[str]:
    fields = []
    latest: date | None = None
    for label, rates in bank_rates.items():
        cadeca = next((r for r in rates if r.institution.upper() == "CADECA"), None)
        if cadeca is None:
            continue
        fields.append(
            (
                label,
                _("buys {buy} · sells {sell}").format(buy=_num(cadeca.buy), sell=_num(cadeca.sell)),
            )
        )
        latest = max(latest, cadeca.effective) if latest else cadeca.effective
    if latest is None:
        return []
    return [f"🏦 <b>CADECA</b> · {_short_date(latest)}", *_fields(fields)]


def _section(summaries: list[_Summary]) -> list[list[str]]:
    """Well-traded currencies get a block each; thin ones share one smoothed block."""
    blocks = [_currency_block(s) for s in summaries if not s.smoothed]
    if smoothed := [s for s in summaries if s.smoothed]:
        blocks.append(_smoothed_block(smoothed))
    return blocks


def render(
    fiat: list[_Summary],
    bank_rates: dict[str, list[BankRate]],
    crypto: list[_Summary] | None = None,
    warning: str | None = None,
) -> str:
    """
    The /change message as Telegram HTML: one fact per line, each rate tap-to-copy.

    *crypto* is omitted for plain /change (its reply carries a button to the
    detailed view instead) and a list for ``/change detailed``. *warning*
    (from :func:`_fetch_warning`) goes right under the title.
    """
    day = max(s.day for s in [*fiat, *(crypto or [])])
    blocks = [[_("💱 <b>Informal market · {date}</b>").format(date=_short_date(day))]]
    if warning:
        blocks.append([warning])
    blocks += _section(fiat)
    if cadeca := _cadeca_block(bank_rates):
        blocks.append(cadeca)
    if crypto:
        blocks += [[_("🪙 <b>Crypto</b>")], *_section(crypto)]
    blocks.append([_("<i>Source: cambiocuba.money</i>")])
    return "\n\n".join("\n".join(block) for block in blocks)


def chart_config(series: dict[str, list[DayStats]]) -> dict[str, Any]:
    """Chart.js v2 line chart of the daily median over the last ``_CHART_DAYS`` days."""
    end = max(days[-1].day for days in series.values())
    start = end - timedelta(days=_CHART_DAYS - 1)
    labels = [start + timedelta(days=i) for i in range(_CHART_DAYS)]
    datasets = []
    for label, days in series.items():
        by_day = {d.day: d.median for d in days}
        datasets.append(
            {
                "label": label,
                "data": [by_day.get(day) for day in labels],
                "borderColor": _CHART_COLORS.get(label, "#555555"),
                "fill": False,
                "pointRadius": 0,
                "borderWidth": 2,
                "spanGaps": True,
            }
        )
    return {
        "type": "line",
        "data": {"labels": [_short_date(day) for day in labels], "datasets": datasets},
        "options": {
            "title": {
                "display": True,
                "text": _("CUP per unit · daily median, last {days} days").format(days=_CHART_DAYS),
            },
            "scales": {
                "xAxes": [{"ticks": {"maxTicksLimit": 7, "maxRotation": 0}}],
                "yAxes": [{"ticks": {"beginAtZero": False}}],
            },
        },
    }


def _visible_length(text: str) -> int:
    """Length Telegram counts against the caption limit: tags stripped, entities decoded."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def _ago(delta: timedelta) -> str:
    """``25 min ago`` / ``3 h ago`` — relative, so it reads right in any timezone."""
    minutes = max(1, int(delta.total_seconds() // 60))
    if minutes < 60:
        return _("{n} min ago").format(n=minutes)
    return _("{n} h ago").format(n=minutes // 60)


@dataclass(slots=True)
class _FetchOutcome:
    """What /change got back from CambioCuba, request by request."""

    requests: int = 0  # currency requests plus bank-rate requests
    series: dict[str, list[DayStats]] = field(default_factory=dict)
    cached_ages: dict[str, str] = field(default_factory=dict)  # label → "25 min ago"
    too_old: list[str] = field(default_factory=list)  # failed; cached data past MAX_CACHE_AGE
    no_cache: list[str] = field(default_factory=list)  # failed; nothing cached
    no_data: list[str] = field(default_factory=list)  # answered, but with no usable days
    bank_failures: int = 0
    errors: list[Exception] = field(default_factory=list)

    @property
    def failed_requests(self) -> int:
        return len(self.cached_ages) + len(self.too_old) + len(self.no_cache)

    @property
    def cadeca_failed(self) -> bool:
        return self.bank_failures > 0

    @property
    def everything_failed(self) -> bool:
        return self.failed_requests + self.bank_failures == self.requests


def _fetch_warning(outcome: _FetchOutcome, *, chart_failed: bool = False) -> str | None:
    """
    The warning under the title: what failed, what is shown from the cache instead,
    and whether the chart is missing. Plain text.
    """
    if not (outcome.failed_requests or outcome.cadeca_failed or outcome.no_data):
        return _("⚠️ Chart not available.") if chart_failed else None
    if outcome.everything_failed:
        header = _("⚠️ Couldn't reach CambioCuba.")
    elif outcome.failed_requests or outcome.cadeca_failed:
        header = _("⚠️ Some CambioCuba requests failed.")
    else:
        header = _("⚠️ CambioCuba returned no data for some currencies.")
    lines = [header]
    by_age: dict[str, list[str]] = {}
    for label, age in outcome.cached_ages.items():
        by_age.setdefault(age, []).append(label)
    lines += [
        _("Cached data from {age}: {currencies}").format(age=age, currencies=", ".join(labels))
        for age, labels in by_age.items()
    ]
    if outcome.too_old:
        max_hours = int(MAX_CACHE_AGE.total_seconds() // 3600)
        lines.append(
            _("Not shown (cached data over {hours} h old): {currencies}").format(
                hours=max_hours, currencies=", ".join(outcome.too_old)
            )
        )
    if outcome.no_cache:
        lines.append(
            _("Not loaded: {currencies} (no cached data)").format(
                currencies=", ".join(outcome.no_cache)
            )
        )
    if outcome.no_data:
        lines.append(
            _("No data returned: {currencies}").format(currencies=", ".join(outcome.no_data))
        )
    if outcome.cadeca_failed:
        lines.append(_("Not loaded: CADECA (not cached)"))
    if chart_failed:
        lines.append(_("Chart not available."))
    return "\n".join(lines)


def _nothing_to_show(currencies: tuple[_Currency, ...], outcome: _FetchOutcome) -> str:
    """The error when no currency could be shown, fresh or cached."""
    if not outcome.errors:
        return _("⚠️ No exchange rate data available right now.")
    if fetched := [at for c in currencies if (at := last_fetched(c.code)) is not None]:
        age = _ago(datetime.now(UTC) - max(fetched))
        return _(
            "⚠️ Couldn't reach CambioCuba, and the cached data is too old to show "
            "(last updated {age}). Please try again later."
        ).format(age=age)
    return _("⚠️ Couldn't reach CambioCuba and there is no cached data. Please try again later.")


async def _fetch(
    currencies: tuple[_Currency, ...],
) -> tuple[_FetchOutcome, dict[str, list[BankRate]]]:
    """Fetch every currency and the bank rates concurrently; failures are recorded, not raised."""
    stats_results, bank_results = await asyncio.gather(
        asyncio.gather(*(get_daily_stats(c.code) for c in currencies), return_exceptions=True),
        asyncio.gather(*(get_bank_rates(label) for label in _MAIN), return_exceptions=True),
    )
    outcome = _FetchOutcome(requests=len(currencies) + len(_MAIN))
    now = datetime.now(UTC)
    for currency, result in zip(currencies, stats_results, strict=True):
        if isinstance(result, BaseException):
            logger.warning("CambioCuba stats for %s failed: %s", currency.label, result)
            if isinstance(result, Exception):
                outcome.errors.append(result)
            if last_fetched(currency.code) is None:
                outcome.no_cache.append(currency.label)
            else:
                outcome.too_old.append(currency.label)
            continue
        if result.error is not None:
            outcome.errors.append(result.error)
            outcome.cached_ages[currency.label] = _ago(now - result.fetched_at)
        if result.days:
            outcome.series[currency.label] = result.days
        else:
            logger.warning("CambioCuba returned no data for %s", currency.label)
            outcome.no_data.append(currency.label)

    bank_rates: dict[str, list[BankRate]] = {}
    for label, bank_result in zip(_MAIN, bank_results, strict=True):
        if isinstance(bank_result, BaseException):
            logger.warning("CambioCuba bank rates for %s failed: %s", label, bank_result)
            outcome.bank_failures += 1
            if isinstance(bank_result, Exception):
                outcome.errors.append(bank_result)
        else:
            bank_rates[label] = bank_result
    return outcome, bank_rates


async def eur_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Informal CUP rates with spread, trend, offer pressure, CADECA and a 90-day chart.

    ``/change detailed`` adds a separate crypto section.
    """
    message = require(update.message, "message")
    user = require(update.effective_user, "effective_user")

    args = [arg.lower() for arg in context.args or []]
    detailed = args == [_DETAILED_ARG]
    if args and not detailed:
        await message.reply_text(
            _("Usage:\n/change — exchange rates\n/change detailed — exchange rates and crypto")
        )
        return

    currencies = _FIAT + (_CRYPTO if detailed else ())
    outcome, bank_rates = await _fetch(currencies)
    series = outcome.series

    if not series:
        base = _nothing_to_show(currencies, outcome)
        if outcome.errors:
            await message.reply_html(
                format_error(user.id, html.escape(base, quote=False), outcome.errors[0])
            )
        else:
            await message.reply_text(base)
        return

    # The chart goes first so its failure can be part of the warning at the top.
    charted = {label: series[label] for label in _MAIN if label in series}
    png: bytes | None = None
    chart_error: Exception | None = None
    if charted:
        try:
            png = await render_chart(chart_config(charted))
        except Exception as exc:
            logger.warning("QuickChart render failed; sending /change as text only", exc_info=True)
            chart_error = exc

    warning = _fetch_warning(outcome, chart_failed=chart_error is not None)
    if warning:
        warning = html.escape(warning, quote=False)
        # format_error adds the detail (request, status, body) for debug users only.
        if outcome.errors:
            warning = format_error(user.id, warning, outcome.errors[0])
        if chart_error is not None:
            warning = format_error(user.id, warning, chart_error)

    def summaries(group: tuple[_Currency, ...]) -> list[_Summary]:
        return [
            summarize(
                c.label,
                series[c.label],
                unit=_unit_text(c.unit),
                cached_age=outcome.cached_ages.get(c.label),
            )
            for c in group
            if c.label in series
        ]

    crypto = summaries(_CRYPTO) if detailed else None
    text = render(summaries(_FIAT), bank_rates, crypto, warning=warning)

    # Plain /change offers the detailed view as a button on the rates message itself.
    markup = None if detailed else _detailed_keyboard()
    if png is None:
        await message.reply_html(text, reply_markup=markup)
    elif _visible_length(text) <= _CAPTION_LIMIT:
        await message.reply_photo(photo=png, caption=text, parse_mode="HTML", reply_markup=markup)
    else:
        await message.reply_photo(photo=png)
        await message.reply_html(text, reply_markup=markup)
