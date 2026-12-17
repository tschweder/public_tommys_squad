"""store — a journal as a JSON file, and back."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from . import periods
from .accounts import default_chart
from .journal import Journal


def save(journal, path) -> None:
    document = {
        "closed": sorted(str(period) for period in journal.closed),
        "entries": [{"day": entry.day.isoformat(), "text": entry.text,
                     "lines": [[line.account, line.cents, line.currency]
                               for line in entry.lines]}
                    for entry in journal.entries()],
    }
    Path(path).write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n",
                          encoding="utf-8")


def load(path) -> Journal:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    journal = Journal(default_chart())
    for raw in document.get("entries", []):
        journal.post(date.fromisoformat(raw["day"]), raw["text"],
                     [tuple(line) for line in raw["lines"]])
    journal.closed = {periods.parse(text) for text in document.get("closed", [])}
    return journal
