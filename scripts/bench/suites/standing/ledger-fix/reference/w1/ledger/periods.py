"""periods — calendar months, and closing one."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .accounts import EQUITY

_PERIOD = re.compile(r"^(\d{4})-(\d{2})$")


@dataclass(frozen=True, order=True)
class Period:
    year: int
    month: int

    def __post_init__(self):
        if not 1 <= self.month <= 12:
            raise ValueError(f"a month is 1..12, got {self.month}")

    @property
    def start(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def end(self) -> date:
        """The period's last day."""
        if self.month == 12:
            return date(self.year, 12, 31)
        return date(self.year, self.month + 1, 1) - timedelta(days=1)

    def __str__(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"


def parse(text: str) -> Period:
    match = _PERIOD.match(text or "")
    if match is None:
        raise ValueError(f"a period is written YYYY-MM, got {text!r}")
    return Period(int(match.group(1)), int(match.group(2)))


def period_of(day: date) -> Period:
    return Period(day.year, day.month)


@dataclass(frozen=True)
class Closing:
    period: Period
    result_cents: int  # income minus expenses in EUR; a profit is positive
    entry: object  # the closing entry, or None when there was nothing to close


def close_period(journal, period: Period) -> Closing:
    """Close ``period``: book every income and expense account's balance of
    the period to the equity account, then refuse further entries in it."""
    if period in journal.closed:
        raise ValueError(f"period {period} is already closed")
    lines, result = [], 0
    for currency in journal.currencies():
        own = []
        for account in journal.chart.of_kind("income", "expense"):
            balance = journal.balance(account.code, until=period.end,
                                      start=period.start, currency=currency)
            if balance:
                own.append((account.code, -balance, currency))
        total = sum(cents for _code, cents, _currency in own)
        if own:
            lines += own + [(EQUITY, -total, currency)]
        if currency == "EUR":
            result = total
    entry = None
    if lines:
        entry = journal.post(period.end, f"Abschluss {period}", lines)
    journal.closed.add(period)
    return Closing(period, result, entry)
