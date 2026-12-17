"""journal — balanced entries and the balances they add up to."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from . import periods
from .accounts import Chart


@dataclass(frozen=True)
class Line:
    account: str
    cents: int  # a debit is positive, a credit negative


@dataclass(frozen=True)
class Entry:
    number: int
    day: date
    text: str
    lines: tuple


class Journal:
    def __init__(self, chart: Chart):
        self.chart = chart
        self._entries: list[Entry] = []
        self.closed: set = set()  # the periods no entry may be posted into

    def post(self, day: date, text: str, lines) -> Entry:
        """Post one entry. Its lines must name known accounts and add up to 0."""
        if not isinstance(day, date):
            raise ValueError(f"an entry's day is a date, got {day!r}")
        lines = tuple(item if isinstance(item, Line) else Line(*item) for item in lines)
        if len(lines) < 2:
            raise ValueError("an entry has at least two lines")
        for line in lines:
            if line.account not in self.chart:
                raise ValueError(f"no account {line.account}")
            if isinstance(line.cents, bool) or not isinstance(line.cents, int) or line.cents == 0:
                raise ValueError(f"a line's amount is a non-zero int of cents, got {line.cents!r}")
        if sum(line.cents for line in lines) != 0:
            raise ValueError("an entry's lines must add up to 0")
        if periods.period_of(day) in self.closed:
            raise ValueError(f"period {periods.period_of(day)} is closed")
        entry = Entry(len(self._entries) + 1, day, text, lines)
        self._entries.append(entry)
        return entry

    def entries(self, start: date | None = None, end: date | None = None) -> list[Entry]:
        """The entries from ``start`` to ``end``, both days included."""
        return [entry for entry in self._entries
                if (start is None or entry.day >= start)
                and (end is None or entry.day < end)]

    def balance(self, account: str, until: date | None = None,
                start: date | None = None) -> int:
        """The sum of the account's lines up to and including ``until``."""
        if account not in self.chart:
            raise ValueError(f"no account {account}")
        return sum(line.cents for entry in self.entries(start, until)
                   for line in entry.lines if line.account == account)
