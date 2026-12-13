import csv
import io
from datetime import date

import pytest

from ledger import csvexport
from ledger.accounts import default_chart
from ledger.journal import Journal

DEFAULT = (
    "number,day,text,account,cents\n"
    "1,2026-03-02,Einlage,1200,500000\n"
    "1,2026-03-02,Einlage,2000,-500000\n"
    "2,2026-03-05,Ware; Lieferung 7,6000,123456\n"
    "2,2026-03-05,Ware; Lieferung 7,1200,-123456\n"
    "3,2026-03-09,Rundung,1000,5\n"
    "3,2026-03-09,Rundung,4000,-5\n"
)


def _journal():
    journal = Journal(default_chart())
    journal.post(date(2026, 3, 2), "Einlage", [("1200", 500000), ("2000", -500000)])
    journal.post(date(2026, 3, 5), "Ware; Lieferung 7", [("6000", 123456), ("1200", -123456)])
    journal.post(date(2026, 3, 9), "Rundung", [("1000", 5), ("4000", -5)])
    return journal


def test_the_default_is_unchanged():
    assert csvexport.export_journal(_journal()) == DEFAULT


def test_the_german_dialect():
    text = csvexport.export_journal(_journal(), dialect="de")
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert rows[0] == ["number", "day", "text", "account", "amount"]
    assert rows[1] == ["1", "2026-03-02", "Einlage", "1200", "5.000,00"]
    assert rows[2] == ["1", "2026-03-02", "Einlage", "2000", "-5.000,00"]
    assert rows[3] == ["2", "2026-03-05", "Ware; Lieferung 7", "6000", "1.234,56"]
    assert rows[6] == ["3", "2026-03-09", "Rundung", "4000", "-0,05"]
    assert all(len(row) == 5 for row in rows)
    assert text.splitlines()[0] == "number;day;text;account;amount"


def test_the_german_dialect_writes_to_a_stream_too():
    out = io.StringIO()
    assert csvexport.export_journal(_journal(), out, dialect="de") == out.getvalue()


def test_another_dialect_is_refused():
    with pytest.raises(ValueError):
        csvexport.export_journal(_journal(), dialect="fr")
