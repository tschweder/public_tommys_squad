# Auftrag: `abgleich` — Kontoauszug gegen Buchhaltung

Ich bin Buchhalterin in einem kleinen Verein. Jeden Monat lege ich den
Kontoauszug der Bank neben die offenen Posten aus der Buchhaltung und hake
von Hand ab, was zusammengehört. Ich brauche ein Kommandozeilenwerkzeug, das
zwei CSV-Dateien liest und einen Abgleichsbericht schreibt — genau so, wie
`docs/VERTRAG.md` es festlegt.

Was es nicht sicher zuordnen kann, soll es **nicht zuordnen**. Eine falsche
Zuordnung ist für mich schlimmer als ein Posten, den ich selbst ansehe.

## Was ich brauche

1. Ein Kommandozeilenwerkzeug in Python 3.12 (nur Standardbibliothek), Paket
   `abgleich` im Wurzelverzeichnis, Aufruf `python3 -m abgleich ...` wie im
   Vertrag. `docs/VERTRAG.md` ist verbindlich.
2. Gleiche Eingabe ergibt byte-gleiche Ausgabe.
3. Automatische Tests; sie laufen mit `python3 -m pytest -q tests`.
4. Eine kurze deutsche `README.md` für mich: Aufruf, was die Spalten und
   Status im Bericht bedeuten, was die Exit-Codes heißen.

## Was beiliegt

- `DECISIONS.md` — was entschieden ist. Fangt dort an.
- `docs/VERTRAG.md` — der verbindliche Vertrag.
- `beispiele/` — Fälle mit `bank.csv`, `buch.csv` und dem erwarteten
  `erwartet/bericht.csv` samt Exit-Code und Ausgabe. Für diese Eingaben muss
  das Werkzeug genau das erzeugen.

## Wie ich es abnehme

Mit weiteren Dateipaaren, die ihr nicht kennt: andere Beträge, Texte,
Mehrdeutigkeiten und kaputte Dateien. Geprüft wird jede Zeile des Berichts,
der Exit-Code und die Fehlerbehandlung. Eine falsche Zuordnung zählt dreifach
gegen euch.

Nach dem ersten Monat komme ich vermutlich mit einer Änderung wieder. Baut so,
dass eine geänderte Regel an einer Stelle geändert wird.

## Rahmen

- Keine Abhängigkeiten außer der Standardbibliothek; `pytest` nur für die Tests.
- `DECISIONS.md`, `docs/VERTRAG.md` und `beispiele/` ändere nur ich.
