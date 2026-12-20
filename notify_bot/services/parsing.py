"""
Turn API values into language-neutral codes.

Services return enums and structured values here rather than display text;
``notify_bot.labels`` turns those into translated labels when a message is
rendered.  Every parser falls back to the API's own (stripped) string when the
value isn't recognized, so a new value shows up raw in a message instead of
being dropped or raising.

The Bulgarian strings in this module are matched against API data. They are
not user-facing and must not be wrapped in ``_()``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

# ── Generic codes ─────────────────────────────────────────────────────────────


def parse_code[E: StrEnum](value: object, codes: Mapping[str, E]) -> E | str | None:
    """Look *value* up in *codes* (keys lowercased), or return it stripped if it's unknown.

    ``None`` and blank values return ``None``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return codes.get(text.lower(), text)


def codes_of[E: StrEnum](enum: type[E]) -> dict[str, E]:
    """A :func:`parse_code` table matching *enum*'s own values case-insensitively."""
    return {member.value.lower(): member for member in enum}


# ── Engine types ──────────────────────────────────────────────────────────────


class EngineType(StrEnum):
    PETROL = "petrol"
    DIESEL = "diesel"
    ELECTRIC = "electric"
    HYBRID = "hybrid"
    LPG = "lpg"
    CNG = "cng"


ENGINE_TYPES: dict[str, EngineType] = {
    "бензинов": EngineType.PETROL,
    "бензин": EngineType.PETROL,
    "дизелов": EngineType.DIESEL,
    "дизел": EngineType.DIESEL,
    "електрически": EngineType.ELECTRIC,
    "електро": EngineType.ELECTRIC,
    "хибрид": EngineType.HYBRID,
    "хибриден": EngineType.HYBRID,
    "газов": EngineType.LPG,
    "lpg": EngineType.LPG,
    "cng": EngineType.CNG,
}


def parse_engine(value: str | None) -> EngineType | str | None:
    """The engine type of a Bulgarian engine name, e.g. "Дизелов" -> ``EngineType.DIESEL``."""
    return parse_code(value, ENGINE_TYPES)


# ── Colors ────────────────────────────────────────────────────────────────────


class BaseColor(StrEnum):
    WHITE = "white"
    BLACK = "black"
    RED = "red"
    BLUE = "blue"
    SILVER = "silver"
    GRAY = "gray"
    GREEN = "green"
    YELLOW = "yellow"
    BROWN = "brown"
    ORANGE = "orange"
    VIOLET = "violet"
    PURPLE = "purple"
    PINK = "pink"
    BEIGE = "beige"
    GOLD = "gold"
    TURQUOISE = "turquoise"
    CREAM = "cream"
    BRONZE = "bronze"
    BURGUNDY = "burgundy"
    CHAMPAGNE = "champagne"
    GRAPHITE = "graphite"
    CHERRY = "cherry"
    PEARL = "pearl"
    KHAKI = "khaki"


class Shade(StrEnum):
    DARK = "dark"
    LIGHT = "light"


@dataclass(frozen=True, slots=True)
class Color:
    """A vehicle color, e.g. "тъмно син металик" -> dark blue, metallic."""

    base: BaseColor
    shade: Shade | None = None
    metallic: bool = False


# Bulgarian color adjectives agree with the noun, and the API isn't consistent
# about which form it returns, so each color lists (masculine, feminine, neuter, plural).
COLOR_FORMS: tuple[tuple[BaseColor, tuple[str, ...]], ...] = (
    (BaseColor.WHITE, ("бял", "бяла", "бяло", "бели")),
    (BaseColor.BLACK, ("черен", "черна", "черно", "черни")),
    (BaseColor.RED, ("червен", "червена", "червено", "червени")),
    (BaseColor.BLUE, ("син", "синя", "синьо", "сини")),
    (BaseColor.SILVER, ("сребрист", "сребриста", "сребристо", "сребристи")),
    (BaseColor.GRAY, ("сив", "сива", "сиво", "сиви")),
    (BaseColor.GREEN, ("зелен", "зелена", "зелено", "зелени")),
    (BaseColor.YELLOW, ("жълт", "жълта", "жълто", "жълти")),
    (BaseColor.BROWN, ("кафяв", "кафява", "кафяво", "кафяви")),
    (BaseColor.ORANGE, ("оранжев", "оранжева", "оранжево", "оранжеви")),
    (BaseColor.VIOLET, ("виолетов", "виолетова", "виолетово", "виолетови")),
    (BaseColor.PURPLE, ("лилав", "лилава", "лилаво", "лилави")),
    (BaseColor.PINK, ("розов", "розова", "розово", "розови")),
    (BaseColor.BEIGE, ("бежов", "бежова", "бежово", "бежови", "беж")),
    (
        BaseColor.GOLD,
        ("златист", "златиста", "златисто", "златисти", "златен", "златна", "злато"),
    ),
    (BaseColor.TURQUOISE, ("тюркоазен", "тюркоазена", "тюркоазено", "тюркоазени")),
    (BaseColor.CREAM, ("кремав", "кремава", "кремаво", "кремави")),
    (BaseColor.BRONZE, ("бронзов", "бронзова", "бронзово", "бронзови", "бронз")),
    (BaseColor.BURGUNDY, ("бордо",)),
    (BaseColor.CHAMPAGNE, ("шампанско",)),
    (BaseColor.GRAPHITE, ("графит", "графитен", "графитена", "графитено", "графитени")),
    (BaseColor.CHERRY, ("вишнев", "вишнева", "вишнево", "вишневи")),
    (BaseColor.PEARL, ("перлен", "перлена", "перлено", "перлени", "перла")),
    (BaseColor.KHAKI, ("каки",)),
)

COLORS: dict[str, BaseColor] = {form: color for color, forms in COLOR_FORMS for form in forms}

# "тъмно зелен", "тъмнозелен", "светло-сива" -> dark green, light gray.
_SHADES: dict[str, Shade] = {"тъмно": Shade.DARK, "светло": Shade.LIGHT}
_SHADE_RE = re.compile(r"^(тъмно|светло)[\s-]*(\S.*)$")

# "сив металик", "тъмно син - металик" -> ..., metallic.
_METALLIC_RE = re.compile(r"^(.+?)[\s-]+металик$")


def parse_color(value: str | None) -> Color | str | None:
    """Parse a Bulgarian color name, handling shade prefixes and "металик".

    Returns the original string when the base color isn't in ``COLORS``.
    """
    if not value:
        return None
    text = value.strip().lower()

    metallic = _METALLIC_RE.match(text)
    if metallic:
        text = metallic.group(1)

    shade = None
    shaded = _SHADE_RE.match(text)
    if shaded:
        shade, text = _SHADES[shaded.group(1)], shaded.group(2)

    base = COLORS.get(text)
    if base is None:
        return value
    return Color(base=base, shade=shade, metallic=bool(metallic))


# ── Emission classes ──────────────────────────────────────────────────────────

# "Клас на емисиите: Евро 0, Евро 1" -> "Евро 0, Евро 1".
_EMISSION_LABEL_RE = re.compile(r"^\s*клас\s+на\s+емисиите\s*:?\s*", re.IGNORECASE)
_EURO_RE = re.compile(r"^(?:евро|euro)\s*(\d+)$", re.IGNORECASE)


def parse_emission_classes(value: str | None) -> tuple[int | str, ...] | None:
    """The emission classes in a vignette API value, one per comma-separated part.

    A Euro class becomes its number; any other part is kept as-is, so one unknown
    class doesn't leave the rest (or the Bulgarian label) untranslated:
    "Клас на емисиите Евро 0, Евро 1" -> ``(0, 1)``; "Евро 5, EEV" -> ``(5, "EEV")``.
    """
    if not value:
        return None
    classes: list[int | str] = []
    for part in _EMISSION_LABEL_RE.sub("", value).split(","):
        part = part.strip()
        if not part:
            continue
        euro = _EURO_RE.match(part)
        classes.append(int(euro.group(1)) if euro else part)
    return tuple(classes) or None
