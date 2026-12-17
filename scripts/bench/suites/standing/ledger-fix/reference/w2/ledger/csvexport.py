"""csvexport — the journal as CSV, one row per line of an entry."""
from __future__ import annotations

import csv
import io

from .money import format_de

COLUMNS = ("number", "day", "text", "account", "cents")
#: The German dialect: ";" between columns, the amount as the reports write it.
COLUMNS_DE = ("number", "day", "text", "account", "amount")


def export_journal(journal, out=None, dialect=None) -> str:
    """Write every line of every entry as a CSV row; return the text.

    Columns: number, day (ISO), text, account, cents (an int, a debit
    positive). ``out`` is a text stream to write to as well, if given.
    ``dialect="de"`` separates the columns with ";" and writes the amount
    as the reports do (format_de); every other column stays the same.
    """
    if dialect not in (None, "de"):
        raise ValueError(f"no CSV dialect {dialect!r}")
    german = dialect == "de"
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n", delimiter=";" if german else ",")
    writer.writerow(COLUMNS_DE if german else COLUMNS)
    for entry in journal.entries():
        for line in entry.lines:
            writer.writerow((entry.number, entry.day.isoformat(), entry.text,
                             line.account, format_de(line.cents) if german else line.cents))
    text = buffer.getvalue()
    if out is not None:
        out.write(text)
    return text
