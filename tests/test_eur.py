"""Tests for /change (notify_bot/handlers/eur.py)."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from notify_bot import config
from notify_bot.handlers import eur
from notify_bot.handlers.eur import chart_config, render, summarize
from notify_bot.services.cambiocuba import BankRate, CambioCubaError, DayStats, RateHistory
from notify_bot.services.quickchart import QuickChartError

_TODAY = date(2026, 12, 19)


def _day(offset: int, median: float, *, offers: int = 100, buy=None, sell=None, bids=50, asks=50):
    return DayStats(
        day=_TODAY - timedelta(days=offset),
        median=median,
        low=median - 20,
        high=median + 20,
        offers=offers,
        buy_offers=bids,
        sell_offers=asks,
        buy_median=buy,
        sell_median=sell,
    )


def _series(*medians: float, **today) -> list[DayStats]:
    """Daily stats ending today; keyword arguments override today's entry."""
    days = [_day(len(medians) - 1 - i, m) for i, m in enumerate(medians)]
    days[-1] = _day(0, medians[-1], **today)
    return days


def test_summary_changes_against_yesterday_and_a_month_ago():
    days = [_day(30, 900)] + _series(950, 970, buy=965, sell=975)
    s = summarize("USD", days)

    assert (s.rate, s.smoothed) == (970, False)
    assert s.change_1d == pytest.approx(2.105, abs=0.01)
    assert s.change_30d == pytest.approx(7.78, abs=0.01)
    assert (s.buy, s.sell) == (965, 975)


def test_summary_smooths_thin_days_with_an_ema():
    days = _series(620, 630, 640, 700, offers=1)
    s = summarize("CAD", days)

    assert s.smoothed
    assert 620 < s.rate < 700  # pulled toward the history, not the lone offer
    assert s.change_1d is None and s.change_30d is None


def test_summary_ema_ignores_days_older_than_its_window():
    days = [_day(40, 10_000)] + _series(620, 620, offers=1)
    assert summarize("CAD", days).rate == pytest.approx(620)


def _block(text: str, title: str) -> list[str]:
    """The lines of the message block that starts with *title*."""
    for block in text.split("\n\n"):
        lines = block.split("\n")
        if lines[0] == title:
            return lines
    raise AssertionError(f"no block titled {title!r} in:\n{text}")


def test_render_main_currency_one_fact_per_line():
    days = [_day(30, 900)] + _series(950, 970, buy=965, sell=974.5, bids=90, asks=99)
    text = render([summarize("USD", days)], {})

    assert _block(text, "<b>USD</b>") == [
        "<b>USD</b>",
        "Rate: <code>970</code> CUP",
        "1 day: ▲ 2.1%",
        "30 days: ▲ 7.8%",
        "Buyers pay: 965 (90 offers)",
        "Sellers ask: 974.5 (99 offers)",
    ]
    assert "Few offers" not in text


def test_render_crypto_in_its_own_section_with_its_unit():
    usd = summarize("USD", _series(970, 970))
    usdt = summarize("USDT", _series(1160, 1150), unit="CUP per USDT")
    btc = summarize("BTC", _series(860, 861, offers=3), unit="CUP per USD paid in BTC")
    text = render([usd], {}, [usdt, btc])

    blocks = text.split("\n\n")
    assert text.index("<b>USD</b>") < text.index("🪙 <b>Crypto</b>") < text.index("<b>USDT</b>")
    assert _block(text, "<b>USDT</b>") == [
        "<b>USDT</b>",
        "Rate: <code>1150</code> CUP per USDT",
        "1 day: ▼ 0.9%",
        "30 days: —",
        "Offers: 100",
    ]
    assert blocks[-2].endswith("BTC: ~<code>860.06</code> CUP per USD paid in BTC · 3 offers")
    assert "/change detailed" not in text


def test_render_plain_view_has_no_crypto_section():
    text = render([summarize("USD", _series(970, 970))], {})
    assert "Crypto" not in text
    assert text.endswith("<i>Source: cambiocuba.money</i>")


def test_render_skips_the_side_with_no_offers():
    text = render([summarize("USD", _series(970, 970, buy=965, sell=None))], {})
    assert "Buyers pay: 965 (50 offers)" in text
    assert "Sellers ask" not in text


def test_render_smoothed_currencies_keep_tilde_outside_the_copyable_value():
    text = render([summarize("CLA", _series(930, 930, offers=1))], {})
    assert _block(text, "<b>Few offers today</b> (30-day average)") == [
        "<b>Few offers today</b> (30-day average)",
        "CLA: ~<code>930</code> CUP · 1 offer",
    ]


@pytest.mark.parametrize(
    ("bids", "asks", "note"),
    [
        (130, 100, "📈 More buyers than sellers"),
        (100, 130, "📉 More sellers than buyers"),
        (110, 100, None),
    ],
)
def test_render_pressure_note(bids, asks, note):
    days = _series(1010, 1010, buy=1005, sell=1015, bids=bids, asks=asks)
    lines = _block(render([summarize("EUR", days)], {}), "<b>EUR</b>")
    if note:
        assert lines[-1] == note
    else:
        assert lines[-1] == f"Sellers ask: 1015 ({asks} offers)"


def test_render_cadeca_uses_the_newest_cadeca_rate():
    banks = {
        "USD": [
            BankRate("BPA", _TODAY, 903.56, 940.44),
            BankRate("CADECA", _TODAY, 967, 985),
            BankRate("CADECA", _TODAY - timedelta(days=21), 975, 1010),
        ],
        "EUR": [BankRate("CADECA", _TODAY, 1007, 1017)],
    }
    text = render([summarize("USD", _series(970, 970))], banks)
    assert _block(text, "🏦 <b>CADECA</b> · 19 Dec") == [
        "🏦 <b>CADECA</b> · 19 Dec",
        "USD: buys 967 · sells 985",
        "EUR: buys 1007 · sells 1017",
    ]


def test_chart_config_spans_the_period_with_gaps_for_missing_days():
    config = chart_config({"USD": [_day(1, 960), _day(0, 970)]})
    labels = config["data"]["labels"]
    data = config["data"]["datasets"][0]["data"]

    assert len(labels) == eur._CHART_DAYS
    assert labels[-1] == "19 Dec"
    assert data[-2:] == [960, 970]
    assert data[0] is None
    assert config["options"]["scales"]["yAxes"][0]["ticks"]["beginAtZero"] is False


def _update():
    update = MagicMock()
    update.effective_user.id = 42
    update.message.reply_html = AsyncMock()
    update.message.reply_text = AsyncMock()
    update.message.reply_photo = AsyncMock()
    return update


def _context(*args: str):
    context = MagicMock()
    context.args = list(args)
    return context


def _history(days, *, cached_minutes=None):
    """A RateHistory; with *cached_minutes*, served from the cache after a failed refresh."""
    if cached_minutes is None:
        return RateHistory(days=days, fetched_at=datetime.now(UTC))
    return RateHistory(
        days=days,
        fetched_at=datetime.now(UTC) - timedelta(minutes=cached_minutes),
        error=CambioCubaError("CambioCuba returned HTTP 503"),
    )


def _patches(*, stats=None, banks=None, chart=None, fetched=None):
    """Patch every outside call /change makes; *fetched* maps codes to last_fetched()."""
    stats = stats if stats is not None else AsyncMock(return_value=_history(_series(970, 970)))
    fetched = fetched or {}
    stack = ExitStack()
    stack.enter_context(patch.object(eur, "get_daily_stats", new=stats))
    stack.enter_context(
        patch.object(eur, "get_bank_rates", new=banks or AsyncMock(return_value=[]))
    )
    stack.enter_context(
        patch.object(eur, "render_chart", new=chart or AsyncMock(return_value=b"png"))
    )
    stack.enter_context(patch.object(eur, "last_fetched", new=fetched.get))
    return stack


async def test_command_sends_chart_with_text_caption():
    update = _update()
    patches = _patches()
    with patches:
        await eur.eur_command(update, _context())

    update.message.reply_photo.assert_awaited_once()
    kwargs = update.message.reply_photo.await_args.kwargs
    assert kwargs["photo"] == b"png"
    assert "Rate: <code>970</code> CUP" in kwargs["caption"]
    assert kwargs["parse_mode"] == "HTML"
    update.message.reply_html.assert_not_awaited()


def _button_data(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


async def test_plain_command_offers_the_detailed_view_as_a_button():
    update = _update()
    patches = _patches()
    with patches:
        await eur.eur_command(update, _context())

    markup = update.message.reply_photo.await_args.kwargs["reply_markup"]
    assert _button_data(markup) == ["cmd:change:detailed"]


async def test_command_falls_back_to_text_when_chart_fails():
    update = _update()
    patches = _patches(chart=AsyncMock(side_effect=QuickChartError("down")))
    with patches:
        await eur.eur_command(update, _context())

    update.message.reply_photo.assert_not_awaited()
    sent = update.message.reply_html.await_args
    assert "Rate: <code>970</code> CUP" in sent.args[0]
    assert _button_data(sent.kwargs["reply_markup"]) == ["cmd:change:detailed"]
    # Every user is told the chart is missing — but not the details.
    assert _warning_lines(sent.args[0]) == [
        "⚠️ Chart not available.",
    ]
    assert "🛠" not in sent.args[0]


async def test_debug_users_also_get_the_chart_error_detail():
    update = _update()
    chart = AsyncMock(side_effect=QuickChartError("QuickChart returned HTTP 500"))
    with _patches(chart=chart), patch.object(config, "is_debug_user", return_value=True):
        await eur.eur_command(update, _context())

    text = update.message.reply_html.await_args.args[0]
    assert _warning_lines(text)[0] == "⚠️ Chart not available."
    assert "🛠 <code>QuickChartError: QuickChart returned HTTP 500</code>" in text


async def test_chart_failure_joins_an_existing_cambiocuba_warning():
    update = _update()
    banks = AsyncMock(side_effect=CambioCubaError("down"))
    with _patches(banks=banks, chart=AsyncMock(side_effect=QuickChartError("down"))):
        await eur.eur_command(update, _context())

    assert _warning_lines(update.message.reply_html.await_args.args[0]) == [
        "⚠️ Some CambioCuba requests failed.",
        "Not loaded: CADECA (not cached)",
        "Chart not available.",
    ]


async def test_command_reports_currencies_that_returned_no_data():
    async def stats(code):
        return _history([] if code == "CLA" else _series(970, 970))

    update = _update()
    with _patches(stats=AsyncMock(side_effect=stats)):
        await eur.eur_command(update, _context())

    caption = update.message.reply_photo.await_args.kwargs["caption"]
    assert _warning_lines(caption) == [
        "⚠️ CambioCuba returned no data for some currencies.",
        "No data returned: CLA",
    ]
    assert "CLA:" not in caption


async def test_command_skips_failed_sections():
    async def stats(code):
        if code == "USD":
            raise CambioCubaError("down")
        return _history(_series(1010, 1010))

    update = _update()
    patches = _patches(
        stats=AsyncMock(side_effect=stats), banks=AsyncMock(side_effect=CambioCubaError("x"))
    )
    with patches:
        await eur.eur_command(update, _context())

    caption = update.message.reply_photo.await_args.kwargs["caption"]
    assert "<b>USD</b>" not in caption
    assert "<b>EUR</b>\nRate: <code>1010</code> CUP" in caption
    assert "🏦" not in caption
    assert _warning_lines(caption) == [
        "⚠️ Some CambioCuba requests failed.",
        "Not loaded: USD (no cached data)",
        "Not loaded: CADECA (not cached)",
    ]


def _warning_lines(text: str) -> list[str]:
    """The lines of the warning block (second block, after the title), or [] if none."""
    block = text.split("\n\n")[1]
    return block.split("\n") if block.startswith("⚠️") else []


async def test_command_reports_no_cached_data_when_nothing_loads():
    update = _update()
    with _patches(stats=AsyncMock(side_effect=CambioCubaError("down"))):
        await eur.eur_command(update, _context())

    update.message.reply_photo.assert_not_awaited()
    assert update.message.reply_html.await_args.args[0] == (
        "⚠️ Couldn't reach CambioCuba and there is no cached data. Please try again later."
    )


async def test_command_reports_cache_too_old_when_nothing_loads():
    update = _update()
    last = datetime.now(UTC) - timedelta(hours=26, minutes=5)
    patches = _patches(
        stats=AsyncMock(side_effect=CambioCubaError("down")),
        fetched={"USD": last, "ECU": last - timedelta(hours=1)},
    )
    with patches:
        await eur.eur_command(update, _context())

    assert update.message.reply_html.await_args.args[0] == (
        "⚠️ Couldn't reach CambioCuba, and the cached data is too old to show "
        "(last updated 26 h ago). Please try again later."
    )


async def test_command_shows_cached_data_and_says_so():
    async def stats(code):
        if code in ("USD", "ECU"):
            return _history(_series(970, 970), cached_minutes=25)
        if code == "CAD":
            return _history(_series(620, 620, offers=2), cached_minutes=40)
        raise CambioCubaError("down")

    update = _update()
    banks = AsyncMock(side_effect=CambioCubaError("down"))
    yesterday = datetime.now(UTC) - timedelta(hours=30)
    with _patches(stats=AsyncMock(side_effect=stats), banks=banks, fetched={"MXN": yesterday}):
        await eur.eur_command(update, _context())

    caption = update.message.reply_photo.await_args.kwargs["caption"]
    assert _warning_lines(caption) == [
        "⚠️ Couldn't reach CambioCuba.",
        "Cached data from 25 min ago: USD, EUR",
        "Cached data from 40 min ago: CAD",
        "Not shown (cached data over 24 h old): MXN",
        "Not loaded: CLA (no cached data)",
        "Not loaded: CADECA (not cached)",
    ]
    assert "<b>USD</b> (cached 25 min ago)\nRate: <code>970</code> CUP" in caption
    assert "CAD: ~<code>620</code> CUP · 2 offers (cached)" in caption
    assert "MXN:" not in caption


async def test_command_has_no_warning_when_everything_loads():
    update = _update()
    with _patches():
        await eur.eur_command(update, _context())

    caption = update.message.reply_photo.await_args.kwargs["caption"]
    assert _warning_lines(caption) == []
    assert "cached" not in caption


async def test_debug_users_get_the_error_detail_under_the_warning():
    update = _update()
    with (
        _patches(banks=AsyncMock(side_effect=CambioCubaError("bank rates down"))),
        patch.object(eur, "format_error", wraps=eur.format_error) as format_error,
    ):
        await eur.eur_command(update, _context())

    base, error = format_error.call_args.args[1:]
    assert base.startswith("⚠️ Some CambioCuba requests failed.")
    assert str(error) == "bank rates down"


async def test_plain_command_does_not_fetch_crypto():
    stats = AsyncMock(return_value=_history(_series(970, 970)))
    patches = _patches(stats=stats)
    with patches:
        await eur.eur_command(_update(), _context())

    fetched = {call.args[0] for call in stats.await_args_list}
    assert fetched == {"USD", "ECU", "CAD", "MXN", "CLA"}


async def test_detailed_command_adds_crypto_section():
    stats = AsyncMock(return_value=_history(_series(970, 970)))
    update = _update()
    patches = _patches(stats=stats)
    with patches:
        await eur.eur_command(update, _context("Detailed"))

    fetched = {call.args[0] for call in stats.await_args_list}
    assert {"USDT_TRC20", "BTC", "TRX"} <= fetched
    caption = update.message.reply_photo.await_args.kwargs["caption"]
    assert "🪙 <b>Crypto</b>" in caption
    assert "Rate: <code>970</code> CUP per USDT" in caption
    assert update.message.reply_photo.await_args.kwargs["reply_markup"] is None


async def test_unknown_argument_shows_usage():
    update = _update()
    stats = AsyncMock()
    patches = _patches(stats=stats)
    with patches:
        await eur.eur_command(update, _context("crypto"))

    stats.assert_not_awaited()
    assert "/change detailed" in update.message.reply_text.await_args.args[0]
