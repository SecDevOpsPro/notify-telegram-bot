"""
Enrollment ConversationHandler wizard.

Guides an approved user through saving (or updating) their:
  1. National ID (EGN — 10 digits)
  2. Driving licence number
  3. Vehicle plate number
  4. That vehicle's talon number

Steps 3-4 only run while the user has no vehicle saved: they add the first
(main) vehicle.  Once one exists, re-running /enroll updates just steps 1-2;
vehicles are then managed with /vehicles.

Each step shows the current stored value and offers /skip to keep it.
/back returns to the previous step (unavailable on step 1).
/cancel exits the wizard at any point.
"""

from __future__ import annotations

import logging
import re
import warnings
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from notify_bot import db
from notify_bot.errors import format_error
from notify_bot.formatting import align_fields
from notify_bot.i18n import _
from notify_bot.middlewares import require_approved
from notify_bot.updates import require

# Exported for run_bot registration
__all__ = [
    "build_enroll_handler",
    "build_stale_enroll_button_handler",
    "myinfo_command",
    "unenroll_command",
]

logger = logging.getLogger(__name__)

# ── Conversation states ────────────────────────────────────────────────────────

ASK_NATIONAL_ID, ASK_LICENCE, ASK_PLATE, ASK_TALON = range(4)

# ── Validation patterns ───────────────────────────────────────────────────────

_EGN_RE = re.compile(r"^\d{10}$")
_LICENCE_RE = re.compile(r"^(?:\d{5,12}|[A-Z]{2}\d{7})$", re.IGNORECASE)
PLATE_RE = re.compile(r"^[A-Z]{1,3}\d{3,4}[A-Z]{0,3}$", re.IGNORECASE)
TALON_RE = re.compile(r"^\d{6,12}$")


def _uid(update: Update) -> int:
    return require(update.effective_user, "effective_user").id


def _reply_target(update: Update) -> Message:
    """The message to reply to — resolves for both a typed command and a button tap."""
    return require(update.effective_message, "effective_message")


def _user_data(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    """The per-user scratch dict holding the wizard's not-yet-saved answers."""
    return require(context.user_data, "user_data")


async def _ack_callback(update: Update) -> None:
    """Answer the tapped button (clears its loading spinner), if this update is one."""
    if update.callback_query:
        await update.callback_query.answer()


async def _current_value(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, key: str, field: db.ProfileField
) -> tuple[str | None, bool]:
    """The value a step should display/offer to keep, and whether it's
    actually saved to the DB yet.

    Prefers whatever was typed for this field earlier *this* wizard run
    (e.g. before the user stepped away via /back) — that's real but not yet
    persisted, so ``is_saved`` is False for it — falling back to the
    persisted DB value (``is_saved`` True) otherwise.
    """
    user_data = _user_data(context)
    if key in user_data:
        return user_data[key], False
    profile = await db.get_profile(user_id)
    return (profile.get(field) if profile else None), True


async def _current_talon(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> tuple[str | None, bool]:
    """Like ``_current_value``, for the talon — which lives on the vehicle, not the profile.

    The saved talon is that of the plate chosen this run (typed or kept), if
    the user has that vehicle saved.
    """
    user_data = _user_data(context)
    if "enroll_talon" in user_data:
        return user_data["enroll_talon"], False
    plate, _saved = await _current_value(context, user_id, "enroll_plate", "vehicle_plate")
    vehicle = await db.get_vehicle(user_id, plate) if plate else None
    return (vehicle["talon_no"] if vehicle else None), True


def _format_current(raw: str | None, is_saved: bool) -> str:
    if not raw:
        return "—"
    if is_saved:
        return f"<code>{raw}</code>"
    return f"<code>{raw}</code> " + _("⚠️ <i>not yet saved</i>")


def _code(value: str | None) -> str:
    """A saved value for display: monospaced, or a dash when it's missing."""
    return f"<code>{value or '—'}</code>"


def _skip_hint_and_keyboard(has_value: bool, has_back: bool) -> tuple[str, InlineKeyboardMarkup]:
    """There's nothing to fall back to when the field has no saved value yet,
    so skipping isn't offered — only Back (if not on step 1) and Cancel are."""
    row: list[InlineKeyboardButton] = []
    if has_back:
        row.append(InlineKeyboardButton(_("⬅ Back"), callback_data="enroll:back"))
    if has_value:
        row.append(InlineKeyboardButton(_("⏭ Skip"), callback_data="enroll:skip"))
    row.append(InlineKeyboardButton(_("❌ Cancel"), callback_data="enroll:cancel"))

    # Whole sentences, not joined fragments, so each translates naturally.
    if has_value and has_back:
        hint = _(
            "Send /skip to keep the current value, /back to go to the previous step, "
            "/cancel to quit — or tap the buttons below."
        )
    elif has_value:
        hint = _(
            "Send /skip to keep the current value, /cancel to quit — or tap the buttons below."
        )
    elif has_back:
        hint = _(
            "This field has no saved value yet — please enter one, /back to go to the "
            "previous step, /cancel to quit — or tap the buttons below."
        )
    else:
        hint = _(
            "This field has no saved value yet — please enter one, /cancel to quit — "
            "or tap the buttons below."
        )

    return hint, InlineKeyboardMarkup([row])


def _retry_hint(can_skip: object) -> str:
    """What to do after invalid input: skip, when there's a value to keep, else cancel."""
    return _("Try again or /skip.") if can_skip else _("Try again, or /cancel to quit.")


# ── Entry point ───────────────────────────────────────────────────────────────


async def enroll_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start the enrollment wizard — ask for National ID.

    Reused as both the /enroll command entry point and the "📝 Enroll your
    data" menu button's entry point — a button tap carries a callback_query
    with no top-level `.message`, so this replies via `.effective_message`
    (which resolves correctly for both) rather than `.message`.
    """
    await _ack_callback(update)
    # Looked up once: whether the vehicle steps run is fixed for this whole run.
    _user_data(context)[_HAS_VEHICLES_KEY] = bool(await db.list_vehicles(_uid(update)))
    return await _ask_national_id(update, context)


_HAS_VEHICLES_KEY = "enroll_has_vehicles"


def _has_vehicles(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Whether the user had a vehicle when this run started (see ``enroll_start``)."""
    return bool(_user_data(context).get(_HAS_VEHICLES_KEY))


def _step(context: ContextTypes.DEFAULT_TYPE, step: int) -> str:
    """The "Step n of N" heading — only 2 steps once the user has a vehicle."""
    total = 2 if _has_vehicles(context) else 4
    return _("📋 <b>Enrollment Wizard</b> — Step {step} of {total}").format(step=step, total=total)


async def _ask_national_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw, is_saved = await _current_value(context, _uid(update), "enroll_national_id", "national_id")
    hint, keyboard = _skip_hint_and_keyboard(bool(raw), has_back=False)

    await _reply_target(update).reply_html(
        _step(context, 1)
        + "\n\n"
        + _("Current National ID: {value}").format(value=_format_current(raw, is_saved))
        + "\n\n"
        + _("Please enter your <b>National ID (EGN)</b> — 10 digits.")
        + "\n"
        + hint,
        reply_markup=keyboard,
    )
    return ASK_NATIONAL_ID


# ── Step 1: National ID ───────────────────────────────────────────────────────


async def received_national_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = require(update.message, "message")
    text = require(message.text, "text").strip()
    if not _EGN_RE.match(text):
        can_skip, _saved = await _current_value(
            context, _uid(update), "enroll_national_id", "national_id"
        )
        await message.reply_text(
            _("❌ Invalid EGN — must be exactly 10 digits.") + "  " + _retry_hint(can_skip)
        )
        return ASK_NATIONAL_ID

    _user_data(context)["enroll_national_id"] = text
    return await _ask_licence(update, context)


async def skip_national_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    raw, _saved = await _current_value(context, _uid(update), "enroll_national_id", "national_id")
    if not raw:
        await _reply_target(update).reply_text(
            _(
                "❌ You don't have a saved National ID to skip — "
                "please enter one, or /cancel to quit."
            )
        )
        return ASK_NATIONAL_ID
    return await _ask_licence(update, context)


async def back_to_national_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    return await _ask_national_id(update, context)


async def _ask_licence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw, is_saved = await _current_value(context, _uid(update), "enroll_licence", "driving_licence")
    hint, keyboard = _skip_hint_and_keyboard(bool(raw), has_back=True)

    await _reply_target(update).reply_html(
        _step(context, 2)
        + "\n\n"
        + _("Current Driving Licence: {value}").format(value=_format_current(raw, is_saved))
        + "\n\n"
        + _(
            "Please enter your <b>Driving Licence number</b> (digits only, or 2 letters + "
            "7 digits e.g. <code>DA2123456</code>)."
        )
        + "\n"
        + hint,
        reply_markup=keyboard,
    )
    return ASK_LICENCE


# ── Step 2: Driving licence ───────────────────────────────────────────────────


async def received_licence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = require(update.message, "message")
    text = require(message.text, "text").strip().upper()
    if not _LICENCE_RE.match(text):
        can_skip, _saved = await _current_value(
            context, _uid(update), "enroll_licence", "driving_licence"
        )
        await message.reply_text(
            _("❌ Invalid licence number (5–12 digits, or 2 letters + 7 digits e.g. DA2123456).")
            + "  "
            + _retry_hint(can_skip)
        )
        return ASK_LICENCE

    _user_data(context)["enroll_licence"] = text
    return await _after_licence(update, context)


async def skip_licence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    raw, _saved = await _current_value(context, _uid(update), "enroll_licence", "driving_licence")
    if not raw:
        await _reply_target(update).reply_text(
            _(
                "❌ You don't have a saved Driving Licence to skip — "
                "please enter one, or /cancel to quit."
            )
        )
        return ASK_LICENCE
    return await _after_licence(update, context)


async def back_to_licence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    return await _ask_licence(update, context)


async def _after_licence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Go on to the vehicle steps, or finish if the user already has a vehicle."""
    if _has_vehicles(context):
        return await _save_and_confirm(update, context)
    return await _ask_plate(update, context)


async def _ask_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw, is_saved = await _current_value(context, _uid(update), "enroll_plate", "vehicle_plate")
    hint, keyboard = _skip_hint_and_keyboard(bool(raw), has_back=True)

    await _reply_target(update).reply_html(
        _step(context, 3)
        + "\n\n"
        + _("Current Vehicle Plate: {value}").format(value=_format_current(raw, is_saved))
        + "\n\n"
        + _(
            "Please enter your <b>vehicle plate</b> (e.g. <code>CB1234AB</code>). "
            "You can add more vehicles later with /vehicles."
        )
        + "\n"
        + hint,
        reply_markup=keyboard,
    )
    return ASK_PLATE


# ── Step 3: Vehicle plate ─────────────────────────────────────────────────────


async def received_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = require(update.message, "message")
    text = require(message.text, "text").strip().upper()
    if not PLATE_RE.match(text):
        can_skip, _saved = await _current_value(
            context, _uid(update), "enroll_plate", "vehicle_plate"
        )
        await message.reply_text(
            _("❌ Invalid plate format (e.g. CB1234AB).") + "  " + _retry_hint(can_skip)
        )
        return ASK_PLATE

    _user_data(context)["enroll_plate"] = text
    return await _ask_talon(update, context)


async def skip_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    raw, _saved = await _current_value(context, _uid(update), "enroll_plate", "vehicle_plate")
    if not raw:
        await _reply_target(update).reply_text(
            _(
                "❌ You don't have a saved Vehicle Plate to skip — "
                "please enter one, or /cancel to quit."
            )
        )
        return ASK_PLATE
    return await _ask_talon(update, context)


async def back_to_plate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    return await _ask_plate(update, context)


async def _ask_talon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw, is_saved = await _current_talon(context, _uid(update))
    hint, keyboard = _skip_hint_and_keyboard(bool(raw), has_back=True)

    await _reply_target(update).reply_html(
        _step(context, 4)
        + "\n\n"
        + _("Current Talon No: {value}").format(value=_format_current(raw, is_saved))
        + "\n\n"
        + _("Please enter your <b>Talon number</b> (small registration card, 6–12 digits).")
        + "\n"
        + hint,
        reply_markup=keyboard,
    )
    return ASK_TALON


# ── Step 4: Talon number ───────────────────────────────────────────────────


async def received_talon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = require(update.message, "message")
    text = require(message.text, "text").strip()
    if not TALON_RE.match(text):
        can_skip, _saved = await _current_talon(context, _uid(update))
        await message.reply_text(
            _("❌ Invalid talon number (6–12 digits).") + "  " + _retry_hint(can_skip)
        )
        return ASK_TALON

    _user_data(context)["enroll_talon"] = text
    return await _save_and_confirm(update, context)


async def skip_talon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    raw, _saved = await _current_talon(context, _uid(update))
    if not raw:
        await _reply_target(update).reply_text(
            _("❌ You don't have a saved Talon No to skip — please enter one, or /cancel to quit.")
        )
        return ASK_TALON
    return await _save_and_confirm(update, context)


# ── Confirmation & save ─────────────────────────────────────────────────


async def _save_and_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    uid = _uid(update)
    user_data = _user_data(context)
    national_id = user_data.pop("enroll_national_id", None)
    licence = user_data.pop("enroll_licence", None)
    plate = user_data.pop("enroll_plate", None)
    talon = user_data.pop("enroll_talon", None)
    user_data.pop(_HAS_VEHICLES_KEY, None)

    try:
        await db.upsert_profile(uid, national_id=national_id, driving_licence=licence)
        if plate:
            # Only asked for while the user has no vehicle — this becomes the main one.
            await db.save_vehicle(uid, plate, talon)
        profile = await db.get_profile(uid)
        vehicle = (
            await db.get_vehicle(uid, profile["vehicle_plate"])
            if profile and profile["vehicle_plate"]
            else None
        )
    except Exception as exc:
        logger.exception("Failed to save profile for user_id=%s", uid)
        await _reply_target(update).reply_html(
            format_error(
                uid,
                _(
                    "⚠️ Something went wrong while saving your data. Please try /enroll again, "
                    "or contact the admin if this keeps happening."
                ),
                exc,
            )
        )
        return ConversationHandler.END
    if profile is None:
        # Save succeeded but the immediate re-fetch came back empty (e.g. a
        # concurrent /unenroll raced us) — don't crash on profile.get(...).
        logger.warning("Profile fetch returned no row right after save for user_id=%s", uid)
        await _reply_target(update).reply_text(
            _(
                "⚠️ Your data was saved, but we couldn't confirm the details. "
                "Use /enroll to review them."
            )
        )
        return ConversationHandler.END

    rows = align_fields(
        [
            (_("National ID"), _code(profile.get("national_id"))),
            (_("Driving Licence"), _code(profile.get("driving_licence"))),
            (_("Main vehicle"), _code(profile.get("vehicle_plate"))),
            (_("Talon No"), _code(vehicle["talon_no"] if vehicle else None)),
        ]
    )
    next_steps = _(
        "Use /driver to check driving licence obligations.\n"
        "Use /plate to check vehicle obligations.\n"
        "Use /vehicles to add more vehicles or change the main one."
    )
    await _reply_target(update).reply_html(
        "\n".join([_("✅ <b>Profile saved!</b>"), "", *rows, "", next_steps])
    )
    return ConversationHandler.END


# ── Cancel ────────────────────────────────────────────────────────────────────


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack_callback(update)
    user_data = _user_data(context)
    for key in (
        "enroll_national_id",
        "enroll_licence",
        "enroll_plate",
        "enroll_talon",
        _HAS_VEHICLES_KEY,
    ):
        user_data.pop(key, None)
    await _reply_target(update).reply_text(
        _("Enrollment cancelled.  Your existing data is unchanged.")
    )
    return ConversationHandler.END


async def stale_enroll_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a wizard button tapped after the wizard already ended.

    The Skip/Back/Cancel keyboards stay on old prompts after /cancel, a save,
    or a restart, but ConversationHandler only routes those callbacks while a
    conversation is active — an unclaimed tap would leave the button stuck
    on its loading spinner. Answer it, and strip the dead keyboard.
    """
    query = require(update.callback_query, "callback_query")
    await query.answer(_("This enrollment session has ended — use /enroll to start again."))
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except BadRequest:
        # Message too old to edit, or keyboard already gone — nothing to clean up.
        logger.debug("Could not clear stale enroll keyboard", exc_info=True)


# ── Current info ─────────────────────────────────────────────────────────────


@require_approved
async def myinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/myinfo — show the user's saved personal data and vehicles."""
    message = require(update.message, "message")
    uid = _uid(update)
    profile = await db.get_profile(uid)
    vehicles = await db.list_vehicles(uid)
    if not profile and not vehicles:
        await message.reply_text(
            _("ℹ️ You don't have any saved data yet — use /enroll to add it."),
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(_("📝 Enroll"), callback_data="cmd:enroll")]]
            ),
        )
        return

    lines = [
        _("👤 <b>Your info</b>"),
        "",
        *align_fields(
            [
                (_("National ID"), _code(profile["national_id"] if profile else None)),
                (_("Driving Licence"), _code(profile["driving_licence"] if profile else None)),
            ]
        ),
        "",
        _("🚘 <b>Vehicles</b>"),
    ]
    for vehicle in vehicles:
        talon = vehicle["talon_no"]
        talon_text = (
            _("talon <code>{talon}</code>").format(talon=talon) if talon else _("⚠️ no talon")
        )
        lines.append(f"• <code>{vehicle['plate']}</code> — {talon_text}")
    if not vehicles:
        lines.append("—")
    elif len(vehicles) > 1:
        main = _("Main vehicle: <code>{plate}</code>").format(plate=vehicles[0]["plate"])
        lines.append("\n" + main)
    await message.reply_html("\n".join(lines))


# ── De-registration ──────────────────────────────────────────────────────────


@require_approved
async def unenroll_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unenroll — delete the user's saved profile data and vehicles."""
    message = require(update.message, "message")
    uid = _uid(update)
    profile = await db.get_profile(uid)
    if not profile:
        await message.reply_text(_("ℹ️ You don't have any saved profile data to remove."))
        return

    try:
        await db.delete_profile(uid)
    except Exception as exc:
        logger.exception("Failed to delete profile for user_id=%s", uid)
        await message.reply_html(
            format_error(
                uid,
                _(
                    "⚠️ Something went wrong while deleting your data. "
                    "Please try /unenroll again, or contact the admin if this keeps happening."
                ),
                exc,
            )
        )
        return

    await message.reply_text(
        _(
            "🗑️ Your profile data has been deleted.\n"
            "National ID, driving licence and all your vehicles have been removed.\n\n"
            "Use /enroll to save new data at any time."
        )
    )


# ── Handler factory ───────────────────────────────────────────────────────────


def build_enroll_handler() -> ConversationHandler:
    """
    Build and return the fully configured ConversationHandler for /enroll.
    Must be registered *before* any plain CommandHandlers.
    """
    # PTB warns whenever per_message=False and a CallbackQueryHandler is present,
    # even when set explicitly. per_message=True is not an option here: it needs
    # every handler to be a CallbackQueryHandler, but the wizard also takes
    # commands and free-text replies. The per-user conversation is what we want,
    # and stale buttons are caught by build_stale_enroll_button_handler().
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="If 'per_message=False'", category=PTBUserWarning)
        return _build_enroll_conversation()


def _build_enroll_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("enroll", require_approved(enroll_start)),
            CallbackQueryHandler(require_approved(enroll_start), pattern=r"^cmd:enroll$"),
        ],
        states={
            ASK_NATIONAL_ID: [
                CommandHandler("skip", skip_national_id),
                CallbackQueryHandler(skip_national_id, pattern=r"^enroll:skip$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_national_id),
            ],
            ASK_LICENCE: [
                CommandHandler("back", back_to_national_id),
                CallbackQueryHandler(back_to_national_id, pattern=r"^enroll:back$"),
                CommandHandler("skip", skip_licence),
                CallbackQueryHandler(skip_licence, pattern=r"^enroll:skip$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_licence),
            ],
            ASK_PLATE: [
                CommandHandler("back", back_to_licence),
                CallbackQueryHandler(back_to_licence, pattern=r"^enroll:back$"),
                CommandHandler("skip", skip_plate),
                CallbackQueryHandler(skip_plate, pattern=r"^enroll:skip$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_plate),
            ],
            ASK_TALON: [
                CommandHandler("back", back_to_plate),
                CallbackQueryHandler(back_to_plate, pattern=r"^enroll:back$"),
                CommandHandler("skip", skip_talon),
                CallbackQueryHandler(skip_talon, pattern=r"^enroll:skip$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, received_talon),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CallbackQueryHandler(cancel, pattern=r"^enroll:cancel$"),
        ],
        # Allow re-entry so users can run /enroll again to update their data
        allow_reentry=True,
    )


def build_stale_enroll_button_handler() -> CallbackQueryHandler:
    """Catch-all for "enroll:*" taps the ConversationHandler didn't claim.

    Must be registered *after* build_enroll_handler() so live wizard buttons
    reach their step handlers first.
    """
    return CallbackQueryHandler(stale_enroll_button, pattern=r"^enroll:")
