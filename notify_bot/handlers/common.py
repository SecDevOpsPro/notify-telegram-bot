"""Common handlers: /start, /help, /request."""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from notify_bot import config, db
from notify_bot.errors import format_error
from notify_bot.formatting import align_fields
from notify_bot.handlers import menu
from notify_bot.handlers.language import language_of
from notify_bot.i18n import _, supported_language, use_language
from notify_bot.updates import require

logger = logging.getLogger(__name__)


def _help_subtitle(phase: menu.MenuPhase) -> str:
    if not phase["is_approved"]:
        return _("This is a private bot — tap below to request access.")
    if not phase["has_profile"]:
        return _("✅ You're approved — enroll your data to unlock vehicle checks.")
    return _("Tap a button below to run a check.")


# Admin is a role, independent of the admin's own approval/enrollment status
# above — shown whenever the caller is an admin, in every status variant.
def _help_admin_note() -> str:
    return "\n\n" + _(
        "🛠 <b>Admin tools</b> are available below, regardless of your own status.\n"
        "<i>Commands that take an ID argument stay text-only: "
        "/approve &lt;id&gt;, /deny &lt;id&gt;, /debug &lt;id&gt;, /undebug &lt;id&gt;.</i>"
    )


# ── Full static command reference — "/help list-commands" or the "📜 All
# commands" button, as opposed to /help's own phase-appropriate button menu.

_LIST_COMMANDS_ARGS = {"list-commands", "list_commands", "listcommands"}


def _all_commands_public() -> str:
    return _(
        "<b>Public commands</b> (no approval needed):\n"
        "/start   — Welcome message\n"
        "/help    — Phase-appropriate command menu\n"
        "/help list-commands — This full command reference\n"
        "/request — Ask the admin for access\n"
        "/language — Choose the bot's language\n"
        "/change  — Cuban exchange rates\n"
        "/change detailed — Exchange rates plus crypto (USDT, BTC, TRX)\n"
        "\n"
        "<b>After approval:</b>\n"
        "/enroll   — Save your personal data (ID, licence, main vehicle)\n"
        "/myinfo   — Show your saved data and vehicles\n"
        "/unenroll — Delete your saved profile data and vehicles\n"
        "/vehicles — List your vehicles, choose the main one, remove one\n"
        "/addvehicle — Add another vehicle (up to a maximum)\n"
        "/alerts   — Choose what your daily report includes\n"
        "/driver   — Check driving licence obligations (MVR)\n"
        "/plate    — Check vehicle obligations (MVR) — also: /plate &lt;plate&gt;\n"
        "/vignette — Check road e-vignette (bgtoll.bg) — also: /vignette &lt;plate&gt;\n"
        "/sticker  — Check Sofia parking sticker (sofiatraffic.bg) — "
        "also: /sticker &lt;plate&gt;\n"
        "/clamp    — Check wheel-clamp status (sofiatraffic.bg) — also: /clamp &lt;plate&gt;\n"
        "/gtp      — Check technical inspection (plate + talon) — "
        "also: /gtp &lt;plate&gt; &lt;talon&gt;\n"
        "/mtpl     — Check civil liability insurance — also: /mtpl &lt;plate&gt;\n"
        "/fines    — Check traffic fines (KAT)\n"
        "/vehicle  — Show vehicle registration data (plate + talon required) — "
        "also: /vehicle &lt;plate&gt;\n"
        "\n"
        "Plate commands without a plate use your main vehicle."
    )


def _all_commands_admin() -> str:
    return _(
        "<b>Admin only:</b>\n"
        "/approve &lt;id&gt;, /deny &lt;id&gt;, /pending, /users, /myip\n"
        "/debug &lt;id&gt;, /undebug &lt;id&gt;\n"
        "/brief [id]"
    )


def _all_commands_text(is_admin: bool) -> str:
    text = _("<b>📖 All Commands</b>") + "\n" + _all_commands_public() + "\n"
    if is_admin:
        text += "\n" + _all_commands_admin() + "\n"
    return text


async def list_commands_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the full static command reference (every command, regardless of
    phase) — reused by "/help list-commands" and the "📜 All commands" button."""
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    await message.reply_html(_all_commands_text(config.is_admin(user.id)))


def _something_went_wrong() -> str:
    return _("⚠️ Something went wrong. Please try again.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Welcome the user and show their current access status."""
    user = update.effective_user
    message = update.message
    if not user or not message:
        return

    # Always register so the admin can see who contacted the bot
    try:
        await db.upsert_user(
            user.id, user.username, user.first_name, supported_language(user.language_code)
        )
        record = await db.get_user(user.id)
    except Exception as exc:
        logger.exception("Failed to register user_id=%s on /start", user.id)
        await message.reply_html(format_error(user.id, _something_went_wrong(), exc))
        return
    status: menu.PhaseStatus = record["status"] if record else "unknown"
    reply_markup = None
    hello = _("👋 Hello, {name}!").format(name=user.first_name)

    if status == "approved":
        try:
            profile = await db.get_profile(user.id)
        except Exception as exc:
            logger.exception("Failed to fetch profile for user_id=%s on /start", user.id)
            await message.reply_html(format_error(user.id, _something_went_wrong(), exc))
            return
        has_profile = bool(
            profile
            and any(
                profile.get(field) for field in ("national_id", "driving_licence", "vehicle_plate")
            )
        )
        if has_profile:
            body = _(
                "✅ You're approved.\n"
                "Tap a button below to run a check, or use /help to see all available commands."
            )
            reply_markup = menu.build_help_keyboard(
                {
                    "status": status,
                    "is_approved": True,
                    "has_profile": True,
                    "is_admin": config.is_admin(user.id),
                }
            )
        else:
            body = _(
                "✅ You're approved!\n"
                "Use /enroll (or tap the button below) to save your personal data "
                "(ID, licence, plate), then /help to see all available commands."
            )
            reply_markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(_("📝 Enroll your data"), callback_data="cmd:enroll")],
                    menu.all_commands_row(),
                ]
            )
    elif status == "pending":
        body = _(
            "⏳ Your access request is pending approval.\n"
            "You'll be notified here once the admin reviews it — "
            "then use /enroll to save your data."
        )
        reply_markup = InlineKeyboardMarkup([menu.all_commands_row()])
    elif status == "denied":
        body = _(
            "❌ Your access request was denied.\n"
            "Contact the bot owner if you think this is a mistake."
        )
        reply_markup = InlineKeyboardMarkup([menu.all_commands_row()])
    else:
        body = _(
            "This is a private bot.\n"
            "1️⃣ Use /request to ask the admin for access.\n"
            "2️⃣ Once approved, use /enroll to save your data."
        )
        reply_markup = InlineKeyboardMarkup([menu.all_commands_row()])

    await message.reply_text(f"{hello}\n\n{body}", reply_markup=reply_markup)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the phase-appropriate command menu as tappable buttons.

    "/help list-commands" bypasses the phase menu and shows the full static
    command reference instead (see list_commands_command).
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if context.args and context.args[0].lower() in _LIST_COMMANDS_ARGS:
        await list_commands_command(update, context)
        return

    phase = await menu.get_user_phase(user.id)

    text = _("<b>📖 Help</b>") + "\n\n" + _help_subtitle(phase)
    if phase["is_admin"]:
        text += _help_admin_note()

    await message.reply_html(text, reply_markup=menu.build_help_keyboard(phase))


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all for /commands that don't match any registered handler."""
    message = require(update.message, "message")
    await message.reply_text(_("❓ Unknown command. Use /help to see all available commands."))


async def request_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Let a user request access.  The admin receives a DM with inline
    Approve / Deny buttons.
    """
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    logger.info("Access request received from user %s (@%s)", user.id, user.username)

    try:
        await db.upsert_user(
            user.id, user.username, user.first_name, supported_language(user.language_code)
        )
        record = await db.get_user(user.id)
    except Exception as exc:
        logger.exception("Failed to register user_id=%s on /request", user.id)
        await message.reply_html(format_error(user.id, _something_went_wrong(), exc))
        return

    if record and record["status"] == "approved":
        await message.reply_text(_("✅ You already have access!  Use /help to get started."))
        return

    if config.ADMIN_TELEGRAM_ID == 0:
        logger.warning(
            "Access request from user %s but no ADMIN_TELEGRAM_ID is configured", user.id
        )
        await message.reply_text(
            _("⚠️ No admin is configured for this bot.  Please contact the owner directly.")
        )
        return

    safe_name = html.escape(user.first_name or "")
    safe_username = html.escape(user.username) if user.username else "N/A"

    # The notification is for the admin, so it's in the admin's language.
    with use_language(await language_of(config.ADMIN_TELEGRAM_ID)):
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(_("✅ Approve"), callback_data=f"approve:{user.id}"),
                    InlineKeyboardButton(_("❌ Deny"), callback_data=f"deny:{user.id}"),
                ]
            ]
        )
        rows = align_fields(
            [
                (_("Name"), safe_name),
                (_("Username"), f"@{safe_username}"),
                (_("User ID"), f"<code>{user.id}</code>"),
            ]
        )
        admin_text = "\n".join([_("🔔 <b>New access request</b>"), "", *rows])

    try:
        await context.bot.send_message(
            chat_id=config.ADMIN_TELEGRAM_ID,
            text=admin_text,
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    except Exception as exc:
        logger.exception(
            "Could not notify admin (id=%s) of access request from user %s",
            config.ADMIN_TELEGRAM_ID,
            user.id,
        )
        await message.reply_html(
            format_error(
                user.id,
                _("⚠️ Could not reach the admin right now.  Please try again later."),
                exc,
            )
        )
        return

    try:
        await db.set_user_status(user.id, "pending")
    except Exception as exc:
        logger.exception("Failed to set pending status for user_id=%s", user.id)
        await message.reply_html(
            format_error(
                user.id,
                _(
                    "⚠️ Your request reached the admin but we couldn't update your status. "
                    "Contact the admin if you don't hear back."
                ),
                exc,
            )
        )
        return

    logger.info("Access request from user %s forwarded to admin", user.id)
    await message.reply_text(
        _(
            "📨 Your request has been sent to the admin.\n"
            "You'll receive a message here once it's reviewed."
        )
    )
