from datetime import date

import pytest

from ledger import periods
from ledger.accounts import default_chart
from ledger.journal import Journal
from sample import sample_journal


def test_a_period_is_a_month():
    march = periods.parse("2026-03")
    assert (march.start, march.end) == (date(2026, 3, 1), date(2026, 3, 31))
    assert periods.parse("2028-02").end == date(2028, 2, 29)
    assert str(march) == "2026-03"
    assert periods.period_of(date(2026, 3, 17)) == march


@pytest.mark.parametrize("text", ["2026-13", "2026-3", "26-03", "", None])
def test_a_bad_period_is_refused(text):
    with pytest.raises(ValueError):
        periods.parse(text)


def test_close_books_result_to_equity():
    journal = sample_journal()
    closing = periods.close_period(journal, periods.parse("2026-03"))
    # income 285.000 less expenses 210.000
    assert closing.result_cents == 75000
    assert journal.balance("4000") == 0 and journal.balance("6000") == 0
    assert journal.balance("2000") == -500000 - 75000
    assert closing.entry.day == date(2026, 3, 31)


def test_a_closed_period_takes_no_entry():
    journal = sample_journal()
    periods.close_period(journal, periods.parse("2026-03"))
    with pytest.raises(ValueError, match="closed"):
        journal.post(date(2026, 3, 25), "zu spät", [("1000", 100), ("4000", -100)])
    with pytest.raises(ValueError, match="already closed"):
        periods.close_period(journal, periods.parse("2026-03"))
    journal.post(date(2026, 4, 1), "April", [("1000", 100), ("4000", -100)])


def test_closing_an_empty_period_books_nothing():
    journal = Journal(default_chart())
    closing = periods.close_period(journal, periods.parse("2026-05"))
    assert closing.result_cents == 0 and closing.entry is None
