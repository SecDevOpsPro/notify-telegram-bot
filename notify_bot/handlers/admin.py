"""
Admin-only handlers.

Commands:
    /approve <user_id>   — approve a pending user
    /deny    <user_id>   — deny a pending user
    /pending             — list users awaiting approval
    /users               — list all approved users
    /brief [user_id]     — run today's daily report for one user right now

Inline callbacks:
    approve:<user_id>    — sent via the access-request notification
    deny:<user_id>       — sent via the access-request notification
"""

from __future__ import annotations

import functools
import html
import logging

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from notify_bot import config, db
from notify_bot.errors import format_error
from notify_bot.handlers.language import language_of
from notify_bot.i18n import _, use_language
from notify_bot.scheduler.jobs import send_user_report_now
from notify_bot.updates import HandlerCallback, require

logger = logging.getLogger(__name__)


def _not_authorised() -> str:
    return _("⛔ Not authorised.")


def _invalid_user_id() -> str:
    return _("❌ Invalid user ID.")


def _is_admin(user_id: int) -> bool:
    return config.is_admin(user_id)


def admin(handler: HandlerCallback[None]) -> HandlerCallback[None]:
    """Reject non-admins with a standard message before running *handler*."""

    @functools.wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = require(update.effective_user, "effective_user")
        if not _is_admin(user.id):
            await require(update.message, "message").reply_text(_not_authorised())
            return
        await handler(update, context)

    return wrapper


async def _notify_user(context: ContextTypes.DEFAULT_TYPE, user_id: int, *, approved: bool) -> None:
    """Best-effort DM telling a user their request's outcome, in their language."""
    with use_language(await language_of(user_id)):
        if approved:
            text = _(
                "✅ Your access has been approved!\n"
                "Use /enroll (or tap the button below) to save your personal data "
                "(ID, licence, plate), then /help to see all available commands."
            )
            reply_markup: InlineKeyboardMarkup | None = InlineKeyboardMarkup(
                [[InlineKeyboardButton(_("📝 Enroll your data"), callback_data="cmd:enroll")]]
            )
        else:
            text = _("❌ Your access request was denied.")
            reply_markup = None
    try:
        await context.bot.send_message(chat_id=user_id, text=text, reply_markup=reply_markup)
    except Exception:
        logger.warning("Could not DM user %s", user_id)


def _user_lines(users: list[db.UserRow]) -> str:
    return "\n".join(
        f"• {html.escape(u['first_name'] or '')} "
        f"(@{html.escape(u.get('username') or 'N/A')}) — <code>{u['user_id']}</code>"
        for u in users
    )


# ── Text commands ─────────────────────────────────────────────────────────────


@admin
async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/approve <user_id>"""
    message = require(update.message, "message")
    caller = require(update.effective_user, "effective_user")
    if not context.args:
        await message.reply_text(_("Usage: /approve <user_id>"))
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text(_invalid_user_id())
        return

    try:
        await db.set_user_status(target_id, "approved")
    except Exception as exc:
        logger.exception("Failed to approve user_id=%s", target_id)
        await message.reply_html(
            format_error(caller.id, _("⚠️ Something went wrong while approving that user."), exc)
        )
        return

    await message.reply_text(
        _("✅ User <code>{user_id}</code> approved.").format(user_id=target_id), parse_mode="HTML"
    )
    await _notify_user(context, target_id, approved=True)


@admin
async def deny_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/deny <user_id>"""
    message = require(update.message, "message")
    caller = require(update.effective_user, "effective_user")
    if not context.args:
        await message.reply_text(_("Usage: /deny <user_id>"))
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text(_invalid_user_id())
        return

    try:
        await db.set_user_status(target_id, "denied")
    except Exception as exc:
        logger.exception("Failed to deny user_id=%s", target_id)
        await message.reply_html(
            format_error(caller.id, _("⚠️ Something went wrong while denying that user."), exc)
        )
        return

    await message.reply_text(
        _("❌ User <code>{user_id}</code> denied.").format(user_id=target_id), parse_mode="HTML"
    )
    await _notify_user(context, target_id, approved=False)


@admin
async def pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pending — list users awaiting approval."""
    message = require(update.message, "message")
    users = await db.list_users_by_status("pending")
    if not users:
        await message.reply_text(_("No pending access requests."))
        return

    await message.reply_html(
        _("⏳ <b>Pending requests</b> (/approve &lt;id&gt; to approve):")
        + "\n\n"
        + _user_lines(users)
    )


@admin
async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/users — list all approved users."""
    message = require(update.message, "message")
    users = await db.list_users_by_status("approved")
    if not users:
        await message.reply_text(_("No approved users yet."))
        return

    await message.reply_html(_("✅ <b>Approved users:</b>") + "\n\n" + _user_lines(users))


@admin
async def debug_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/debug <user_id> — grant a user admin-level verbose error detail."""
    message = require(update.message, "message")
    if not context.args:
        await message.reply_text(_("Usage: /debug <user_id>"))
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text(_invalid_user_id())
        return

    config.add_debug_user(target_id)
    await message.reply_text(
        _("🐛 User {user_id} now gets verbose error detail.").format(user_id=target_id)
    )


@admin
async def undebug_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/undebug <user_id> — revoke verbose error detail from a user."""
    message = require(update.message, "message")
    if not context.args:
        await message.reply_text(_("Usage: /undebug <user_id>"))
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text(_invalid_user_id())
        return

    if config.remove_debug_user(target_id):
        await message.reply_text(
            _("🐛 User {user_id} no longer gets verbose error detail.").format(user_id=target_id)
        )
    else:
        await message.reply_text(
            _("ℹ️ User {user_id} wasn't in the debug list.").format(user_id=target_id)
        )


@admin
async def brief_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/brief [user_id] — run today's daily report for one user right now.

    Defaults to the calling admin's own profile when no user_id is given.
    Reuses the same report-building logic as the scheduled daily job
    (``send_user_report_now``), so results match what that user would get
    at the scheduled report time — minus the inter-user stagger.
    """
    message = require(update.message, "message")
    caller = require(update.effective_user, "effective_user")
    if context.args:
        try:
            target_id = int(context.args[0])
        except ValueError:
            await message.reply_text(_invalid_user_id())
            return
    else:
        target_id = caller.id

    try:
        user = await db.get_user(target_id)
        data = await db.get_report_target(target_id)
    except Exception as exc:
        logger.exception("Failed to load user/profile for user_id=%s", target_id)
        await message.reply_html(
            format_error(
                caller.id, _("⚠️ Something went wrong while loading that user's data."), exc
            )
        )
        return

    if not user or user["status"] != "approved":
        await message.reply_text(_("❌ That user is not approved."))
        return
    if data is None:
        await message.reply_text(_("❌ That user has no profile data saved."))
        return

    await message.reply_text(
        _("⏳ Running report for <code>{user_id}</code>…").format(user_id=target_id),
        parse_mode="HTML",
    )
    try:
        sent = await send_user_report_now(context, data)
    except Exception as exc:
        logger.exception("Failed to run report for user_id=%s", target_id)
        await message.reply_html(
            format_error(caller.id, _("⚠️ Something went wrong while running that report."), exc)
        )
        return

    if sent:
        await message.reply_text(
            _("✅ Report sent to <code>{user_id}</code>.").format(user_id=target_id),
            parse_mode="HTML",
        )
    else:
        await message.reply_text(
            _("ℹ️ Nothing to report for <code>{user_id}</code> right now.").format(
                user_id=target_id
            ),
            parse_mode="HTML",
        )


@admin
async def myip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/myip — show the public IP of the host running the bot."""
    message = require(update.message, "message")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get("https://api.ipify.org")
            resp.raise_for_status()
            ip = resp.text.strip()
        await message.reply_text(
            _("🌐 Public IP: <code>{ip}</code>").format(ip=ip), parse_mode="HTML"
        )
    except Exception as exc:
        logger.warning("Failed to fetch public IP: %s", exc)
        await message.reply_text(_("⚠️ Could not determine public IP."))


# ── Inline callback ───────────────────────────────────────────────────────────


async def approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the Approve / Deny inline buttons from access-request notifications."""
    query = require(update.callback_query, "callback_query")
    await query.answer()

    caller = require(update.effective_user, "effective_user")
    if not _is_admin(caller.id):
        await query.edit_message_text(_not_authorised())
        return

    try:
        action, target_id_str = (query.data or "").split(":", 1)
        target_id = int(target_id_str)
    except ValueError:
        await query.edit_message_text(_("⚠️ Malformed callback data."))
        return

    try:
        if action in ("approve", "deny"):
            await db.set_user_status(target_id, "approved" if action == "approve" else "denied")
    except Exception as exc:
        logger.exception("Failed to set status via callback for user_id=%s", target_id)
        await query.edit_message_text(
            format_error(caller.id, _("⚠️ Something went wrong processing that action."), exc),
            parse_mode="HTML",
        )
        return

    if action == "approve":
        await query.edit_message_text(
            _("✅ Approved user <code>{user_id}</code>.").format(user_id=target_id),
            parse_mode="HTML",
        )
        await _notify_user(context, target_id, approved=True)
    elif action == "deny":
        await query.edit_message_text(
            _("❌ Denied user <code>{user_id}</code>.").format(user_id=target_id),
            parse_mode="HTML",
        )
        await _notify_user(context, target_id, approved=False)
    else:
        await query.edit_message_text(_("⚠️ Unknown action."))
