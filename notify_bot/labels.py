"""
Translated display labels for the codes services return.

Services parse API values into enums and structured values
(``notify_bot.services.parsing``); these functions render them in the current
language.  A value the bot doesn't recognize arrives as the API's raw string and
is shown unchanged, so a new API value is visible rather than lost.

Label tables are built inside each function, not at import time, so ``_()``
runs in the language of the message being rendered.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Mapping
from typing import Any

from notify_bot.i18n import _, current_language
from notify_bot.services.bgtoll import VignetteType
from notify_bot.services.boleron import ValidityType
from notify_bot.services.parsing import BaseColor, Color, EngineType, Shade
from notify_bot.services.sofiatraffic import StickerStatus, StickerType, Zone


def _label(value: str, labels: Mapping[Any, str]) -> str:
    """The translated label of a known code, or the raw API value as-is."""
    return labels.get(value, value)


# ── Sofia parking sticker ─────────────────────────────────────────────────────


def zone_label(zone: Zone | str | None) -> str:
    """Name of a parking zone, or a request to report a missing or unrecognized value.

    The result goes into HTML messages, so the API's raw value is escaped.
    """
    labels = {Zone.BLUE: _("Blue zone"), Zone.GREEN: _("Green zone")}
    if isinstance(zone, Zone):
        return labels[zone]
    reported = html.escape(zone or "") or _("No zone reported")
    return _("Unknown zone. Please report this value {value} to the admins").format(value=reported)


def sticker_type_label(sticker_type: StickerType | str) -> str:
    return _label(sticker_type, {StickerType.ANNUAL: _("Annual")})


def sticker_status_label(status: StickerStatus | str | None) -> str:
    if status is None:
        return _("Unknown")
    return _label(status, {StickerStatus.ACTIVE: _("Active")})


# ── Vignettes ─────────────────────────────────────────────────────────────────


def vignette_type_label(vignette_type: VignetteType | str) -> str:
    """The bgtoll.bg vignette type."""
    return _label(vignette_type, {VignetteType.ANNUAL: _("Annual")})


def validity_type_label(validity_type: ValidityType | str) -> str:
    """The boleron.bg vignette validity type."""
    return _label(validity_type, {ValidityType.ANNUAL: _("Annual")})


def emission_classes_label(classes: tuple[int, ...] | str) -> str:
    """Euro emission classes, e.g. ``(0, 1)`` -> "Euro 0, Euro 1"."""
    if isinstance(classes, str):
        return classes
    return ", ".join(_("Euro {n}").format(n=n) for n in classes)


# ── Vehicle data ──────────────────────────────────────────────────────────────


def engine_label(engine: EngineType | str) -> str:
    labels = {
        EngineType.PETROL: _("Petrol"),
        EngineType.DIESEL: _("Diesel"),
        EngineType.ELECTRIC: _("Electric"),
        EngineType.HYBRID: _("Hybrid"),
        EngineType.LPG: _("Gas/LPG"),
        EngineType.CNG: _("CNG"),
    }
    return _label(engine, labels)


def _base_color_label(color: BaseColor) -> str:
    labels = {
        BaseColor.WHITE: _("White"),
        BaseColor.BLACK: _("Black"),
        BaseColor.RED: _("Red"),
        BaseColor.BLUE: _("Blue"),
        BaseColor.SILVER: _("Silver"),
        BaseColor.GRAY: _("Gray"),
        BaseColor.GREEN: _("Green"),
        BaseColor.YELLOW: _("Yellow"),
        BaseColor.BROWN: _("Brown"),
        BaseColor.ORANGE: _("Orange"),
        BaseColor.VIOLET: _("Violet"),
        BaseColor.PURPLE: _("Purple"),
        BaseColor.PINK: _("Pink"),
        BaseColor.BEIGE: _("Beige"),
        BaseColor.GOLD: _("Gold"),
        BaseColor.TURQUOISE: _("Turquoise"),
        BaseColor.CREAM: _("Cream"),
        BaseColor.BRONZE: _("Bronze"),
        BaseColor.BURGUNDY: _("Burgundy"),
        BaseColor.CHAMPAGNE: _("Champagne"),
        BaseColor.GRAPHITE: _("Graphite"),
        BaseColor.CHERRY: _("Cherry"),
        BaseColor.PEARL: _("Pearl"),
        BaseColor.KHAKI: _("Khaki"),
    }
    return labels[color]


def color_label(color: Color | str) -> str:
    """A vehicle color, e.g. dark blue metallic -> "Dark Blue Metallic".

    Shade and finish are templates around the color name, so translators can
    reorder them ("Azul oscuro metalizado").
    """
    if isinstance(color, str):
        return color
    name = _base_color_label(color.base)
    if color.shade is Shade.DARK:
        name = _("Dark {color}").format(color=name)
    elif color.shade is Shade.LIGHT:
        name = _("Light {color}").format(color=name)
    if color.metallic:
        name = _("{color} Metallic").format(color=name)
    return name


# ── MVR obligations ───────────────────────────────────────────────────────────


def law_label(unit_group: int) -> str:
    """The law an MVR obligation group (``unitGroup``) falls under."""
    labels = {
        1: _("Road Traffic Act and/or Insurance Code"),
        2: _("Law for Bulgarian Personal Documents"),
    }
    return labels.get(unit_group) or _("Obligation group {n}").format(n=unit_group)


def document_type_label(document_type: str | None) -> str:
    """The kind of document behind a fine (``additionalData.documentType``)."""
    labels = {"TICKET": _("Ticket")}
    return labels.get(document_type or "") or _("Document")


# "чл. 21, ал. 2, т. 3 от ЗДвП": Bulgarian legal-citation abbreviations, matched
# against API data — the patterns are not display text.
_LEGAL_CITATION: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (
        re.compile(r"от\s+ЗДвП\b", re.IGNORECASE),
        lambda m: _("of the Road Traffic Act"),
    ),
    (re.compile(r"\bчл\.\s*(\d+\w*)"), lambda m: _("Art. {n}").format(n=m.group(1))),
    (re.compile(r"\bал\.\s*(\d+\w*)"), lambda m: _("para. {n}").format(n=m.group(1))),
    (re.compile(r"\bт\.\s*(\d+\w*)"), lambda m: _("item {n}").format(n=m.group(1))),
)


def breach_label(text: str) -> str:
    """An MVR ``breachOfOrder`` citation, with its abbreviations spelled out.

    Bulgarian readers get the citation as the MVR wrote it.  Any part that isn't
    a known abbreviation is left unchanged.
    """
    if current_language() == "bg":
        return text
    for pattern, replace in _LEGAL_CITATION:
        text = pattern.sub(replace, text)
    return text
