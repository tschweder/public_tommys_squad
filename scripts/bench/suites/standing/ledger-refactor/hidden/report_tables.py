import inspect

import pytest

from ledger import report

# Generated from the seed's own report.render_*: the golden master.
GOLDEN = {
    'trial_sample': ('trial', [('1000', 'Kasse', 35000, 0), ('1200', 'Bank', 380000, 0), ('2000', 'Eigenkapital', 0, 500000), ('4000', 'Umsatzerlöse', 0, 285000), ('6000', 'Wareneinsatz', 120000, 0), ('6300', 'Miete', 90000, 0), ('3300', 'Verbindlichkeiten', 0, 90000), ('1400', 'Forderungen', 250000, 0)],
        'Konto  Name                   Soll     Haben\n-----  -----------------  --------  --------\n1000   Kasse                350,00\n1200   Bank               3.800,00\n2000   Eigenkapital                 5.000,00\n4000   Umsatzerlöse                 2.850,00\n6000   Wareneinsatz       1.200,00\n6300   Miete                900,00\n3300   Verbindlichkeiten              900,00\n1400   Forderungen        2.500,00\n-----  -----------------  --------  --------\n       Summe              8.750,00  8.750,00\n'),
    'trial_empty': ('trial', [],
        'Konto  Name   Soll  Haben\n-----  -----  ----  -----\n-----  -----  ----  -----\n       Summe  0,00   0,00\n'),
    'trial_long': ('trial', [('1400', 'Forderungen aus Lieferungen und Leistungen', 123456789, 0), ('3300', 'V', 0, 123456789)],
        'Konto  Name                                                Soll         Haben\n-----  ------------------------------------------  ------------  ------------\n1400   Forderungen aus Lieferungen und Leistungen  1.234.567,89\n3300   V                                                         1.234.567,89\n-----  ------------------------------------------  ------------  ------------\n       Summe                                       1.234.567,89  1.234.567,89\n'),
    'income_sample': ('income', [('4000', 'Umsatzerlöse', 285000), ('6000', 'Wareneinsatz', -120000), ('6300', 'Miete', -90000)],
        'Konto  Name             Betrag\n-----  ------------  ---------\n4000   Umsatzerlöse   2.850,00\n6000   Wareneinsatz  -1.200,00\n6300   Miete           -900,00\n-----  ------------  ---------\n       Ergebnis         750,00\n'),
    'income_empty': ('income', [],
        'Konto  Name      Betrag\n-----  --------  ------\n-----  --------  ------\n       Ergebnis    0,00\n'),
    'income_loss': ('income', [('4000', 'Umsatzerlöse', 5), ('6300', 'Miete und Nebenkosten der Räume', -1234567)],
        'Konto  Name                                 Betrag\n-----  -------------------------------  ----------\n4000   Umsatzerlöse                           0,05\n6300   Miete und Nebenkosten der Räume  -12.345,67\n-----  -------------------------------  ----------\n       Ergebnis                         -12.345,62\n'),
}


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_the_output_is_unchanged_byte_for_byte(name):
    kind, rows, expected = GOLDEN[name]
    render = (report.render_trial_balance if kind == "trial"
              else report.render_income_statement)
    assert render(rows) == expected


def test_the_tables_module_renders_a_table():
    from ledger import tables
    text = tables.render(("A", "Betrag"), [("x", "1,00"), ("yy", "10,00")],
                         ("", "11,00"), "lr")
    assert text == ("A   Betrag\n"
                    "--  ------\n"
                    "x     1,00\n"
                    "yy   10,00\n"
                    "--  ------\n"
                    "     11,00\n")
    empty = tables.render(("A", "B"), [], ("", "0"), "lr")
    assert empty == "A  B\n-  -\n-  -\n   0\n"


def test_both_renderers_use_it_and_keep_no_table_code():
    for function in (report.render_trial_balance, report.render_income_statement):
        source = inspect.getsource(function)
        assert "tables.render" in source or "render(" in source
        assert "ljust" not in source and "rjust" not in source and '"-" *' not in source
