"""
Message translation via gettext.

Every user-facing string goes through :func:`_` (or :func:`ngettext` when it
depends on a count).  The language is per request, not per process: it lives in
a context variable that :func:`use_language` sets for the duration of one update
or one user's daily report, so concurrent handlers never see each other's.

Catalogs are compiled ``.mo`` files under ``notify_bot/locale/<lang>/LC_MESSAGES``.
A language without one falls back to the English source strings.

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

DOMAIN = "notify_bot"
LOCALE_DIR = Path(__file__).parent / "locale"

#: The language of the source strings, used when none is set.
DEFAULT_LANGUAGE = "en"

_language: ContextVar[str] = ContextVar("language", default=DEFAULT_LANGUAGE)


@functools.cache
def _catalog(language: str) -> gettext.NullTranslations:
    return gettext.translation(DOMAIN, LOCALE_DIR, languages=[language], fallback=True)


def current_language() -> str:
    """The language messages are being rendered in right now."""
    return _language.get()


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
