"""
Recognize a Bulgarian EGN (personal number) among saved national IDs.

A national ID may also be an LNCH (foreigner's personal number), which is
10 digits too, so the digit count alone doesn't tell them apart: an EGN
also encodes a valid birth date and ends in a checksum digit.
"""

from __future__ import annotations

from datetime import date

_WEIGHTS = (2, 4, 8, 5, 10, 9, 7, 3, 6)


def is_egn(value: str | None) -> bool:
    """True if *value* is a well-formed EGN: 10 digits, a real birth date and a valid checksum."""
    if not value or len(value) != 10 or not value.isdigit():
        return False
    digits = [int(c) for c in value]
    year, month, day = int(value[0:2]), int(value[2:4]), int(value[4:6])
    if month > 40:  # born 2000-2099
        year, month = 2000 + year, month - 40
    elif month > 20:  # born 1800-1899
        year, month = 1800 + year, month - 20
    else:
        year += 1900
    try:
        date(year, month, day)
    except ValueError:
        return False
    checksum = sum(d * w for d, w in zip(digits, _WEIGHTS, strict=False)) % 11
    return digits[9] == checksum % 10
