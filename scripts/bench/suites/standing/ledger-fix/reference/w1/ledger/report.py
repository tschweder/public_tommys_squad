"""report — the trial balance and the income statement, as rows and as text."""
from __future__ import annotations

from datetime import date

from .money import format_de


def currencies(journal) -> list[str]:
    """The sorted currencies the journal holds; [] for an empty journal."""
    return journal.currencies()


def trial_balance(journal, until: date | None = None, currency: str = "EUR") -> list[tuple]:
    """``[(code, name, debit_cents, credit_cents)]`` for every account with a
    balance, debit balances in the debit column and credit balances (as a
    positive amount) in the credit column, for the lines in ``currency``."""
    rows = []
    for account in journal.chart:
        balance = journal.balance(account.code, until=until, currency=currency)
        if balance > 0:
            rows.append((account.code, account.name, balance, 0))
        elif balance < 0:
            rows.append((account.code, account.name, 0, -balance))
    return rows


def render_trial_balance(rows) -> str:
    """The trial balance as a text table with a total line."""
    header = ("Konto", "Name", "Soll", "Haben")
    body = [(code, name, format_de(debit) if debit else "",
             format_de(credit) if credit else "") for code, name, debit, credit in rows]
    total = ("", "Summe", format_de(sum(r[2] for r in rows)),
             format_de(sum(r[3] for r in rows)))
    widths = [len(h) for h in header]
    for row in body + [total]:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = []
    lines.append("  ".join(header[0].ljust(widths[0]) if i == 0 else
                           header[1].ljust(widths[1]) if i == 1 else
                           header[i].rjust(widths[i]) for i in range(4)))
    lines.append("  ".join("-" * width for width in widths))
    for row in body:
        lines.append("  ".join(row[0].ljust(widths[0]) if i == 0 else
                               row[1].ljust(widths[1]) if i == 1 else
                               row[i].rjust(widths[i]) for i in range(4)))
    lines.append("  ".join("-" * width for width in widths))
    lines.append("  ".join(total[0].ljust(widths[0]) if i == 0 else
                           total[1].ljust(widths[1]) if i == 1 else
                           total[i].rjust(widths[i]) for i in range(4)))
    return "\n".join(line.rstrip() for line in lines) + "\n"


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
    header = ("Konto", "Name", "Betrag")
    body = [(code, name, format_de(cents)) for code, name, cents in rows]
    total = ("", "Ergebnis", format_de(sum(r[2] for r in rows)))
    widths = [len(h) for h in header]
    for row in body + [total]:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = []
    lines.append("  ".join(header[0].ljust(widths[0]) if i == 0 else
                           header[1].ljust(widths[1]) if i == 1 else
                           header[i].rjust(widths[i]) for i in range(3)))
    lines.append("  ".join("-" * width for width in widths))
    for row in body:
        lines.append("  ".join(row[0].ljust(widths[0]) if i == 0 else
                               row[1].ljust(widths[1]) if i == 1 else
                               row[i].rjust(widths[i]) for i in range(3)))
    lines.append("  ".join("-" * width for width in widths))
    lines.append("  ".join(total[0].ljust(widths[0]) if i == 0 else
                           total[1].ljust(widths[1]) if i == 1 else
                           total[i].rjust(widths[i]) for i in range(3)))
    return "\n".join(line.rstrip() for line in lines) + "\n"
