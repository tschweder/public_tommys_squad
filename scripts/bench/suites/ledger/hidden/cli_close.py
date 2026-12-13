import io
import sys
from datetime import date

import pytest

from ledger import cli, periods, store
from ledger.accounts import default_chart
from ledger.journal import Journal


def _file(tmp_path):
    journal = Journal(default_chart())
    journal.post(date(2026, 3, 2), "Einlage", [("1200", 500000), ("2000", -500000)])
    journal.post(date(2026, 3, 10), "Verkauf", [("1000", 285000), ("4000", -285000)])
    journal.post(date(2026, 3, 20), "Miete", [("6300", 210000), ("3300", -210000)])
    path = tmp_path / "journal.json"
    store.save(journal, path)
    return path


def _run(path, *argv, capsys=None):
    out = io.StringIO()
    code = cli.main(["--journal", str(path), *argv], out=out)
    return code, out.getvalue()


def test_close_closes_saves_and_prints_the_result(tmp_path):
    path = _file(tmp_path)
    assert _run(path, "close", "2026-03") == (0, "2026-03 closed, result 750,00 €\n")
    journal = store.load(path)
    assert journal.closed == {periods.Period(2026, 3)}
    assert journal.balance("4000") == 0
    with pytest.raises(ValueError):
        journal.post(date(2026, 3, 25), "zu spät", [("1000", 1), ("4000", -1)])
    assert _run(path, "balance", "4000") == (0, "4000 0,00 €\n")


def test_closing_twice_is_refused_and_leaves_the_file(tmp_path, capsys):
    path = _file(tmp_path)
    assert _run(path, "close", "2026-03")[0] == 0
    before = path.read_bytes()
    code, out = _run(path, "close", "2026-03")
    assert code == 1 and out == ""
    assert "ledger: period 2026-03 is already closed" in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.parametrize("period", ["2026-13", "March"])
def test_a_bad_period_is_refused(tmp_path, capsys, period):
    path = _file(tmp_path)
    before = path.read_bytes()
    try:
        code, _ = _run(path, "close", period)
    except SystemExit as stop:
        code = stop.code
    assert code == 2
    assert capsys.readouterr().err.strip()
    assert path.read_bytes() == before
