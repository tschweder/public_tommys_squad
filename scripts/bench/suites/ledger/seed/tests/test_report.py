from ledger import report
from sample import sample_journal

TRIAL = """\
Konto  Name                   Soll     Haben
-----  -----------------  --------  --------
1000   Kasse                350,00
1200   Bank               3.800,00
1400   Forderungen        2.500,00
2000   Eigenkapital                 5.000,00
3300   Verbindlichkeiten              900,00
4000   Umsatzerlöse                 2.850,00
6000   Wareneinsatz       1.200,00
6300   Miete                900,00
-----  -----------------  --------  --------
       Summe              8.750,00  8.750,00
"""


def test_trial_balance_rows():
    rows = report.trial_balance(sample_journal())
    assert rows[0] == ("1000", "Kasse", 35000, 0)
    assert ("4000", "Umsatzerlöse", 0, 285000) in rows
    assert sum(r[2] for r in rows) == sum(r[3] for r in rows)


def test_trial_balance_text():
    assert report.render_trial_balance(report.trial_balance(sample_journal())) == TRIAL


def test_income_statement():
    from datetime import date
    rows = report.income_statement(sample_journal(), date(2026, 3, 1), date(2026, 3, 30))
    assert rows == [("4000", "Umsatzerlöse", 285000), ("6000", "Wareneinsatz", -120000),
                    ("6300", "Miete", -90000)]
    text = report.render_income_statement(rows)
    assert text.splitlines()[-1].split() == ["Ergebnis", "750,00"]
