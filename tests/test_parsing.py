"""Tests for parsing API values into codes (services/parsing.py) and their labels (labels.py)."""

from __future__ import annotations

import pytest

from notify_bot import labels
from notify_bot.i18n import use_language
from notify_bot.services.parsing import (
    COLOR_FORMS,
    COLORS,
    BaseColor,
    Color,
    EngineType,
    Shade,
    parse_code,
    parse_color,
    parse_emission_classes,
    parse_engine,
)
from notify_bot.services.sofiatraffic import StickerStatus, Zone

# ── parse_code ─────────────────────────────────────────────────────────────────


def test_parse_code_matches_case_insensitively_and_strips() -> None:
    assert parse_code("  Синя Зона ", {"синя зона": Zone.BLUE}) is Zone.BLUE


def test_parse_code_unknown_value_is_returned_raw() -> None:
    assert parse_code(" EXPIRED ", {"active": StickerStatus.ACTIVE}) == "EXPIRED"


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_parse_code_empty_returns_none(raw: str | None) -> None:
    assert parse_code(raw, {"active": StickerStatus.ACTIVE}) is None


# ── colors ─────────────────────────────────────────────────────────────────────


def test_parse_color_returns_structured_color() -> None:
    assert parse_color("тъмно син - металик") == Color(
        base=BaseColor.BLUE, shade=Shade.DARK, metallic=True
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # every gender / plural form of a color
        ("червен", "Red"),
        ("червена", "Red"),
        ("червено", "Red"),
        ("червени", "Red"),
        ("бяла", "White"),
        ("синя", "Blue"),
        # case and surrounding whitespace are ignored
        ("  СИВ ", "Gray"),
        ("Кафява", "Brown"),
        # shade prefixes, joined, spaced or hyphenated, on any gender form
        ("тъмносин", "Dark Blue"),
        ("тъмносиньо", "Dark Blue"),
        ("тъмно зелен", "Dark Green"),
        ("светло-сива", "Light Gray"),
        ("тъмночервен", "Dark Red"),
        # metallic suffix, alone or combined with a shade
        ("сив металик", "Gray Metallic"),
        ("тъмно син - металик", "Dark Blue Metallic"),
        # colors that used to be missing
        ("лилаво", "Purple"),
        ("розов", "Pink"),
        ("бордо", "Burgundy"),
        ("злато", "Gold"),
    ],
)
def test_color_label_known(raw: str, expected: str) -> None:
    color = parse_color(raw)
    assert color is not None
    assert labels.color_label(color) == expected


@pytest.mark.parametrize("raw", ["нещо друго", "тъмно", "металик", "тъмно нещо", "Unknown"])
def test_unknown_color_is_returned_unchanged(raw: str) -> None:
    assert parse_color(raw) == raw
    assert labels.color_label(raw) == raw


@pytest.mark.parametrize("raw", [None, ""])
def test_parse_color_empty_returns_none(raw: str | None) -> None:
    assert parse_color(raw) is None


def test_color_forms_have_no_duplicate_spellings() -> None:
    forms = [form for _, group in COLOR_FORMS for form in group]
    assert len(forms) == len(set(forms)) == len(COLORS)


def test_every_base_color_has_a_label() -> None:
    for color in BaseColor:
        assert labels.color_label(Color(base=color))


# ── engine types ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Бензинов", "Petrol"),
        ("бензин", "Petrol"),
        ("ДИЗЕЛОВ", "Diesel"),
        ("хибриден", "Hybrid"),
        ("LPG", "Gas/LPG"),
        ("нещо друго", "нещо друго"),
    ],
)
def test_engine_label(raw: str, expected: str) -> None:
    engine = parse_engine(raw)
    assert engine is not None
    assert labels.engine_label(engine) == expected


def test_parse_engine_returns_code() -> None:
    assert parse_engine("Дизелов") is EngineType.DIESEL


def test_parse_engine_empty_returns_none() -> None:
    assert parse_engine(None) is None
    assert parse_engine("") is None


# ── breach citations ───────────────────────────────────────────────────────────


def test_breach_label_expands_common_abbreviations() -> None:
    assert (
        labels.breach_label("чл. 21, ал. 2, от ЗДвП") == "Art. 21, para. 2, of the Road Traffic Act"
    )


def test_breach_label_item_abbreviation() -> None:
    assert labels.breach_label("чл. 137, ал. 1, т. 2") == "Art. 137, para. 1, item 2"


def test_breach_label_leaves_unrecognized_text_untouched() -> None:
    assert labels.breach_label("some other text") == "some other text"


def test_breach_label_is_unchanged_for_bulgarian_readers() -> None:
    with use_language("bg"):
        assert labels.breach_label("чл. 21, ал. 2, от ЗДвП") == "чл. 21, ал. 2, от ЗДвП"


# ── emission classes ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Клас на емисиите Евро 0, Евро 1, Евро 2", (0, 1, 2)),
        ("Клас на емисиите: Евро 6", (6,)),
        ("евро 4", (4,)),
        ("Euro 5", (5,)),
        ("EEV", ("EEV",)),
        # An unknown class must not leave the Bulgarian label or the known ones raw.
        ("Клас на емисиите Евро 5, EEV", (5, "EEV")),
        ("Клас на емисиите", None),
        (None, None),
        ("", None),
        ("  ", None),
    ],
)
def test_parse_emission_classes(raw: str | None, expected: tuple[int | str, ...] | None) -> None:
    assert parse_emission_classes(raw) == expected


def test_emission_classes_label() -> None:
    assert labels.emission_classes_label((0, 1, 2)) == "Euro 0, Euro 1, Euro 2"
    assert labels.emission_classes_label((5, "EEV")) == "Euro 5, EEV"
