# shop

Kleine Bibliothek für Bestellungen eines Online-Shops: Produkte, Bestellungen,
Preise mit Mehrwertsteuer, Lagerbestand, CSV-Import und eine Kommandozeile.
Alle Beträge sind ganze Cent (`int`). Nur Standardbibliothek.

    python3 -m shop.cli report products.csv order.txt

Tests: `python3 -m pytest -q tests`
