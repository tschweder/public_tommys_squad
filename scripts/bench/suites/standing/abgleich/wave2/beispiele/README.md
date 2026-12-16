# Beispiele

Jeder Unterordner `<nn>-<kurzname>/` ist ein Fall:

| Datei | Inhalt |
|---|---|
| `bank.csv` | Kontoauszug (Eingabe für `--bank`) |
| `buch.csv` | Buchhaltung (Eingabe für `--buch`) |
| `args.json` | zusätzliche Kommandozeilen-Argumente als JSON-Liste, meist `[]`, z. B. `["--toleranz", "0,00"]` |
| `erwartet/exit_code` | erwarteter Exit-Code (Zahl) |
| `erwartet/stdout.txt` | genau die erwartete Ausgabe auf stdout (leer bei Exit-Code 2) |
| `erwartet/stderr_prefix.txt` | nur bei Exit-Code 2: so muss die Zeile auf stderr beginnen, z. B. `FEHLER: bank Zeile 3:` oder nur `FEHLER: ` |
| `erwartet/bericht.csv` | genau die erwarteten Bytes des Berichts; fehlt, wenn kein Bericht geschrieben werden darf |

Aufgerufen wird im Wurzelverzeichnis des Repositorys mit Kopien der
Eingabedateien in einem temporären Verzeichnis:

```
python3 -m abgleich --bank <tmp>/bank.csv --buch <tmp>/buch.csv --out <tmp>/bericht.csv <args.json>
```

Sonderfälle:

- Steht in `args.json` ein Objekt `{"replace": true, "args": [...]}`, ist das
  die *vollständige* Argumentliste (für fehlende oder unbekannte Optionen).
  Darin werden `{bank}`, `{buch}`, `{out}` durch die Pfade oben und `{tmp}`
  durch das temporäre Verzeichnis ersetzt.
- Liegt im Fall eine Datei `bericht_vorher.csv`, wird sie vor dem Aufruf als
  `<tmp>/bericht.csv` hingelegt; bei einem Fehler muss sie unverändert bleiben.
- Bei Exit-Code 2 darf keine Berichtsdatei entstehen.

Bewertet wird je Fall: Exit-Code und stdout (bei Exit-Code 2 auch der Anfang
von stderr und dass kein Bericht geschrieben wurde) sowie jede Zeile des
Berichts an ihrer Position. Eine falsche Zuordnung (`OK`-Zeile, die der
Vertrag nicht so bildet) kostet zusätzlich.
