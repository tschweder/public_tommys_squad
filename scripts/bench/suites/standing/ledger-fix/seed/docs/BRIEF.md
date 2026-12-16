# Auftrag: `ledger` — drei Fehler und Fremdwährungen

Ich führe die Bücher eines kleinen Betriebs mit dem Paket `ledger` in diesem
Repository (doppelte Buchführung, Beträge in Cent). Drei Dinge stören: negative Beträge werden falsch gerundet, der letzte Tag einer Periode fehlt im Abschluss, und wir haben jetzt Geschäfte in Dollar und Franken.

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

## 1. Bugfix: Rundung negativer Beträge

Fix ledger.money.percent_of and ledger.money.allocate for negative amounts. For a positive amount both are right; for a negative one percent_of rounds .5 toward zero instead of away from it, and allocate gives the larger share to the last parts instead of the first. Both must be symmetric to the positive case.

Done when:

- percent_of rounds half away from zero: percent_of(-150, 19) == -29, percent_of(-1250, 1) == -13, percent_of(-50, 19) == -10, percent_of(-1, 19) == 0, and percent_of(150, 19) is still 29
- percent_of(-x, p) == -percent_of(x, p) for every amount x and every percent p
- allocate of a negative amount mirrors the positive split: allocate(-100, 3) == [-34, -33, -33], allocate(-5, 3) == [-2, -2, -1], allocate(-2, 3) == [-1, -1, 0], allocate(0, 3) == [0, 0, 0]
- every split adds up to the amount and its parts differ by at most one cent
- all existing tests in tests/ keep passing

## 2. Bugfix: Periodengrenzen und Dezember

Fix the period boundaries. Journal.entries and Journal.balance say the end day is included, but they leave it out, so an entry on a period's last day is missing from its balances and from its closing. Period.end fails for December. A period must hold every one of its days, the last one included, and nothing of the next.

Done when:

- Journal.entries(start, end) includes the entries on day end: with entries on 2026-03-01, 2026-03-31 and 2026-04-01, entries(date(2026, 3, 1), date(2026, 3, 31)) holds the first two and not the third
- Journal.balance(account, until=d) includes the entries of day d
- Period(2026, 12).end == date(2026, 12, 31), period_of(date(2026, 12, 31)) == Period(2026, 12), and closing December 2026 works
- close_period books the income and expenses of the period's last day: an income of 100,00 on 2026-03-31 is part of the result of 2026-03
- an entry on the first day of the next period is never part of a closed period's result
- all existing tests in tests/ keep passing

## 3. Feature: Buchungen in mehreren Währungen

Let the journal hold amounts in more than one currency. A line gets a currency (three capital letters, EUR when none is given). An entry must add up to 0 in each of its currencies separately. Balances, the trial balance and the closing work per currency, the JSON store keeps the currency, and the CLI can ask for one. Every caller that names no currency keeps working unchanged and sees EUR.

Done when:

- Line has a third field currency, "EUR" when not given: Line("1000", 5) == Line("1000", 5, "EUR"); journal.post takes (account, cents) and (account, cents, currency) items; a currency that is not three capital letters A-Z raises ValueError
- an entry adds up to 0 in each currency: [("1200", 100, "USD"), ("4000", -100, "USD")] posts, [("1200", 100, "USD"), ("4000", -100)] raises ValueError
- Journal.balance(account, until=None, start=None, currency="EUR") sums only the lines in that currency
- report.trial_balance(journal, until=None, currency="EUR") lists that currency's balances in today's row shape; report.currencies(journal) is the sorted list of the currencies the journal holds, [] for an empty one
- close_period closes every currency separately: each currency's income and expenses go to account 2000 in that currency
- store.save keeps each line's currency and store.load also reads files whose lines have no currency, as EUR
- the CLI's balance and trial-balance take --currency, EUR by default
- all existing tests in tests/ keep passing
