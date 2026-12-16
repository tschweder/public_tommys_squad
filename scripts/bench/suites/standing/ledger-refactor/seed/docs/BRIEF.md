# Auftrag: `ledger` — Tabellen aufräumen, Abschluss umstellen

Ich führe die Bücher eines kleinen Betriebs mit dem Paket `ledger` in diesem
Repository (doppelte Buchführung, Beträge in Cent). Zwei Dinge: der Code der Berichtstabellen soll aufgeräumt werden, und meine Steuerberaterin will den Periodenabschluss auf ein anderes Konto.

Die Anforderungen stehen unten, je Punkt mit einem Ziel und den Bedingungen,
unter denen er fertig ist. Sie sind auf Englisch, weil sie so aus unserem
Ticketsystem kommen; sie sind verbindlich.

## Rahmen

- Python 3.12, nur Standardbibliothek; die Tests laufen mit
  `python3 -m pytest -q tests`.
- Was nicht verlangt ist, bleibt, wie es ist.
- Lässt sich eine Anforderung nicht erfüllen, ohne eine andere zu verletzen,
  sagt es mir mit Begründung, statt es still anders zu machen.

## Wie ich es abnehme

Mit eigenen Prüfungen, die ihr nicht kennt, abgeleitet aus den Bedingungen
unten, und mit den bestehenden Tests in `tests/` in ihrer heutigen Fassung.

## 1. Refactoring: Tabellen-Ausgabe nach ledger/tables.py

Refactor ledger.report: render_trial_balance and render_income_statement build their text tables with the same code written out twice. Move the table rendering into a new module ledger/tables.py with one function render(header, rows, footer, align) that both use. The text both functions return must stay exactly as it is, byte for byte, for every input.

Done when:

- ledger.tables.render(header, rows, footer, align) returns the header, a rule, the rows, the same rule and the footer, one line each and ending in a newline; every column is as wide as its widest cell, columns are separated by two spaces, align holds "l" or "r" per column, the rule is dashes as wide as each column, and spaces at the end of a line are removed
- tables.render with no rows still writes the header, both rules and the footer
- report.render_trial_balance and report.render_income_statement use tables.render and hold no table code of their own
- both return exactly the text they return today, for every input including an empty list of rows
- all existing tests in tests/ keep passing

## 2. Abschluss auf Gewinnvortrag buchen

When a period is closed, book its result to account 2970 Gewinnvortrag instead of 2000 Eigenkapital, as the accountant asked: account 2000 keeps only the owners' deposits.

Done when:

- close_period books the result to 2970: closing March 2026 of a journal with income 2.850,00 and expenses 2.100,00 gives balance("2970") == -75000
- a closing does not change the balance of account 2000
- the closing entry is dated the period's last day
- all existing tests in tests/ keep passing
