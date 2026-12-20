"""
Obligation check handlers.

/driver   — check by driving licence (uses stored national_id + driving_licence)
/plate    — check by vehicle plate   (uses stored national_id + a plate)
/vignette — check e-vignette for vehicle plate
/sticker  — check Sofia parking sticker
/clamp    — check Sofia wheel-clamp status

All commands require admin approval.  Plate-based commands take an optional
plate argument; without one they use the user's main (preferred) vehicle —
see ``_pick_vehicle``.
"""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from notify_bot import config, db, labels
from notify_bot.dates import expiry_warning
from notify_bot.errors import format_error
from notify_bot.formatting import align_fields
from notify_bot.handlers.enroll import PLATE_RE
from notify_bot.i18n import _, ngettext
from notify_bot.middlewares import require_approved
from notify_bot.payment_buttons import build_copy_keyboard
from notify_bot.services.bgtoll import (
    BgtollError,
    CloudflareBlockedError,
    check_vignette,
    format_validity_period,
)
from notify_bot.services.boleron import (
    BoleronError,
    BoleronNotFoundError,
    VehicleData,
    check_fines,
    check_gtp,
    check_mtpl,
    check_vehicle_data,
    check_vignette_boleron,
)
from notify_bot.services.mvr import (
    MVRApiError,
    Obligation,
    check_by_licence,
    check_by_plate,
    render_fine_messages,
)
from notify_bot.services.sofiatraffic import (
    CloudflareError as SofiaCloudflareError,
)
from notify_bot.services.sofiatraffic import (
    SofiaTrafficError,
    check_clamp,
    check_sticker,
)
from notify_bot.updates import require

logger = logging.getLogger(__name__)


async def _reply_check_failed(
    message: Message, uid: int, title: str, exc: Exception, footer: str = ""
) -> None:
    """Report a failed check — terse for regular users, with exception detail for debug users."""
    await message.reply_html(
        format_error(
            uid, f"{title}\n\n" + _("⚠️ Check failed — please try again later.") + footer, exc
        )
    )


def _check_manually(url: str, label: str) -> str:
    """A "check it yourself" link line, for when an automated check failed."""
    link = f'<a href="{url}">{label}</a>'
    return "\n" + _("Check manually: {link}").format(link=link)


def _sofia_manual_link() -> str:
    return _check_manually("https://www.sofiatraffic.bg/en/parking", "sofiatraffic.bg/parking")


def _no_plate(command: str) -> str:
    return _(
        "⚠️ <b>No plate found.</b>\n\n"
        "Use <code>/{command} CB1234AB</code> or save your plate with /enroll."
    ).format(command=command)


def _status(icon: str, status: str) -> str:
    return _("{icon} Status: {status}").format(icon=icon, status=status)


def _active(active: bool) -> str:
    return _("Active") if active else _("Inactive")


def _type_line(type_label: str) -> str:
    return _("📋 Type: {type}").format(type=type_label)


def _debug_note(uid: int, note: str) -> str:
    """Extra diagnostic line appended to a reply, shown only to debug users."""
    if not config.is_debug_user(uid):
        return ""
    return f"\n\n🛠 <code>{html.escape(note)}</code>"


async def _rejected_plate_arg(message: Message, args: list[str] | None) -> bool:
    """Reply and return True when a plate argument isn't a valid plate.

    Plates end up in HTML replies, so anything else must not get that far.
    """
    if not args or PLATE_RE.match(db.normalize_plate(args[0])):
        return False
    await message.reply_text(_("❌ Invalid plate format (e.g. CB1234AB)."))
    return True


async def _pick_vehicle(
    uid: int, args: list[str] | None, command: str
) -> tuple[str | None, db.VehicleRow | None, InlineKeyboardMarkup | None]:
    """Resolve which vehicle a plate command checks.

    A plate argument wins; it's paired with the user's saved vehicle of that
    plate, if any (for its talon).  Otherwise the preferred vehicle is used,
    and the returned keyboard has a button per other vehicle that re-runs
    *command* for it (a ``cmd:<command>:<plate>`` menu callback).  Returns
    ``(plate, vehicle, others)``; plate is None when there's no argument and
    no saved vehicle.
    """
    vehicles = await db.list_vehicles(uid)
    if args:
        plate = db.normalize_plate(args[0])
        return plate, next((v for v in vehicles if v["plate"] == plate), None), None
    if not vehicles:
        return None, None, None
    preferred, others = vehicles[0], vehicles[1:]
    buttons = [
        InlineKeyboardButton(
            _("🚘 Lookup {plate}").format(plate=v["plate"]),
            callback_data=f"cmd:{command}:{v['plate']}",
        )
        for v in others
    ]
    keyboard = (
        InlineKeyboardMarkup([buttons[i : i + 2] for i in range(0, len(buttons), 2)])
        if buttons
        else None
    )
    return preferred["plate"], preferred, keyboard


async def _reply_with_obligations(message: Message, units: list[Obligation]) -> None:
    """Send an obligations check: one message per payable fine, each with its copy buttons."""
    for part in render_fine_messages(units):
        await message.reply_html(part.text, reply_markup=build_copy_keyboard(part.payment))


# ── /driver ───────────────────────────────────────────────────────────────────


@require_approved
async def driver_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check traffic/document obligations by driving licence number."""
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id
    profile = await db.get_profile(uid)
    national_id = profile.get("national_id") if profile else None
    licence = profile.get("driving_licence") if profile else None

    if not national_id or not licence:
        await message.reply_html(
            _(
                "⚠️ <b>Missing data.</b>\n\n"
                "Use /enroll to save your National ID and Driving Licence number first."
            )
        )
        return

    await message.reply_text(_("🔍 Checking obligations by driving licence…"))

    try:
        units = await check_by_licence(national_id=national_id, licence_number=licence)
    except MVRApiError as exc:
        logger.exception("MVR API error for user %s", uid)
        await _reply_check_failed(message, uid, _("🪪 <b>Obligations by driving licence</b>"), exc)
        return

    await _reply_with_obligations(message, units)


# ── /vignette ─────────────────────────────────────────────────────────────────


@require_approved
async def vignette_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check road e-vignette status via bgtoll.bg.

    Usage: /vignette          — uses your main vehicle
           /vignette CB1234AB — check an ad-hoc plate
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id

    if await _rejected_plate_arg(message, context.args):
        return
    plate, _vehicle, others = await _pick_vehicle(uid, context.args, "vignette")

    if not plate:
        await message.reply_html(_no_plate("vignette"))
        return

    await message.reply_text(
        _("🔍 Checking vignette for {plate}…").format(plate=plate), reply_markup=others
    )

    vignette_title = _("🛣️ <b>Vignette for {plate}</b>").format(plate=plate)
    try:
        info = await check_vignette(plate)
    except (CloudflareBlockedError, BgtollError) as exc:
        logger.debug("bgtoll failed for user %s (%s) — trying boleron fallback", uid, exc)
        try:
            bv = await check_vignette_boleron(plate)
        except BoleronError as boleron_exc:
            logger.warning(
                "Boleron vignette fallback also failed for user %s: %s", uid, boleron_exc
            )
            await _reply_check_failed(
                message,
                uid,
                vignette_title,
                boleron_exc,
                _check_manually("https://check.bgtoll.bg/", "check.bgtoll.bg")
                + _debug_note(uid, f"bgtoll.bg failed first: {type(exc).__name__}: {exc}"),
            )
            return
        fallback_note = _debug_note(
            uid, f"Via boleron.bg — bgtoll.bg failed: {type(exc).__name__}: {exc}"
        )
        if not bv.found:
            await message.reply_html(
                vignette_title + "\n\n" + _("❌ No active vignette found.") + fallback_note
            )
            return
        status_icon = "✅" if bv.active else "❌"
        status_label = _active(bv.active)
        lines = [vignette_title, _status(status_icon, status_label)]
        lines.extend(format_validity_period(bv.valid_from, bv.valid_to))
        if bv.validity_type:
            lines.append(_type_line(labels.validity_type_label(bv.validity_type)))
        if bv.price:
            lines.append(_("💰 Price: {price}").format(price=bv.price))
        if warning := expiry_warning(bv.valid_to):
            lines.append(warning)
        await message.reply_html("\n".join(lines) + fallback_note)
        return

    if not info.found:
        await message.reply_html(vignette_title + "\n\n" + _("❌ No active vignette found."))
        return

    status_icon = "✅" if info.is_valid else "❌"
    status_label = _active(info.is_valid)
    lines = [vignette_title, _status(status_icon, status_label)]
    lines.extend(format_validity_period(info.validity_date_from, info.validity_date_to))
    if info.vignette_type:
        lines.append(_type_line(labels.vignette_type_label(info.vignette_type)))
    if info.emission_classes:
        emission = labels.emission_classes_label(info.emission_classes)
        lines.append(_("🌿 Emission class: {classes}").format(classes=emission))
    if warning := expiry_warning(info.validity_date_to):
        lines.append(warning)

    await message.reply_html("\n".join(lines))


# ── /sticker ──────────────────────────────────────────────────────────────────


@require_approved
async def sticker_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check Sofia parking e-vignette sticker via sofiatraffic.bg.

    Usage: /sticker          — uses your main vehicle
           /sticker CB1234AB — check an ad-hoc plate
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id

    if await _rejected_plate_arg(message, context.args):
        return
    plate, _vehicle, others = await _pick_vehicle(uid, context.args, "sticker")

    if not plate:
        await message.reply_html(_no_plate("sticker"))
        return

    await message.reply_text(
        _("🔍 Checking parking sticker for {plate}…").format(plate=plate), reply_markup=others
    )

    title = _("🅿️ <b>Parking sticker for {plate}</b>").format(plate=plate)
    try:
        info = await check_sticker(plate)
    except (SofiaCloudflareError, SofiaTrafficError) as exc:
        logger.warning("Sofia Traffic sticker check failed for user %s: %s", uid, exc)
        await _reply_check_failed(message, uid, title, exc, _sofia_manual_link())
        return

    if not info.found:
        await message.reply_html(title + "\n\n" + _("✅ No active parking sticker found."))
        return

    status_icon = "✅" if info.is_valid else "❌"
    lines = [
        title,
        _status(status_icon, labels.sticker_status_label(info.status)),
    ]
    lines.extend(format_validity_period(info.valid_from, info.valid_to))
    if warning := expiry_warning(info.valid_to):
        lines.append(warning)
    lines.append(_("📍 Zone: {zone}").format(zone=labels.zone_label(info.zone)))
    if info.sticker_type:
        lines.append(_type_line(labels.sticker_type_label(info.sticker_type)))

    await message.reply_html("\n".join(lines))


# ── /clamp ────────────────────────────────────────────────────────────────────


@require_approved
async def clamp_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check whether a vehicle is wheel-clamped in Sofia via sofiatraffic.bg.

    Usage: /clamp          — uses your main vehicle
           /clamp CB1234AB — check an ad-hoc plate
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id

    if await _rejected_plate_arg(message, context.args):
        return
    plate, _vehicle, others = await _pick_vehicle(uid, context.args, "clamp")

    if not plate:
        await message.reply_html(_no_plate("clamp"))
        return

    await message.reply_text(
        _("🔍 Checking wheel-clamp status for {plate}…").format(plate=plate), reply_markup=others
    )

    try:
        info = await check_clamp(plate)
    except (SofiaCloudflareError, SofiaTrafficError) as exc:
        logger.warning("Sofia Traffic clamp check failed for user %s: %s", uid, exc)
        await _reply_check_failed(
            message,
            uid,
            _("🔒 <b>Wheel clamp for {plate}</b>").format(plate=plate),
            exc,
            _sofia_manual_link(),
        )
        return

    if not info.found or not info.clamped:
        await message.reply_html(
            _("🔓 <b>Wheel clamp for {plate}</b>").format(plate=plate)
            + "\n\n"
            + _("✅ Vehicle is <b>not</b> wheel-clamped.")
        )
        return

    lines = [
        _("🔒 <b>Wheel clamp for {plate}</b>").format(plate=plate),
        _("❌ Vehicle <b>IS wheel-clamped!</b>"),
    ]
    if info.clamped_at:
        lines.append(_("🕐 Clamped at: {time}").format(time=info.clamped_at))
    if info.location:
        lines.append(_("📍 Location: {location}").format(location=info.location))
    if info.release_instructions:
        lines.append(f"ℹ️ {info.release_instructions}")
    lines.append('\n<a href="https://www.sofiatraffic.bg/en/parking">sofiatraffic.bg/parking</a>')

    await message.reply_html("\n".join(lines))


@require_approved
async def plate_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check traffic/document obligations by vehicle plate number.

    Usage: /plate          — uses your main vehicle
           /plate CB1234AB — check another plate
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id
    profile = await db.get_profile(uid)
    national_id = profile.get("national_id") if profile else None
    if await _rejected_plate_arg(message, context.args):
        return
    plate, _vehicle, others = await _pick_vehicle(uid, context.args, "plate")

    if not national_id or not plate:
        await message.reply_html(
            _(
                "⚠️ <b>Missing data.</b>\n\n"
                "Use /enroll to save your National ID and Vehicle Plate first."
            )
        )
        return

    await message.reply_text(
        _("🔍 Checking obligations by vehicle plate {plate}…").format(plate=plate),
        reply_markup=others,
    )

    try:
        units = await check_by_plate(national_id=national_id, plate_number=plate)
    except MVRApiError as exc:
        logger.exception("MVR API error for user %s", uid)
        await _reply_check_failed(
            message,
            uid,
            _("🚗 <b>Obligations by vehicle plate {plate}</b>").format(plate=plate),
            exc,
        )
        return

    await _reply_with_obligations(message, units)


# ── /gtp ──────────────────────────────────────────────────────────────────────


@require_approved
async def gtp_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check technical inspection (ГТП) validity via boleron.bg.

    The API needs the talon (small registration card) number alongside the plate.

    Usage: /gtp                    — uses your main vehicle's plate and talon
           /gtp CB1234AB 009999999 — check an ad-hoc plate + talon
           /gtp CB1234AB           — only for one of your saved vehicles (uses its talon)
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id

    args = context.args or []
    if await _rejected_plate_arg(message, context.args):
        return
    plate, vehicle, others = await _pick_vehicle(uid, args[:1], "gtp")
    talon: str | None = args[1].strip() if len(args) > 1 else None
    if not talon and vehicle:
        talon = vehicle["talon_no"]

    if not plate or not talon:
        await message.reply_html(
            _(
                "⚠️ <b>Plate and talon number needed.</b>\n\n"
                "The technical inspection check requires both. Use "
                "<code>/gtp CB1234AB 009999999</code> or save them with /vehicles."
            )
        )
        return

    await message.reply_text(
        _("🔍 Checking technical inspection for {plate}…").format(plate=plate), reply_markup=others
    )

    title = _("🔧 <b>Technical Inspection for {plate}</b>").format(plate=plate)
    try:
        info = await check_gtp(car_no=plate, talon_no=talon)
    except BoleronError as exc:
        logger.exception("Boleron GTP error for user %s", uid)
        await _reply_check_failed(message, uid, title, exc)
        return

    if not info.found:
        await message.reply_html(title + "\n\n" + _("❌ No valid inspection found."))
        return

    lines = [
        title,
        _("✅ Valid until: <b>{date}</b>").format(date=info.valid_to),
    ]
    if warning := expiry_warning(info.valid_to):
        lines.append(warning)
    await message.reply_html("\n".join(lines))


# ── /mtpl ─────────────────────────────────────────────────────────────────────


@require_approved
async def mtpl_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check MTPL civil liability insurance via boleron.bg.

    Usage: /mtpl          — uses your main vehicle
           /mtpl CB1234AB — check an ad-hoc plate
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id

    if await _rejected_plate_arg(message, context.args):
        return
    plate, _vehicle, others = await _pick_vehicle(uid, context.args, "mtpl")

    if not plate:
        await message.reply_html(_no_plate("mtpl"))
        return

    await message.reply_text(
        _("🔍 Checking civil liability insurance for {plate}…").format(plate=plate),
        reply_markup=others,
    )

    title = _("🛡️ <b>Civil Liability (MTPL) for {plate}</b>").format(plate=plate)
    try:
        info = await check_mtpl(plate)
    except BoleronError as exc:
        logger.exception("Boleron MTPL error for user %s", uid)
        await _reply_check_failed(message, uid, title, exc)
        return

    status_icon = "✅" if info.active else "❌"
    lines = [
        title,
        _status(status_icon, _("Active") if info.active else _("No active policy")),
    ]
    if info.insurer:
        lines.append(_("🏢 Insurer: {insurer}").format(insurer=info.insurer))
    if info.valid_from and info.valid_to:
        lines.append(
            _("📅 Valid from: {start} to {end}").format(start=info.valid_from, end=info.valid_to)
        )
    if warning := expiry_warning(info.valid_to):
        lines.append(warning)

    await message.reply_html("\n".join(lines))


# ── /fines ────────────────────────────────────────────────────────────────────


@require_approved
async def fines_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Check traffic fines (КАТ) via boleron.bg using stored EGN + driving licence."""
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id
    profile = await db.get_profile(uid)
    national_id = profile.get("national_id") if profile else None
    licence = profile.get("driving_licence") if profile else None

    if not national_id or not licence:
        await message.reply_html(
            _(
                "⚠️ <b>Missing data.</b>\n\n"
                "Use /enroll to save your National ID and Driving Licence first."
            )
        )
        return

    await message.reply_text(_("🔍 Checking traffic fines…"))

    try:
        result = await check_fines(driver_licence_no=licence, egn=national_id)
    except BoleronError as exc:
        logger.exception("Boleron fines error for user %s", uid)
        await _reply_check_failed(message, uid, _("🚔 <b>Traffic Fines</b>"), exc)
        return

    if not result.has_fines:
        await message.reply_html(
            _("🚔 <b>Traffic Fines</b>") + "\n\n" + _("✅ No unpaid traffic fines found.")
        )
        return

    sym = result.currency_symbol
    lines = [
        _("🚔 <b>Traffic Fines</b>"),
        ngettext(
            "❌ <b>{n}</b> fine — Total: <b>{total}</b>",
            "❌ <b>{n}</b> fines — Total: <b>{total}</b>",
            result.count,
        ).format(n=result.count, total=f"{result.total:.2f} {sym}"),
    ]
    if result.total_discount > 0:
        lines.append(
            _("💸 With {percent} discount: {amount}").format(
                percent="30%", amount=f"{result.total_discount:.2f} {sym}"
            )
        )
    for fine in result.details:
        desc = fine.description or fine.anpp_number or _("Fine")
        lines.append(f"• {desc}: {fine.amount:.2f} {sym}")

    lines.append(
        '\n<a href="https://www.boleron.bg/en/fine-check-result/">'
        + _("Pay online at boleron.bg")
        + "</a>"
    )
    await message.reply_html("\n".join(lines))


@require_approved
async def vehicle_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show vehicle registration data using a saved vehicle's plate + talon number.

    Usage: /vehicle          — your main vehicle
           /vehicle CB1234AB — another of your saved vehicles
    """
    message = require(update.message, "message")
    uid = require(update.effective_user, "effective_user").id
    if await _rejected_plate_arg(message, context.args):
        return
    plate, vehicle, others = await _pick_vehicle(uid, context.args, "vehicle")
    talon = vehicle["talon_no"] if vehicle else None

    if not plate or not talon:
        await message.reply_html(
            _(
                "⚠️ <b>Missing data.</b>\n\n"
                "Use /vehicles to save the vehicle with its plate and talon number first."
            )
        )
        return

    await message.reply_text(
        _("🔍 Looking up vehicle data for {plate}…").format(plate=plate), reply_markup=others
    )

    try:
        v: VehicleData = await check_vehicle_data(car_no=plate, talon_no=talon)
    except BoleronNotFoundError:
        await message.reply_html(
            _(
                "⚠️ <b>Vehicle not found.</b>\n\n"
                "No data found for plate <code>{plate}</code> / talon <code>{talon}</code> "
                "in the boleron.bg database.\n\n"
                "This vehicle may not be registered in their system yet."
            ).format(plate=plate, talon=talon)
        )
        return
    except BoleronError as exc:
        logger.warning("Boleron vehicleDataServices error for user %s: %s", uid, exc)
        await _reply_check_failed(message, uid, _("🚗 <b>Vehicle data</b>"), exc)
        return

    fields: list[tuple[str, str]] = []
    if v.build_year:
        fields.append((_("Year"), str(v.build_year)))
    if v.first_reg_date:
        fields.append((_("First reg"), v.first_reg_date))
    if v.vin:
        fields.append(("VIN", f"<code>{v.vin}</code>"))
    if v.engine:
        cc = f" / {v.engine_cc} cc" if v.engine_cc else ""
        kw = f" / {v.power_kw} kW" if v.power_kw else ""
        fields.append((_("Engine"), f"{labels.engine_label(v.engine)}{cc}{kw}"))
    if v.color:
        fields.append((_("Color"), labels.color_label(v.color)))
    if v.vehicle_class:
        fields.append((_("Class"), v.vehicle_class))
    if v.seats:
        fields.append((_("Seats"), str(v.seats)))

    name = v.make_model or ((v.make or "") + " " + (v.model or "")).strip()
    lines = [
        _("🚗 <b>Vehicle: {name}</b>").format(name=name),
        *align_fields(fields),
    ]
    if v.leasing:
        lines.append(_("🏦 Leasing vehicle"))

    await message.reply_html("\n".join(lines))
