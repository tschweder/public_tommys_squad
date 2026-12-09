"""csvexport — the journal as CSV, one row per line of an entry."""
from __future__ import annotations

import csv
import io

COLUMNS = ("number", "day", "text", "account", "cents")


def export_journal(journal, out=None) -> str:
    """Write every line of every entry as a CSV row; return the text.

    Columns: number, day (ISO), text, account, cents (an int, a debit
    positive). ``out`` is a text stream to write to as well, if given.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(COLUMNS)
    for entry in journal.entries():
        for line in entry.lines:
            writer.writerow((entry.number, entry.day.isoformat(), entry.text,
                             line.account, line.cents))
    text = buffer.getvalue()
    if out is not None:
        out.write(text)
    return text
