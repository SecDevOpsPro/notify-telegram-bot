"""
Message translation via gettext.

Every user-facing string goes through :func:`_` (or :func:`ngettext` when it
depends on a count).  The language is per request, not per process: it lives in
a context variable that :func:`use_language` sets for the duration of one update
or one user's daily report, so concurrent handlers never see each other's.

Catalogs are compiled ``.mo`` files under ``notify_bot/locale/<lang>/LC_MESSAGES``,
built from the ``.po`` files there by ``mise run i18n-compile``.  A language
without one falls back to the English source strings.

A user's language is what they picked with /language, else their Telegram app's
language when the bot supports it, else ``config.DEFAULT_LANGUAGE``
(see :func:`resolve_language`).

Use named placeholders and format *after* translating, never an f-string inside
``_()`` — the catalog is looked up by the literal text, and translators may need
to reorder the placeholders::

    _("Plate {plate} has {n} fines").format(plate=plate, n=n)
"""

from __future__ import annotations

import functools
import gettext
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from notify_bot import config

DOMAIN = "notify_bot"
LOCALE_DIR = Path(__file__).parent / "locale"

#: The languages a user can choose, by code, each named in its own language.
LANGUAGES: dict[str, str] = {
    "en": "English",
    "bg": "Български",
    "es": "Español",
}

if config.DEFAULT_LANGUAGE not in LANGUAGES:
    raise ValueError(
        f"Invalid DEFAULT_LANGUAGE={config.DEFAULT_LANGUAGE!r}. "
        f"Expected one of {sorted(LANGUAGES)}."
    )

_language: ContextVar[str] = ContextVar("language", default=config.DEFAULT_LANGUAGE)


@functools.cache
def _catalog(language: str) -> gettext.NullTranslations:
    return gettext.translation(DOMAIN, LOCALE_DIR, languages=[language], fallback=True)


def resolve_language(chosen: str | None, telegram_code: str | None = None) -> str:
    """The language to talk to a user in.

    *chosen* is their stored /language choice; *telegram_code* is their Telegram
    app's IETF tag (``"es"``, ``"pt-br"``), used when they haven't chosen one.
    """
    if chosen is not None and chosen in LANGUAGES:
        return chosen
    detected = supported_language(telegram_code)
    return detected or config.DEFAULT_LANGUAGE


def supported_language(telegram_code: str | None) -> str | None:
    """The supported language matching a Telegram ``language_code``, if any."""
    base = (telegram_code or "").split("-")[0].lower()
    return base if base in LANGUAGES else None


def current_language() -> str:
    """The language messages are being rendered in right now."""
    return _language.get()


def set_language(language: str) -> None:
    """Render messages in *language* for the rest of the current update.

    For the per-update pre-handler: PTB runs each update in its own task, so the
    setting can't leak into another update.  Elsewhere prefer :func:`use_language`.
    """
    _language.set(language)


@contextmanager
def use_language(language: str) -> Iterator[None]:
    """Render messages in *language* inside the ``with`` block."""
    token = _language.set(language)
    try:
        yield
    finally:
        _language.reset(token)


def _(message: str) -> str:
    """Translate *message* into the current language."""
    return _catalog(_language.get()).gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    """Translate the form of *singular*/*plural* that fits *n* in the current language."""
    return _catalog(_language.get()).ngettext(singular, plural, n)
