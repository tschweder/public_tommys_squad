"""money — amounts in whole cents: parsing, formatting, percentages, splits.

Every amount in this package is an int of cents. Nothing here uses float.
"""
from __future__ import annotations

import re

_DE = re.compile(r"^(-)?(\d{1,3}(?:\.\d{3})*|\d+)(?:,(\d{1,2}))?$")


def parse_de(text: str) -> int:
    """'1.234,56' -> 123456, '-0,5' -> -50, '12' -> 1200."""
    if not isinstance(text, str):
        raise ValueError(f"not an amount: {text!r}")
    match = _DE.match(text.strip())
    if match is None:
        raise ValueError(f"not an amount: {text!r}")
    sign, whole, fraction = match.groups()
    cents = int(whole.replace(".", "")) * 100 + int((fraction or "0").ljust(2, "0"))
    return -cents if sign else cents


def format_de(cents: int) -> str:
    """123456 -> '1.234,56', -5 -> '-0,05'. No currency sign."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise ValueError(f"cents must be an int, got {cents!r}")
    sign = "-" if cents < 0 else ""
    whole, fraction = divmod(abs(cents), 100)
    grouped = f"{whole:,}".replace(",", ".")
    return f"{sign}{grouped},{fraction:02d}"


def format_eur(cents: int) -> str:
    """123456 -> '1.234,56 €'."""
    return f"{format_de(cents)} €"


def percent_of(cents: int, percent: int) -> int:
    """``percent`` % of ``cents``, rounded half away from zero to whole cents.

    150 at 19 % is 28.5 and gives 29; -150 gives -29.
    """
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise ValueError(f"percent must be an int in 0..100, got {percent!r}")
    magnitude = (abs(cents) * percent + 50) // 100
    return -magnitude if cents < 0 else magnitude


def allocate(cents: int, parts: int) -> list[int]:
    """Split ``cents`` into ``parts`` amounts that differ by at most one cent
    and add up to ``cents``; the first parts take the larger amounts.

    allocate(100, 3) == [34, 33, 33].
    """
    if isinstance(parts, bool) or not isinstance(parts, int) or parts < 1:
        raise ValueError(f"parts must be a positive int, got {parts!r}")
    base, rest = divmod(abs(cents), parts)
    split = [base + 1 if index < rest else base for index in range(parts)]
    return [-part for part in split] if cents < 0 else split
