"""Static checks on how modules use the gettext ``_()`` (notify_bot/i18n.py)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from babel.messages.pofile import read_po

_PACKAGE = Path(__file__).resolve().parent.parent / "notify_bot"


def _modules_importing_gettext() -> list[Path]:
    paths = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "notify_bot.i18n"
                and any(alias.name == "_" for alias in node.names)
            ):
                paths.append(path)
                break
    return paths


@pytest.mark.parametrize(
    "path", _modules_importing_gettext(), ids=lambda p: str(p.relative_to(_PACKAGE))
)
def test_gettext_is_never_shadowed(path: Path) -> None:
    """``_`` as a throwaway name (``for _, x in ...``) would replace the translator."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    shadowing = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "_" and isinstance(node.ctx, ast.Store)
    ]
    assert shadowing == [], f"`_` is assigned on line(s) {shadowing}"


@pytest.mark.parametrize(
    "path", _modules_importing_gettext(), ids=lambda p: str(p.relative_to(_PACKAGE))
)
def test_gettext_is_called_with_a_literal(path: Path) -> None:
    """The catalog is keyed by the literal text, so ``_(f"...")`` or ``_(var)`` is never found."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_"
        and not (
            len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        )
    ]
    assert bad == [], f"_() needs one string literal on line(s) {bad}"


# ── Catalogs ───────────────────────────────────────────────────────────────────

_LOCALE = _PACKAGE / "locale"
_PLACEHOLDER = re.compile(r"\{(\w*)\}")


def _catalogs() -> list[Path]:
    return sorted(_LOCALE.glob("*/LC_MESSAGES/notify_bot.po"))


def test_every_language_has_a_catalog() -> None:
    from notify_bot.i18n import LANGUAGES

    have = {path.parent.parent.name for path in _catalogs()}
    assert have == set(LANGUAGES) - {"en"}


@pytest.mark.parametrize("path", _catalogs(), ids=lambda p: p.parent.parent.name)
def test_translations_keep_the_placeholders(path: Path) -> None:
    """An unknown {placeholder} makes .format() raise; a dropped one loses data.

    Plural forms may drop one ("one offer" for ``{n} offer``), but never add one.
    """
    with path.open("rb") as f:
        catalog = read_po(f)
    bad = []
    for message in catalog:
        if not message.id or not message.string:
            continue  # the header, or not translated yet (falls back to English)
        plural = isinstance(message.id, tuple)
        ids = message.id if plural else (message.id,)
        strings = message.string if isinstance(message.string, tuple) else (message.string,)
        expected = set(_PLACEHOLDER.findall(ids[-1]))
        for string in strings:
            found = set(_PLACEHOLDER.findall(string))
            if string and (found - expected if plural else found != expected):
                bad.append(ids[0])
    assert bad == []
