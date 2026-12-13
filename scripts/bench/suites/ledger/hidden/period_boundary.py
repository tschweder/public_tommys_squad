from datetime import date

from ledger import periods
from ledger.accounts import default_chart
from ledger.journal import Journal


def _journal():
    journal = Journal(default_chart())
    journal.post(date(2026, 3, 1), "erster Tag", [("1000", 1000), ("4000", -1000)])
    journal.post(date(2026, 3, 31), "letzter Tag", [("1000", 10000), ("4000", -10000)])
    journal.post(date(2026, 4, 1), "April", [("1000", 500), ("4000", -500)])
    return journal


def test_entries_include_the_end_day():
    texts = [e.text for e in _journal().entries(date(2026, 3, 1), date(2026, 3, 31))]
    assert texts == ["erster Tag", "letzter Tag"]
    assert [e.text for e in _journal().entries(date(2026, 3, 31), date(2026, 3, 31))] \
        == ["letzter Tag"]


def test_balance_includes_the_until_day():
    journal = _journal()
    assert journal.balance("1000", until=date(2026, 3, 31)) == 11000
    assert journal.balance("1000", until=date(2026, 3, 1)) == 1000
    assert journal.balance("1000", until=date(2026, 2, 28)) == 0
    assert journal.balance("1000") == 11500


def test_december_is_a_period():
    december = periods.Period(2026, 12)
    assert december.end == date(2026, 12, 31)
    assert periods.period_of(date(2026, 12, 31)) == december
    assert periods.parse("2026-12").start == date(2026, 12, 1)


def test_closing_december_works():
    journal = Journal(default_chart())
    journal.post(date(2026, 12, 31), "Silvester", [("1000", 2500), ("4000", -2500)])
    closing = periods.close_period(journal, periods.Period(2026, 12))
    assert closing.result_cents == 2500
    assert closing.entry.day == date(2026, 12, 31)
    journal.post(date(2027, 1, 1), "Neujahr", [("1000", 100), ("4000", -100)])


def test_closing_books_the_last_day_and_not_the_next_period():
    journal = _journal()
    closing = periods.close_period(journal, periods.Period(2026, 3))
    assert closing.result_cents == 11000
    assert journal.balance("4000", until=date(2026, 3, 31)) == 0
    assert journal.balance("4000") == -500
