"""Tests for /language and the per-update language (handlers/language.py, i18n.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Update
from telegram.error import BadRequest

from notify_bot import db, i18n
from notify_bot.handlers import language
from notify_bot.handlers.language import apply_user_language, language_button, language_command
from notify_bot.i18n import resolve_language, use_language

UID = 7


@pytest.fixture(autouse=True)
async def _db(tmp_db):
    await db.init_db()
    language._chosen.clear()
    yield
    language._chosen.clear()


def _update(*, telegram_code: str | None = None, data: str | None = None) -> MagicMock:
    update = MagicMock(spec=Update)
    update.effective_user.id = UID
    update.effective_user.username = "user"
    update.effective_user.first_name = "User"
    update.effective_user.language_code = telegram_code
    update.effective_message.reply_text = AsyncMock()
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    return update


def _buttons(markup) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


# ── resolve_language ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("chosen", "telegram_code", "expected"),
    [
        ("bg", "es", "bg"),  # a choice beats the Telegram app language
        (None, "es", "es"),
        (None, "es-CU", "es"),  # region tags are reduced to the language
        (None, "pt-br", "en"),  # unsupported -> default
        (None, None, "en"),
        ("xx", None, "en"),  # a stored code no longer supported -> default
    ],
)
def test_resolve_language(chosen, telegram_code, expected):
    assert resolve_language(chosen, telegram_code) == expected


def test_use_language_restores_the_previous_language():
    with use_language("bg"):
        assert i18n.current_language() == "bg"
        with use_language("es"):
            assert i18n.current_language() == "es"
        assert i18n.current_language() == "bg"
    assert i18n.current_language() == "en"


# ── pre-handler ────────────────────────────────────────────────────────────────


async def _language_after_pre_handler(update: MagicMock) -> str:
    with use_language("en"):  # undo set_language() once the test is done
        await apply_user_language(update, MagicMock())
        return i18n.current_language()


async def test_pre_handler_uses_the_telegram_language_until_one_is_chosen():
    assert await _language_after_pre_handler(_update(telegram_code="es")) == "es"


async def test_pre_handler_prefers_the_chosen_language():
    await db.set_user_language(UID, "bg", username="user", first_name="User")
    assert await _language_after_pre_handler(_update(telegram_code="es")) == "bg"


async def test_pre_handler_does_not_remember_users_without_a_language():
    await _language_after_pre_handler(_update(telegram_code="es"))
    assert UID not in language._chosen


async def test_language_saved_after_the_first_update_is_used_for_messages_to_the_user():
    """A new user's first update runs the pre-handler before /start saves their
    Telegram language; the approval message must still be in that language."""
    await _language_after_pre_handler(_update(telegram_code="es"))
    await db.upsert_user(UID, "user", "User", "es")

    assert await language.language_of(UID) == "es"


async def test_pre_handler_falls_back_when_the_db_fails():
    with patch.object(db, "get_user_language", AsyncMock(side_effect=RuntimeError("db down"))):
        assert await _language_after_pre_handler(_update(telegram_code="es")) == "es"


# ── /language ──────────────────────────────────────────────────────────────────


async def test_language_command_offers_every_language_and_ticks_the_current_one():
    update = _update()
    with use_language("es"):
        await language_command(update, MagicMock())

    markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
    assert _buttons(markup) == [
        ("English", "lang:en"),
        ("Български", "lang:bg"),
        ("✅ Español", "lang:es"),
    ]


async def test_choosing_a_language_saves_it_and_updates_the_cache():
    update = _update(data="lang:bg")
    with use_language("en"):
        await language_button(update, MagicMock())
        assert i18n.current_language() == "bg"  # the confirmation is rendered in it

    assert await db.get_user_language(UID) == "bg"
    assert language._chosen[UID] == "bg"
    kwargs = update.callback_query.edit_message_text.await_args
    assert "Български" in kwargs.args[0]
    assert ("✅ Български", "lang:bg") in _buttons(kwargs.kwargs["reply_markup"])


async def test_choosing_a_language_registers_an_unknown_user_as_pending():
    with use_language("en"):
        await language_button(_update(data="lang:es"), MagicMock())

    user = await db.get_user(UID)
    assert user is not None
    assert user["status"] == "pending"
    assert user["language"] == "es"


async def test_tapping_the_current_language_again_is_not_an_error():
    """Telegram rejects an identical edit ("not modified"); the tap must still succeed."""
    update = _update(data="lang:es")
    update.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    with use_language("es"):
        await language_button(update, MagicMock())

    update.callback_query.answer.assert_awaited_once()
    assert await db.get_user_language(UID) == "es"


async def test_unknown_language_callback_is_ignored():
    update = _update(data="lang:xx")
    await language_button(update, MagicMock())

    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_not_awaited()
    assert await db.get_user_language(UID) is None
