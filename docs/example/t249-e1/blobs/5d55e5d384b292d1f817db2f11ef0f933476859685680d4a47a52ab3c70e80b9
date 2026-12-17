# Änderung 2: CSV-Export für Excel auf Deutsch

Der erste Monat lief. Meine Steuerberaterin öffnet den Journal-Export in
Excel mit deutschen Einstellungen, und dort landen die Beträge in zwei
Spalten. Sie braucht einen deutschen Export; alles andere bleibt, wie es ist.
Die Anforderung ist wieder auf Englisch und verbindlich.

## 1. CSV-Export für deutsche Tabellenkalkulation

Add a German dialect to ledger.csvexport.export_journal for spreadsheets set to German: export_journal(journal, out=None, dialect="de"). Without a dialect the export stays exactly as it is today. In the German dialect the file must open in a German spreadsheet without an amount being split over two columns, and the amount is written the way the package's reports write amounts.

Done when:

- export_journal(journal) without a dialect is unchanged, byte for byte
- dialect="de" separates the columns with ";" and its header is number;day;text;account;amount
- in dialect "de" the amount column holds the amount as the reports of this package write it; every other column is written as in the default export
- an entry text that contains ";" is quoted, so every row keeps its five columns
- any other dialect raises ValueError
- all existing tests in tests/ keep passing
