from datetime import date

import pytest

from ledger.accounts import default_chart
from ledger.journal import Journal, Line
from sample import sample_journal


def test_an_entry_is_numbered_and_kept():
    journal = sample_journal()
    entries = journal.entries()
    assert [entry.number for entry in entries] == [1, 2, 3, 4, 5]
    assert entries[2].lines == (Line("1000", 35000), Line("4000", -35000))


def test_balances():
    journal = sample_journal()
    assert journal.balance("1200") == 380000
    assert journal.balance("4000") == -285000
    assert journal.balance("1000", until=date(2026, 3, 9)) == 0
    assert journal.balance("1000", until=date(2026, 3, 11)) == 35000


def test_entries_between_two_days():
    journal = sample_journal()
    texts = [e.text for e in journal.entries(date(2026, 3, 4), date(2026, 3, 12))]
    assert texts == ["Wareneinkauf", "Verkauf bar"]


@pytest.mark.parametrize("lines, said", [
    ([("1200", 100)], "at least two lines"),
    ([("1200", 100), ("4000", -99)], "add up to 0"),
    ([("1200", 100), ("9999", -100)], "no account 9999"),
    ([("1200", 0), ("4000", 0)], "non-zero int"),
    ([("1200", 1.5), ("4000", -1.5)], "non-zero int"),
])
def test_a_bad_entry_is_refused(lines, said):
    journal = Journal(default_chart())
    with pytest.raises(ValueError, match=said):
        journal.post(date(2026, 3, 1), "x", lines)


def test_a_balance_of_an_unknown_account_is_refused():
    with pytest.raises(ValueError):
        sample_journal().balance("9999")
