"""A small journal the tests share: March 2026 of a shop."""
from datetime import date

from ledger.accounts import default_chart
from ledger.journal import Journal


def sample_journal() -> Journal:
    journal = Journal(default_chart())
    journal.post(date(2026, 3, 2), "Einlage", [("1200", 500000), ("2000", -500000)])
    journal.post(date(2026, 3, 5), "Wareneinkauf", [("6000", 120000), ("1200", -120000)])
    journal.post(date(2026, 3, 10), "Verkauf bar", [("1000", 35000), ("4000", -35000)])
    journal.post(date(2026, 3, 15), "Verkauf auf Rechnung", [("1400", 250000), ("4000", -250000)])
    journal.post(date(2026, 3, 20), "Miete März", [("6300", 90000), ("3300", -90000)])
    return journal
