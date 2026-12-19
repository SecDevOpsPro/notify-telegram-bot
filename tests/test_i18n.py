"""Static checks on how modules use the gettext ``_()`` (notify_bot/i18n.py)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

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
