"""report — the trial balance and the income statement, as rows and as text."""
from __future__ import annotations

from datetime import date

from . import tables
from .money import format_de


def trial_balance(journal, until: date | None = None) -> list[tuple]:
    """``[(code, name, debit_cents, credit_cents)]`` for every account with a
    balance, debit balances in the debit column and credit balances (as a
    positive amount) in the credit column."""
    rows = []
    for account in journal.chart:
        balance = journal.balance(account.code, until=until)
        if balance > 0:
            rows.append((account.code, account.name, balance, 0))
        elif balance < 0:
            rows.append((account.code, account.name, 0, -balance))
    return rows


def render_trial_balance(rows) -> str:
    """The trial balance as a text table with a total line."""
    body = [(code, name, format_de(debit) if debit else "",
             format_de(credit) if credit else "") for code, name, debit, credit in rows]
    total = ("", "Summe", format_de(sum(r[2] for r in rows)),
             format_de(sum(r[3] for r in rows)))
    return tables.render(("Konto", "Name", "Soll", "Haben"), body, total, "llrr")


def income_statement(journal, start: date, end: date) -> list[tuple]:
    """``[(code, name, cents)]``: income as a positive amount, expenses as a
    negative one, for the entries from ``start`` to ``end``."""
    rows = []
    for account in journal.chart.of_kind("income", "expense"):
        balance = journal.balance(account.code, until=end, start=start)
        if balance:
            rows.append((account.code, account.name, -balance))
    return rows


def render_income_statement(rows) -> str:
    """The income statement as a text table with the result as its last line."""
    body = [(code, name, format_de(cents)) for code, name, cents in rows]
    total = ("", "Ergebnis", format_de(sum(r[2] for r in rows)))
    return tables.render(("Konto", "Name", "Betrag"), body, total, "llr")
