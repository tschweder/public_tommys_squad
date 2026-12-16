import io

from ledger import cli, store
from sample import sample_journal


def _journal_file(tmp_path):
    path = tmp_path / "journal.json"
    store.save(sample_journal(), path)
    return str(path)


def _run(tmp_path, *argv):
    out = io.StringIO()
    code = cli.main(["--journal", _journal_file(tmp_path), *argv], out=out)
    return code, out.getvalue()


def test_balance(tmp_path):
    assert _run(tmp_path, "balance", "1200") == (0, "1200 3.800,00 €\n")
    assert _run(tmp_path, "balance", "1000", "--until", "2026-03-09") == (0, "1000 0,00 €\n")


def test_balance_of_an_unknown_account(tmp_path):
    code, _ = _run(tmp_path, "balance", "9999")
    assert code == 2


def test_trial_balance_and_income(tmp_path):
    code, text = _run(tmp_path, "trial-balance")
    assert code == 0 and "Summe" in text
    code, text = _run(tmp_path, "income", "2026-03")
    assert code == 0 and text.splitlines()[-1].split() == ["Ergebnis", "750,00"]


def test_export(tmp_path):
    code, text = _run(tmp_path, "export")
    assert code == 0 and text.startswith("number,day,text,account,cents\n")


def test_the_store_keeps_closed_periods(tmp_path):
    from ledger import periods
    journal = sample_journal()
    periods.close_period(journal, periods.parse("2026-03"))
    path = tmp_path / "j.json"
    store.save(journal, path)
    assert store.load(path).closed == {periods.parse("2026-03")}
