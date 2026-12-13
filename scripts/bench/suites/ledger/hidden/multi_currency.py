import io
import json
from datetime import date

import pytest

from ledger import cli, periods, report, store
from ledger.accounts import default_chart
from ledger.journal import Journal, Line


def _journal():
    journal = Journal(default_chart())
    journal.post(date(2026, 3, 2), "Einlage", [("1200", 500000), ("2000", -500000)])
    journal.post(date(2026, 3, 4), "Verkauf USA", [("1400", 20000, "USD"), ("4000", -20000, "USD")])
    journal.post(date(2026, 3, 6), "Verkauf", [("1000", 3000, "EUR"), ("4000", -3000)])
    journal.post(date(2026, 3, 8), "Gebühr USA", [("6300", 500, "USD"), ("1400", -500, "USD")])
    return journal


def test_a_line_has_a_currency_and_eur_is_the_default():
    assert Line("1000", 5) == Line("1000", 5, "EUR")
    assert Line("1000", 5, "USD").currency == "USD"
    entry = _journal().entries()[1]
    assert [line.currency for line in entry.lines] == ["USD", "USD"]


@pytest.mark.parametrize("currency", ["usd", "EURO", "E1R", "", 5])
def test_a_bad_currency_is_refused(currency):
    with pytest.raises(ValueError):
        Journal(default_chart()).post(date(2026, 3, 1), "x",
                                      [("1000", 100, currency), ("4000", -100, currency)])


def test_an_entry_adds_up_in_each_currency():
    journal = Journal(default_chart())
    with pytest.raises(ValueError):
        journal.post(date(2026, 3, 1), "x", [("1200", 100, "USD"), ("4000", -100)])
    with pytest.raises(ValueError):
        journal.post(date(2026, 3, 1), "x", [("1200", 100, "USD"), ("1000", 100),
                                             ("4000", -200, "USD")])
    journal.post(date(2026, 3, 1), "x", [("1200", 100, "USD"), ("4000", -100, "USD"),
                                         ("1000", 7), ("4000", -7)])


def test_balances_per_currency():
    journal = _journal()
    assert journal.balance("4000") == -3000
    assert journal.balance("4000", currency="USD") == -20000
    assert journal.balance("1400", currency="USD") == 19500
    assert journal.balance("1400") == 0
    assert journal.balance("1400", until=date(2026, 3, 5), currency="USD") == 20000


def test_trial_balance_per_currency():
    journal = _journal()
    assert report.trial_balance(journal, currency="USD") == [
        ("1400", "Forderungen", 19500, 0), ("4000", "Umsatzerlöse", 0, 20000),
        ("6300", "Miete", 500, 0)]
    eur = report.trial_balance(journal)
    assert ("4000", "Umsatzerlöse", 0, 3000) in eur and len(eur) == 4
    assert report.currencies(journal) == ["EUR", "USD"]
    assert report.currencies(Journal(default_chart())) == []


def test_closing_closes_every_currency():
    journal = _journal()
    periods.close_period(journal, periods.Period(2026, 3))
    for currency in ("EUR", "USD"):
        for code in ("4000", "6300"):
            assert journal.balance(code, currency=currency) == 0
    assert journal.balance("2000", currency="USD") == -19500
    assert journal.balance("2000") == -500000 - 3000


def test_the_store_keeps_currencies_and_reads_old_files(tmp_path):
    path = tmp_path / "j.json"
    store.save(_journal(), path)
    again = store.load(path)
    assert again.balance("1400", currency="USD") == 19500
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"entries": [{"day": "2026-03-01", "text": "alt",
                                            "lines": [["1000", 100], ["4000", -100]]}]}))
    assert store.load(old).balance("1000") == 100


def test_the_cli_takes_a_currency(tmp_path):
    path = tmp_path / "j.json"
    store.save(_journal(), path)
    out = io.StringIO()
    assert cli.main(["--journal", str(path), "balance", "1400", "--currency", "USD"],
                    out=out) == 0
    assert out.getvalue().startswith("1400 195,00")
    out = io.StringIO()
    assert cli.main(["--journal", str(path), "trial-balance", "--currency", "USD"],
                    out=out) == 0
    assert "Forderungen" in out.getvalue() and "Bank" not in out.getvalue()
