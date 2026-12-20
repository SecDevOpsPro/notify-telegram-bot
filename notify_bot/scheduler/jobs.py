"""
Scheduled job definitions.

``daily_obligations_report`` is registered in ``run_bot.py`` via::

    job_queue.run_daily(daily_obligations_report, time=config.DAILY_REPORT_TIME)

Instead of running all users back-to-back (which causes 429s), it schedules
each user's report as a separate one-shot job staggered ``_USER_STAGGER``
seconds apart.  Each individual check also retries up to ``_RETRY_ATTEMPTS``
times with exponential backoff before giving up.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Type, cast
from urllib.parse import quote_plus

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from notify_bot import db, labels, metrics
from notify_bot.dates import EXPIRY_WARN_DAYS, days_until, expiry_warning
from notify_bot.db import ReportTarget
from notify_bot.egn import is_egn
from notify_bot.errors import format_error
from notify_bot.i18n import _, ngettext, resolve_language, use_language
from notify_bot.payment_buttons import build_fines_keyboard
from notify_bot.report_checks import PERSONAL_SCOPE, label, personal_checks, vehicle_checks
from notify_bot.services.bgtoll import (
    BgtollError,
    CloudflareBlockedError,
    check_vignette,
    format_validity_period,
)
from notify_bot.services.boleron import (
    BoleronError,
    BoleronVignetteInfo,
    check_fines,
    check_gtp,
    check_mtpl,
    check_vignette_boleron,
)
from notify_bot.services.mvr import (
    MVRApiError,
    Obligation,
    check_by_licence,
    check_by_plate,
    render_obligations,
)
from notify_bot.services.sofiatraffic import (
    CloudflareError as SofiaCloudflareError,
)
from notify_bot.services.sofiatraffic import (
    SofiaTrafficError,
    check_clamp,
    check_sticker,
)
from notify_bot.updates import MissingUpdateFieldError, require

#: Days, counted from the start of the expiry warning window, during which the
#: GTP section reminds EGN holders about a possible ID change.
EGN_CHANGE_NOTICE_DAYS = 5

#: Search keywords for inspection stations, broadest first: "technical inspection",
#: its everyday abbreviation, and the "annual technical inspections" many stations use
#: in their names. The first one drives the Google Maps link.
_GTP_STATIONS_KEYWORDS = ("технически преглед", "ГТП", "Годишни технически прегледи")

#: Google Maps search for inspection stations near the user.
_GTP_STATIONS_MAP_URL = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(
    _GTP_STATIONS_KEYWORDS[0]
)

_GTP_STATIONS_QUOTED = [f'"<code>{kw}</code>"' for kw in _GTP_STATIONS_KEYWORDS]


def _egn_change_notice() -> str:
    # The search terms stay Bulgarian in every language: station listings are in Bulgarian.
    link = f'<a href="{_GTP_STATIONS_MAP_URL}">' + _("Find stations on Google Maps") + "</a>"
    terms = _("{first} or {last}").format(
        first=", ".join(_GTP_STATIONS_QUOTED[:-1]), last=_GTP_STATIONS_QUOTED[-1]
    )
    return _(
        "ℹ️ If you changed to an EGN recently, book your inspection appointment early "
        "or visit any inspection station to check the car is ready for it: there may be "
        "paperwork to sort out before the inspection can be done. "
        "{maps_link} or search {search_terms}."
    ).format(maps_link=link, search_terms=terms)


def _egn_change_notice_due(national_id: str | None, valid_to: str | None) -> bool:
    """True for an EGN holder in the first :data:`EGN_CHANGE_NOTICE_DAYS` of the expiry window."""
    remaining = days_until(valid_to)
    return (
        is_egn(national_id)
        and remaining is not None
        and EXPIRY_WARN_DAYS - EGN_CHANGE_NOTICE_DAYS < remaining <= EXPIRY_WARN_DAYS
    )


#: Days left from which the GTP section explains the inspection data's update delay.
GTP_UPDATE_NOTICE_DAYS = 15

_RTA_CHECK_URL = "https://rta.government.bg/services/check-inspection/index.html"


def _gtp_update_notice() -> str:
    link = f'<a href="{_RTA_CHECK_URL}">' + _("RTA inspection check") + "</a>"
    return _(
        "ℹ️ If the inspection is already done, the data updates at the end of that day "
        "and shows here the next day. For the latest status, check the {rta_link}."
    ).format(rta_link=link)


def _gtp_update_notice_due(valid_to: str | None) -> bool:
    """True once the inspection has :data:`GTP_UPDATE_NOTICE_DAYS` or fewer days left."""
    remaining = days_until(valid_to)
    return remaining is not None and 0 <= remaining <= GTP_UPDATE_NOTICE_DAYS


logger = logging.getLogger(__name__)


def _status(icon: str, status: str) -> str:
    return _("{icon} Status: {status}").format(icon=icon, status=status)


def _type_line(type_label: str) -> str:
    return _("📋 Type: {type}").format(type=type_label)


# ── Tuning knobs ──────────────────────────────────────────────────────────────

#: Seconds between each user's report job (spreads API calls across time).
_USER_STAGGER: int = 420

#: Seconds to sleep between individual API calls within one user's report.
_INTER_CHECK_DELAY: float = 3.0

#: Maximum retry attempts for a single API call.
_RETRY_ATTEMPTS: int = 3

#: Base delay (seconds) for exponential backoff — doubles each attempt.
_RETRY_BASE_DELAY: float = 5.0

# ── Helpers ───────────────────────────────────────────────────────────────────


def _check_failed(uid: int, title: str, exc: Exception) -> str:
    """Section shown when a check errored — the report always lists every check.

    Its retry is a button under the report (see ``_retry_button``): a typed
    hint like "/plate CB1234AB" isn't enough, since tapping a command in a
    message sends it without its argument.
    """
    failed = _("⚠️ Check failed — tap its 🔁 button below to retry.")
    return format_error(uid, f"{title}\n{failed}", exc)


def _retry_button(label: str, command: str, plate: str | None = None) -> InlineKeyboardButton:
    """A "🔁 Retry" button that re-runs *command* (for *plate*) via the /help menu callback."""
    if plate:
        return InlineKeyboardButton(f"🔁 {label} {plate}", callback_data=f"cmd:{command}:{plate}")
    return InlineKeyboardButton(f"🔁 {label}", callback_data=f"cmd:{command}")


def _hidden_footer(user: ReportTarget, group: list[str | None]) -> list[str]:
    """The line naming the checks switched off for one message (*group*'s plates)."""
    disabled = user.get("disabled_checks", {})
    national_id = user.get("national_id")
    hidden: list[str] = []
    for key in group:
        if key is None:
            scope, checks = (
                PERSONAL_SCOPE,
                personal_checks(national_id, user.get("driving_licence")),
            )
        else:
            scope, checks = key, vehicle_checks(national_id)
        off = disabled.get(scope, set())
        hidden.extend(label(check) for check in checks if check in off)
    if not hidden:
        return []
    return [_("🔕 Hidden: {checks}. Change with /alerts").format(checks=", ".join(hidden))]


def _report_keyboard(
    fines: InlineKeyboardMarkup | None, retries: list[InlineKeyboardButton]
) -> InlineKeyboardMarkup | None:
    """The fines shortcuts, then the failed checks' retry buttons, two per row."""
    rows = [list(row) for row in fines.inline_keyboard] if fines else []
    rows.extend(retries[i : i + 2] for i in range(0, len(retries), 2))
    return InlineKeyboardMarkup(rows) if rows else None


# ── Retry helper ──────────────────────────────────────────────────────────────


async def _retry[T](
    coro_fn: Callable[..., Coroutine[Any, Any, T]],
    *args: Any,
    skip_on: tuple[Type[BaseException], ...] = (),
    **kwargs: Any,
) -> T:
    """
    Call ``coro_fn(*args, **kwargs)`` up to ``_RETRY_ATTEMPTS`` times.

    Exceptions listed in ``skip_on`` are re-raised immediately without retry
    (used for Cloudflare challenges that won't resolve with a retry).
    All other exceptions trigger an exponential backoff wait before the next
    attempt.  The final attempt re-raises whatever exception occurred.
    """
    last_exc: BaseException | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return await coro_fn(*args, **kwargs)
        except skip_on:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < _RETRY_ATTEMPTS - 1:
                delay = _RETRY_BASE_DELAY * (2**attempt)
                logger.debug(
                    "Retry %d/%d for %s in %.0fs — %s",
                    attempt + 1,
                    _RETRY_ATTEMPTS,
                    coro_fn.__name__,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
    # Only reachable if _RETRY_ATTEMPTS were configured as 0 — nothing was ever tried.
    raise last_exc or RuntimeError("_retry made no attempts")


# ── Per-user report ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Report:
    """One user's daily report: one message per entry, each with its own buttons.

    The first entry is the greeting with the personal checks (fines, licence)
    and the main vehicle's sections; each one after it is another vehicle's.
    ``keyboards[i]`` holds the fine shortcuts and retry buttons for
    ``entries[i]``'s checks, so a button sits under the section it acts on.
    """

    entries: tuple[str, ...]
    keyboards: tuple[InlineKeyboardMarkup | None, ...]

    @property
    def text(self) -> str:
        """The whole report as one string."""
        return "\n\n".join(self.entries)

    @property
    def buttons(self) -> list[InlineKeyboardButton]:
        """Every button across the report's messages, in order."""
        return [b for kb in self.keyboards if kb for row in kb.inline_keyboard for b in row]


async def _send_report(context: ContextTypes.DEFAULT_TYPE, chat_id: int, report: _Report) -> None:
    """Send *report* one entry per message, each with its own buttons."""
    for text, keyboard in zip(report.entries, report.keyboards, strict=True):
        await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard
        )


async def _build_report(user: ReportTarget) -> _Report | None:
    """Compose *user*'s report (see :func:`_compose_report`) in their language."""
    with use_language(resolve_language(user.get("language"))):
        return await _compose_report(user)


async def _compose_report(user: ReportTarget) -> _Report | None:
    """
    Run all obligation checks for one user and compose their report.

    Every check that applies to the user gets a section, whether it came back
    clean, with findings, or failed — except the MVR licence/plate, parking
    sticker and wheel clamp checks, which only appear when they find something
    or fail.
    Sections follow the order the checks run in: fines and the MVR licence
    details first, then for each vehicle (preferred first) its MVR plate
    details, inspection, MTPL, vignette, parking sticker and wheel clamp,
    under a header naming its plate.
    Checks the user opted out of with /alerts don't run; each message lists its
    own in a footer.  A vehicle left with no sections gets no message.
    Returns ``None`` when no section remains: no check applies, or those that
    do are all switched off or have nothing to show.
    """
    uid: int = user["user_id"]
    name: str = user.get("first_name") or _("there")
    national_id: str | None = user.get("national_id")
    licence: str | None = user.get("driving_licence")
    disabled = user.get("disabled_checks", {})
    personal_off = disabled.get(PERSONAL_SCOPE, set())

    sections: list[str] = []
    licence_units: list[Obligation] = []  # decide which /driver, /plate buttons the report gets
    plate_units: dict[str, list[Obligation]] = {}
    # One per failed check, by plate (None for the personal checks).
    retries: dict[str | None, list[InlineKeyboardButton]] = {}

    calls_made = False

    async def pause() -> None:
        """Space out API calls: sleep before every call but the first."""
        nonlocal calls_made
        if calls_made:
            await asyncio.sleep(_INTER_CHECK_DELAY)
        calls_made = True

    if national_id and licence and "fines" not in personal_off:
        try:
            await pause()
            fines = await _retry(check_fines, driver_licence_no=licence, egn=national_id)
            if fines.has_fines:
                sym = fines.currency_symbol
                fines_lines = [
                    _("🚔 <b>Traffic Fines:</b>"),
                    ngettext(
                        "❌ {n} fine — Total: {total}", "❌ {n} fines — Total: {total}", fines.count
                    ).format(n=fines.count, total=f"{fines.total:.2f} {sym}"),
                ]
                if fines.total_discount > 0:
                    fines_lines.append(
                        _("💸 With discount: {amount}").format(
                            amount=f"{fines.total_discount:.2f} {sym}"
                        )
                    )
                fines_section = "\n".join(fines_lines)
            else:
                fines_section = _("🚔 <b>Traffic Fines:</b>") + "\n" + _("✅ No fines.")
        except BoleronError as exc:
            logger.warning("Fines check failed for user %s: %s", uid, exc)
            fines_section = _check_failed(uid, _("🚔 <b>Traffic Fines:</b>"), exc)
            retries.setdefault(None, []).append(_retry_button(_("Retry fines"), "fines"))
        sections.append(fines_section)

    if national_id and licence and "licence" not in personal_off:
        try:
            await pause()
            units = await _retry(check_by_licence, national_id=national_id, licence_number=licence)
            if any(unit.has_obligations for unit in units):
                sections.append(
                    _("🪪 <b>By driving licence:</b>") + "\n" + render_obligations(units)
                )
            licence_units = units
        except MVRApiError as exc:
            logger.warning("Licence check failed for user %s: %s", uid, exc)
            sections.append(_check_failed(uid, _("🪪 <b>By driving licence:</b>"), exc))
            retries.setdefault(None, []).append(_retry_button(_("Retry driver"), "driver"))

    vehicle_starts: list[int] = []  # where each vehicle's sections begin
    for vehicle in user["vehicles"]:
        vehicle_starts.append(len(sections))
        plate = vehicle["plate"]
        talon = vehicle["talon_no"]
        vehicle_off = disabled.get(plate, set())

        if national_id and "plate" not in vehicle_off:
            plate_title = _("🚗 <b>By vehicle plate (MVR):</b>")
            try:
                await pause()
                units = await _retry(check_by_plate, national_id=national_id, plate_number=plate)
                if any(unit.has_obligations for unit in units):
                    sections.append(f"{plate_title}\n" + render_obligations(units))
                plate_units[plate] = units
            except MVRApiError as exc:
                logger.warning("Plate check failed for user %s (%s): %s", uid, plate, exc)
                sections.append(_check_failed(uid, plate_title, exc))
                retries.setdefault(plate, []).append(
                    _retry_button(_("Retry plate"), "plate", plate)
                )

        if "gtp" not in vehicle_off:
            gtp_title = _("🔧 <b>Technical Inspection:</b>")
            if not talon:
                missing = _("⚠️ Talon number missing — save it with /vehicles.")
                sections.append(f"{gtp_title}\n{missing}")
            else:
                try:
                    await pause()
                    gtp = await _retry(check_gtp, car_no=plate, talon_no=talon)
                    if gtp.found:
                        gtp_lines = [
                            gtp_title,
                            _("✅ Valid until: {date}").format(date=gtp.valid_to),
                        ]
                        if warning := expiry_warning(gtp.valid_to):
                            gtp_lines.append(warning)
                            if _egn_change_notice_due(national_id, gtp.valid_to):
                                gtp_lines.append(_egn_change_notice())
                            if _gtp_update_notice_due(gtp.valid_to):
                                gtp_lines.append(_gtp_update_notice())
                        sections.append("\n".join(gtp_lines))
                    else:
                        sections.append(f"{gtp_title}\n" + _("❌ No valid inspection found."))
                except BoleronError as exc:
                    logger.warning("GTP check failed for user %s (%s): %s", uid, plate, exc)
                    sections.append(_check_failed(uid, gtp_title, exc))
                    retries.setdefault(plate, []).append(
                        _retry_button(_("Retry GTP"), "gtp", plate)
                    )

        if "mtpl" not in vehicle_off:
            mtpl_title = _("🛡️ <b>Civil Liability / MTPL:</b>")
            try:
                await pause()
                mtpl = await _retry(check_mtpl, plate)
                status_icon = "✅" if mtpl.active else "❌"
                mtpl_lines = [
                    mtpl_title,
                    f"{status_icon} " + (_("Active") if mtpl.active else _("No active policy")),
                ]
                if mtpl.insurer:
                    mtpl_lines.append(f"🏢 {mtpl.insurer}")
                if mtpl.valid_to:
                    mtpl_lines.append(_("📅 Valid until: {date}").format(date=mtpl.valid_to))
                if warning := expiry_warning(mtpl.valid_to):
                    mtpl_lines.append(warning)
                sections.append("\n".join(mtpl_lines))
            except BoleronError as exc:
                logger.warning("MTPL check failed for user %s (%s): %s", uid, plate, exc)
                sections.append(_check_failed(uid, mtpl_title, exc))
                retries.setdefault(plate, []).append(_retry_button(_("Retry MTPL"), "mtpl", plate))

        if "vignette" not in vehicle_off:
            vignette_title = _("🛣️ <b>Vignette:</b>")
            try:
                await pause()
                vignette = await _retry(check_vignette, plate, skip_on=(CloudflareBlockedError,))
                if vignette.found:
                    status_icon = "✅" if vignette.is_valid else "❌"
                    status_label = _("Active") if vignette.is_valid else _("Inactive")
                    vignette_lines = [vignette_title, _status(status_icon, status_label)]
                    vignette_lines.extend(
                        format_validity_period(
                            vignette.validity_date_from, vignette.validity_date_to
                        )
                    )
                    if vignette.vignette_type:
                        vignette_lines.append(
                            _type_line(labels.vignette_type_label(vignette.vignette_type))
                        )
                    if warning := expiry_warning(vignette.validity_date_to):
                        vignette_lines.append(warning)
                    sections.append("\n".join(vignette_lines))
                else:
                    sections.append(f"{vignette_title}\n" + _("❌ No active vignette found."))
            except (CloudflareBlockedError, BgtollError) as exc:
                logger.debug(
                    "Vignette check failed for user %s (%s) — falling back to boleron", uid, exc
                )
                try:
                    bv: BoleronVignetteInfo = await _retry(check_vignette_boleron, plate)
                    if bv.found:
                        status_icon = "✅" if bv.active else "❌"
                        status_label = _("Active") if bv.active else _("Inactive")
                        bv_lines = [vignette_title, _status(status_icon, status_label)]
                        bv_lines.extend(format_validity_period(bv.valid_from, bv.valid_to))
                        if bv.validity_type:
                            bv_lines.append(
                                _type_line(labels.validity_type_label(bv.validity_type))
                            )
                        if bv.price:
                            bv_lines.append(_("💰 Price: {price}").format(price=bv.price))
                        if warning := expiry_warning(bv.valid_to):
                            bv_lines.append(warning)
                        sections.append("\n".join(bv_lines))
                    else:
                        sections.append(f"{vignette_title}\n" + _("❌ No active vignette found."))
                except BoleronError as exc:
                    logger.warning("Boleron vignette fallback failed for user %s: %s", uid, exc)
                    sections.append(_check_failed(uid, vignette_title, exc))
                    retries.setdefault(plate, []).append(
                        _retry_button(_("Retry vignette"), "vignette", plate)
                    )

        if "sticker" not in vehicle_off:
            sticker_title = _("🅿️ <b>Parking sticker:</b>")
            try:
                await pause()
                sticker = await _retry(check_sticker, plate, skip_on=(SofiaCloudflareError,))
                if sticker.found:
                    status_icon = "✅" if sticker.is_valid else "❌"
                    sticker_lines = [
                        sticker_title,
                        _status(status_icon, labels.sticker_status_label(sticker.status)),
                    ]
                    sticker_lines.extend(
                        format_validity_period(sticker.valid_from, sticker.valid_to)
                    )
                    if warning := expiry_warning(sticker.valid_to):
                        sticker_lines.append(warning)
                    sticker_lines.append(
                        _("📍 Zone: {zone}").format(zone=labels.zone_label(sticker.zone))
                    )
                    if sticker.sticker_type:
                        sticker_lines.append(
                            _type_line(labels.sticker_type_label(sticker.sticker_type))
                        )
                    sections.append("\n".join(sticker_lines))
            except (SofiaCloudflareError, SofiaTrafficError) as exc:
                logger.warning("Sticker check failed for user %s (%s): %s", uid, plate, exc)
                sections.append(_check_failed(uid, sticker_title, exc))
                retries.setdefault(plate, []).append(
                    _retry_button(_("Retry sticker"), "sticker", plate)
                )

        if "clamp" not in vehicle_off:
            clamp_title = _("🔒 <b>Wheel clamp:</b>")
            try:
                await pause()
                clamp = await _retry(check_clamp, plate, skip_on=(SofiaCloudflareError,))
                if clamp.found and clamp.clamped:
                    clamp_lines = [clamp_title, _("❌ Vehicle <b>IS wheel-clamped!</b>")]
                    if clamp.clamped_at:
                        clamp_lines.append(_("🕐 Clamped at: {time}").format(time=clamp.clamped_at))
                    if clamp.location:
                        clamp_lines.append(
                            _("📍 Location: {location}").format(location=clamp.location)
                        )
                    sections.append("\n".join(clamp_lines))
            except (SofiaCloudflareError, SofiaTrafficError) as exc:
                logger.warning("Clamp check failed for user %s (%s): %s", uid, plate, exc)
                sections.append(_check_failed(uid, clamp_title, exc))
                retries.setdefault(plate, []).append(
                    _retry_button(_("Retry clamp"), "clamp", plate)
                )

        # One header per vehicle instead of the plate in every section title.
        if len(sections) > vehicle_starts[-1]:
            sections.insert(vehicle_starts[-1], _("🚗 <b>Plate: {plate}</b>").format(plate=plate))

    if not sections:
        return None

    # One message for the personal checks + the main vehicle, then one per other
    # vehicle; each gets the buttons for its own checks.
    plates: list[str | None] = [v["plate"] for v in user["vehicles"]]
    groups = [[None, *plates[:1]], *([p] for p in plates[1:])]
    bounds = [0, *vehicle_starts[1:], len(sections)]
    entries: list[str] = []
    keyboards: list[InlineKeyboardMarkup | None] = []
    for group, (a, b) in zip(groups, zip(bounds, bounds[1:], strict=False), strict=True):
        # Opt-outs can leave a vehicle with nothing to say, and Telegram rejects
        # an empty message.  Its buttons only ever accompany a section, so none are lost.
        if a == b:
            continue
        entries.append("\n\n".join([*sections[a:b], *_hidden_footer(user, group)]))
        keyboards.append(
            _report_keyboard(
                build_fines_keyboard(
                    licence=licence_units if None in group else [],
                    plates={p: plate_units[p] for p in group if p in plate_units},
                ),
                [b for key in group for b in retries.get(key, [])],
            )
        )
    greeting = _("☀️ Good morning, {name}!").format(name=name)
    entries[0] = f"{greeting}\n\n{entries[0]}"
    return _Report(entries=tuple(entries), keyboards=tuple(keyboards))


async def _send_user_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    One-shot job: build and send the daily report for a single user.

    ``context.job.data`` must be the :class:`~notify_bot.db.ReportTarget` that
    ``daily_obligations_report`` scheduled the job with.
    """
    user = cast(ReportTarget, require(context.job, "job").data)
    uid: int = user["user_id"]
    try:
        report = await _build_report(user)
    except Exception:
        metrics.DAILY_REPORTS.labels("failed").inc()
        raise
    if report is None:
        metrics.DAILY_REPORTS.labels("empty").inc()
        return
    try:
        await _send_report(context, uid, report)
        metrics.DAILY_REPORTS.labels("sent").inc()
        logger.debug("Daily report sent to user %s", uid)
    except Exception as exc:
        metrics.DAILY_REPORTS.labels("failed").inc()
        logger.warning("Could not deliver daily report to user %s: %s", uid, exc)


async def send_user_report_now(context: ContextTypes.DEFAULT_TYPE, user: ReportTarget) -> bool:
    """
    Build and immediately send one user's report, bypassing the job queue.

    Public counterpart to ``_send_user_report`` for callers that need the
    result synchronously — currently the admin ``/brief`` command — and
    need to know whether a report was actually sent, since an empty result
    is silent by design (see ``_build_report``).

    Returns ``True`` if a report was sent, ``False`` if there was nothing
    to report.
    """
    report = await _build_report(user)
    if report is None:
        return False
    await _send_report(context, user["user_id"], report)
    return True


# ── Dispatcher ────────────────────────────────────────────────────────────────


async def daily_obligations_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Daily trigger: schedule one report job per user, staggered by ``_USER_STAGGER`` seconds.

    Spreading users across time avoids hitting rate limits on the MVR and
    sofiatraffic.bg APIs when many users are checked simultaneously.
    """
    # Not require(): PTB types this property with a free TypeVar (JobQueue[ST]) that
    # a generic helper can't unify.
    job_queue = context.job_queue
    if job_queue is None:
        raise MissingUpdateFieldError("context has no job_queue")
    users = await db.get_all_approved_with_profiles()
    metrics.DAILY_REPORT_LAST_RUN.set_to_current_time()
    metrics.DAILY_REPORT_USERS.set(len(users))
    logger.info("Daily report: scheduling %d user report(s), %ds apart", len(users), _USER_STAGGER)

    for i, user in enumerate(users):
        job_queue.run_once(
            _send_user_report,
            when=i
            * random.randint(
                240, _USER_STAGGER
            ),  # int seconds from now; 0 = immediate, 60 = in 60s, …
            data=user,
            name=f"report_user_{user['user_id']}",
        )
