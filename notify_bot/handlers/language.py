"""
/language — choose the language the bot talks to you in.

Public (like /start): pending and unknown users can pick a language before
they're approved.  The choice is stored in ``users.language``.

:func:`apply_user_language` runs before every other handler (group -1) and sets
the language of the update being handled — see ``i18n.resolve_language``.

Callback: "lang:<code>".
"""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, ContextTypes, TypeHandler

from notify_bot import db, i18n
from notify_bot.errors import format_error
from notify_bot.i18n import _
from notify_bot.updates import require

__all__ = [
    "apply_user_language",
    "build_language_button_handler",
    "build_language_pre_handler",
    "language_command",
    "language_for",
    "language_of",
]

logger = logging.getLogger(__name__)

_CALLBACK_PREFIX = "lang:"

#: Stored languages by user ID, so the pre-handler doesn't query the DB on every
#: update.  Only users who have one are cached: a missing language can still be
#: filled in (``upsert_user`` saves the Telegram language of a new user), so it's
#: looked up again each time — which also keeps strangers out of this dict.  Once
#: stored, only :func:`language_button` changes a language, and it updates this.
_chosen: dict[int, str] = {}


async def _chosen_language(user_id: int) -> str | None:
    if user_id in _chosen:
        return _chosen[user_id]
    chosen = await db.get_user_language(user_id)
    if chosen is not None:
        _chosen[user_id] = chosen
    return chosen


async def language_for(user: User) -> str:
    """The language to talk to *user* in."""
    try:
        chosen = await _chosen_language(user.id)
    except Exception:
        # A DB failure must not stop the update; it just isn't in their language.
        logger.exception("Could not read the language of user_id=%s", user.id)
        chosen = None
    return i18n.resolve_language(chosen, user.language_code)


async def language_of(user_id: int) -> str:
    """The language to message *user_id* in when they aren't the sender (e.g. the admin).

    Without their Telegram app language at hand, an unchosen language is the default.
    """
    try:
        chosen = await _chosen_language(user_id)
    except Exception:
        logger.exception("Could not read the language of user_id=%s", user_id)
        chosen = None
    return i18n.resolve_language(chosen)


async def apply_user_language(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pre-handler: render everything for this update in the sender's language."""
    if isinstance(update, Update) and update.effective_user:
        i18n.set_language(await language_for(update.effective_user))


def build_language_pre_handler() -> TypeHandler[Update, ContextTypes.DEFAULT_TYPE, None]:
    """The pre-handler; register it in group -1 so it runs before every other handler."""
    return TypeHandler(Update, apply_user_language)


def _keyboard(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ {name}" if code == current else name,
                    callback_data=f"{_CALLBACK_PREFIX}{code}",
                )
            ]
            for code, name in i18n.LANGUAGES.items()
        ]
    )


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the languages to choose from, the current one ticked."""
    message = require(update.effective_message, "effective_message")
    await message.reply_text(
        _("🌐 Choose your language:"), reply_markup=_keyboard(i18n.current_language())
    )


async def language_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save the tapped language and confirm it — in that language."""
    query = require(update.callback_query, "callback_query")
    user = require(update.effective_user, "effective_user")
    code = (query.data or "").removeprefix(_CALLBACK_PREFIX)
    if code not in i18n.LANGUAGES:
        logger.warning("Unknown language callback_data=%s", query.data)
        await query.answer()
        return

    try:
        await db.set_user_language(
            user.id, code, username=user.username, first_name=user.first_name
        )
    except Exception as exc:
        logger.exception("Failed to save language %s for user_id=%s", code, user.id)
        await query.answer()
        await query.edit_message_text(
            format_error(user.id, _("⚠️ Could not save your language. Please try again."), exc),
            parse_mode="HTML",
        )
        return
    _chosen[user.id] = code
    i18n.set_language(code)

    await query.answer()
    try:
        await query.edit_message_text(
            _("✅ Language set to {language}.").format(language=i18n.LANGUAGES[code]),
            reply_markup=_keyboard(code),
        )
    except BadRequest:
        # Unchanged (the ticked language tapped again) or too old to edit — the
        # choice itself was still saved.
        logger.debug("Could not refresh the /language message", exc_info=True)


def build_language_button_handler() -> CallbackQueryHandler[ContextTypes.DEFAULT_TYPE, None]:
    return CallbackQueryHandler(language_button, pattern=f"^{_CALLBACK_PREFIX}")
