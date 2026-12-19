"""
Phase-aware /help menu — inline keyboard buttons instead of a static command list.

- ``get_user_phase()`` resolves the caller's status (approved/enrolled/admin),
  the same way ``common.start()`` already does.
- ``build_help_keyboard()`` picks which button blocks to show for that phase.
- ``menu_callback()`` is the single CallbackQueryHandler for every "cmd:<name>"
  tap; it re-dispatches to the *same* handler function the matching /<name>
  command already uses, via a small Update stand-in that points
  `.message` / `.effective_message` at the tapped message (a real
  callback-query Update carries no top-level `.message`, which is what those
  handlers read from).

"cmd:enroll" is deliberately not in the dispatch table here — the /enroll
wizard is a ConversationHandler and needs PTB's own conversation tracking, so
it's wired as an extra entry point on that handler instead (see enroll.py).
"""

from __future__ import annotations

import logging
from typing import Literal, TypedDict, cast

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

from notify_bot import config, db
from notify_bot.i18n import _
from notify_bot.updates import HandlerCallback, require

logger = logging.getLogger(__name__)

_NOOP = "noop"


#: A user's DB status, or ``"unknown"`` for someone the bot has never seen.
type PhaseStatus = db.UserStatus | Literal["unknown"]


class MenuPhase(TypedDict):
    """Where the caller stands — decides which /help buttons they get."""

    status: PhaseStatus
    is_approved: bool
    has_profile: bool
    is_admin: bool


def _dispatch_table() -> dict[str, HandlerCallback[None]]:
    # Imported lazily (rather than at module load) to avoid a circular import:
    # common.py imports this module to build the /help keyboard, and some of
    # these handler modules import from common.py.
    from notify_bot.handlers.admin import brief_cmd, myip_cmd, pending_cmd, users_cmd
    from notify_bot.handlers.alerts import alerts_command
    from notify_bot.handlers.common import list_commands_command, request_access
    from notify_bot.handlers.enroll import myinfo_command, unenroll_command
    from notify_bot.handlers.eur import eur_command
    from notify_bot.handlers.language import language_command
    from notify_bot.handlers.obligations import (
        clamp_command,
        driver_command,
        fines_command,
        gtp_command,
        mtpl_command,
        plate_command,
        sticker_command,
        vehicle_command,
        vignette_command,
    )
    from notify_bot.handlers.vehicles import vehicles_command

    return {
        "list_commands": list_commands_command,
        "request": request_access,
        "change": eur_command,
        "myinfo": myinfo_command,
        "unenroll": unenroll_command,
        "driver": driver_command,
        "plate": plate_command,
        "vignette": vignette_command,
        "sticker": sticker_command,
        "clamp": clamp_command,
        "gtp": gtp_command,
        "mtpl": mtpl_command,
        "fines": fines_command,
        "vehicle": vehicle_command,
        "vehicles": vehicles_command,
        "alerts": alerts_command,
        "language": language_command,
        "pending": pending_cmd,
        "users": users_cmd,
        "myip": myip_cmd,
        "brief": brief_cmd,
    }


# ── Phase resolution ─────────────────────────────────────────────────────────


async def get_user_phase(user_id: int) -> MenuPhase:
    """Resolve the caller's phase: approval status, enrollment, admin-ness."""
    record = await db.get_user(user_id)
    status: PhaseStatus = record["status"] if record else "unknown"
    is_approved = status == "approved"

    has_profile = False
    if is_approved:
        profile = await db.get_profile(user_id)
        has_profile = bool(
            profile
            and any(
                profile.get(field) for field in ("national_id", "driving_licence", "vehicle_plate")
            )
        )

    return {
        "status": status,
        "is_approved": is_approved,
        "has_profile": has_profile,
        "is_admin": config.is_admin(user_id),
    }


# ── Keyboard construction ────────────────────────────────────────────────────


def _header(text: str) -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text, callback_data=_NOOP)]


def _row(*pairs: tuple[str, str]) -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(label, callback_data=f"cmd:{cmd}") for label, cmd in pairs]


def all_commands_row() -> list[InlineKeyboardButton]:
    """The "📜 All commands" button — shared by /help's own keyboard and by
    /start, so every entry point offers a way to reach the full static
    command reference (see handlers/common.py's list_commands_command)."""
    return [InlineKeyboardButton(_("📜 All commands"), callback_data="cmd:list_commands")]


def build_help_keyboard(phase: MenuPhase) -> InlineKeyboardMarkup:
    """Build the phase-appropriate inline keyboard shown under /help.

    Status (approved / enrolled) and role (admin) are independent axes: an
    admin who hasn't been DB-approved or hasn't run /enroll still gets the
    admin block, since admin commands are gated on `config.is_admin()` alone
    (see handlers/admin.py's `admin` decorator), not on approval/enrollment.
    """
    rows: list[list[InlineKeyboardButton]] = []

    if not phase["is_approved"]:
        rows.append(_row((_("📨 Request access"), "request"), (_("💱 Exchange rates"), "change")))
        rows.append(_row((_("🌐 Language"), "language")))
    elif not phase["has_profile"]:
        rows.append(_row((_("📝 Enroll"), "enroll"), (_("🗑 Unenroll"), "unenroll")))
        rows.append(_row((_("💱 Exchange rates"), "change"), (_("🌐 Language"), "language")))
    else:
        rows.append(_header(_("🚗 Vehicle checks")))
        # Roughly the order of the daily report's sections (scheduler.jobs._build_report).
        rows.append(_row((_("🚨 Fines"), "fines"), (_("🚗 Driver"), "driver")))
        rows.append(_row((_("🚙 Plate"), "plate"), (_("🧾 GTP"), "gtp")))
        rows.append(_row((_("🛡 MTPL"), "mtpl"), (_("🛣 Vignette"), "vignette")))
        rows.append(_row((_("🔒 Clamp"), "clamp"), (_("🅿 Sticker"), "sticker")))
        rows.append(_header(_("⚙️ Account")))
        rows.append(_row((_("🚘 My vehicles"), "vehicles"), (_("🚗 Vehicle data"), "vehicle")))
        # "cmd:enroll" re-runs the /enroll wizard, which then only updates personal data.
        rows.append(_row((_("📝 Update info"), "enroll"), (_("🗑 Unenroll"), "unenroll")))
        rows.append(_row((_("👤 My info"), "myinfo"), (_("💱 Exchange rates"), "change")))
        rows.append(_row((_("🔔 Alerts"), "alerts"), (_("🌐 Language"), "language")))

    if phase["is_admin"]:
        rows.append(_header(_("🛠 Admin")))
        rows.append(_row((_("✅ Pending"), "pending"), (_("👥 Users"), "users")))
        rows.append(_row((_("🌐 My IP"), "myip"), (_("📋 Brief"), "brief")))

    rows.append(all_commands_row())

    return InlineKeyboardMarkup(rows)


# ── Callback dispatch ────────────────────────────────────────────────────────


class _ButtonUpdate:
    """Minimal Update stand-in so /command handlers can run from a button tap.

    Handlers reply via `.message` / `.effective_message`. For a real command
    update those hold the incoming message; for a callback-query update PTB
    leaves the top-level `.message` as None (the tapped message lives at
    `.callback_query.message` instead), so passing the raw Update straight
    into e.g. driver_command would crash on `update.message.reply_html`.
    Pointing both at the tapped message lets every existing handler be reused
    unmodified.
    """

    def __init__(self, update: Update, message: Message) -> None:
        self.effective_user = update.effective_user
        self.effective_chat = update.effective_chat
        self.message = message
        self.effective_message = message


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Dispatch every "cmd:<name>" button tap on the /help menu to its handler."""
    query = require(update.callback_query, "callback_query")

    # "cmd:<name>" or "cmd:<name>:<arg>" — the optional arg becomes the command's argument.
    rest = (query.data or "").partition(":")[2]
    action, _sep, arg = rest.partition(":")
    handler = _dispatch_table().get(action)
    if handler is None:
        logger.warning("Unknown menu button callback_data=%s", query.data)
        await query.answer()
        return

    # An old enough message is reported by Telegram as inaccessible: it has an id
    # but no content, and none of the reply_* methods the handlers rely on. A query
    # can be answered only once, so this check comes before the plain answer().
    message = query.message
    if not isinstance(message, Message):
        logger.warning("Menu button tapped on an inaccessible message: %s", query.data)
        await query.answer(_("This menu has expired. Send /help again."), show_alert=True)
        return

    await query.answer()
    context.args = [arg] if arg else []
    # _ButtonUpdate only implements the attributes handlers read (see its docstring),
    # so it is not a real Update — hence the cast at this one hand-off point.
    await handler(cast(Update, _ButtonUpdate(update, message)), context)


async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Section-header buttons are visual only — just clear the loading spinner."""
    await require(update.callback_query, "callback_query").answer()


def register(application: Application) -> None:
    """Register the menu's callback handlers.

    Must be added *after* the /enroll ConversationHandler so its own
    "cmd:enroll" entry point (a more specific match) claims that callback
    first — same ordering rule as the existing CommandHandlers.
    """
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^cmd:"))
    application.add_handler(CallbackQueryHandler(noop_callback, pattern=f"^{_NOOP}$"))
