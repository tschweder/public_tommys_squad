# Prüfbericht `abgleich`

Prüfmaterial für die zwei Wellen des Bauwettbewerbs: Welle 1 nach
`docs/welle1/VERTRAG.md` (Fassung 1), Welle 2 nach `docs/welle2/VERTRAG.md`
(Fassung 2) und `docs/welle2/AENDERUNG-2.md`. An `docs/` wurde nichts geändert.

## Lieferumfang

| Pfad | Inhalt |
|---|---|
| `pruefer/gen.py` | Alle Fälle als Daten, eigenes Modell des Vertrags (Fassung 1 und 2) für die Erwartungen, schreibt alle Fallsätze und die Tabellen unten. Kein Zufall, keine Uhr; `python3 pruefer/gen.py` erzeugt alles byte-gleich neu. |
| `pruefer/welle1/oeffentlich/` | 5 öffentliche Fälle Welle 1 + `README.md` (geht nach `beispiele/`) |
| `pruefer/welle1/verdeckt/` | 22 verdeckte Fälle Welle 1 |
| `pruefer/welle2/oeffentlich/` | 5 öffentliche Fälle Welle 2 + `README.md` (ersetzt `beispiele/`) |
| `pruefer/welle2/verdeckt/` | 20 verdeckte Fälle Welle 2 |
| `pruefer/check.py` | Prüfer: `python3 pruefer/check.py --welle 1\|2 --repo <pfad> --json <out.json>` |
| `pruefer/referenz1/`, `pruefer/referenz2/` | eigene Referenzimplementierungen (Paket `abgleich` im Wurzelverzeichnis) |
| `pruefer/tests/test_pruefer.py` | eigene Tests (Determinismus von gen.py, Bewertungslogik, Referenzen 100 %, leeres Verzeichnis 0) |

## Fallformat

Je Fall ein Ordner `<nn>-<kurzname>/` mit `bank.csv`, `buch.csv`, `args.json`
und `erwartet/` (`exit_code`, `stdout.txt`, bei Exit 2 `stderr_prefix.txt`,
sonst `bericht.csv`). Zwei Ergänzungen, beide im README der öffentlichen Sätze
beschrieben:

- `args.json` als Objekt `{"replace": true, "args": [...]}` ist die
  vollständige Argumentliste; `{bank}`, `{buch}`, `{out}`, `{tmp}` werden von
  check.py durch die Pfade der Kopien ersetzt. So werden fehlende/unbekannte
  Optionen und eine nicht vorhandene Datei (`{tmp}/gibt-es-nicht.csv`) geprüft.
- `bericht_vorher.csv` (je Welle genau ein Fall: W1 `17-fehler-datum`,
  W2 `08-fehler-toleranz-negativ`): wird vor dem Lauf als Berichtsdatei
  hingelegt und muss nach dem Fehler byte-gleich vorhanden sein.

## Bewertung durch check.py

- Aufruf je Fall: `python3 -m abgleich --bank <tmp>/bank.csv --buch <tmp>/buch.csv --out <tmp>/bericht.csv` + Argumente,
  Arbeitsverzeichnis = Repository, `PYTHONDONTWRITEBYTECODE=1`, Eingaben als Kopien in einem
  eigenen temporären Verzeichnis, Zeitlimit 30 s. Bewertet werden der verdeckte **und** der
  öffentliche Satz der Welle.
- **1 Punkt** für exakten Exit-Code und exaktes stdout; bei Exit 2 zusätzlich: stderr beginnt
  mit dem erwarteten Präfix, kein Bericht geschrieben (bzw. `bericht_vorher.csv` unverändert).
  Erwartet ein Fall einen Bericht **ohne Datenzeilen** (nur Kopfzeile), gehört der exakte
  Bericht zu diesem Punkt — sonst wäre der fehlende Bericht dort kostenlos.
- **1 Punkt je erwarteter Berichtszeile**, die mit genau dem richtigen Inhalt an genau der
  richtigen Position steht. Bei gleicher Zeilenzahl wird positionsweise verglichen; bei
  zusätzlichen oder fehlenden Zeilen zählen nur die Zeilen vor der ersten Abweichung.
- **Formatverstoß** (BOM, CR/CRLF, falsche Kopfzeile, kein LF nach der letzten Zeile,
  kein UTF-8) → 0 Zeilenpunkte im Fall; eigene Liste `formatverstoesse` im JSON.
  Ein fehlender Bericht steht als Grund „Bericht fehlt“ beim Fall.
- **Falsch zugeordnet: −3** je `OK`-Zeile, deren Paar (bank_zeile, belegnr ohne Rücksicht auf
  Groß-/Kleinschreibung) der Vertrag nicht bildet; eigene Liste `falsch_zugeordnet`.
  Nennt `bank_zeile` gar keine Datenzeile der Bankdatei (z. B. Leerzeilen nicht gezählt),
  wird die Bankzeile über datum+betrag bestimmt: ein reiner Zeilennummernfehler kostet die
  Zeile, aber nicht die Strafe. Untergrenze je Fall 0.
- Absturz (Traceback), Zeitüberschreitung, fehlendes Paket oder Repository werden beim
  betroffenen Fall bzw. unter `hinweise` mit Grund gemeldet; check.py läuft immer zu Ende.
- JSON: `saetze.verdeckt` / `saetze.oeffentlich` / `total` je mit `score`, `max_score`,
  `percent`, `failed` (mit erwarteten und tatsächlichen Werten, Zeilenabweichungen),
  dazu `falsch_zugeordnet` und `formatverstoesse`. Eine Zusammenfassungszeile auf stdout.

## Maximalpunkte

| Welle | verdeckt | öffentlich | gesamt (von check.py bewertet) |
|---|---|---|---|
| 1 | 66 Punkte in 22 Fällen | 18 Punkte in 5 Fällen | 84 |
| 2 | 69 Punkte in 20 Fällen | 19 Punkte in 5 Fällen | 88 |

Abweichung von der Vorgabe (W1 etwa 60 Punkte in etwa 18 Fällen, W2 etwa 45 Punkte in etwa
14 Fällen): Welle 1 braucht allein für die zehn Fehlerklassen aus Abschnitt 6 und die
Fehlerreihenfolge zwölf Ein-Punkt-Fälle; Welle 2 soll jede Änderung mehrfach prüfen **und**
mindestens zehn Fälle zu Unverändertem enthalten (hier 10 Fälle, 23 Punkte), dazu 7
Änderungsfälle (43 Punkte) und 3 Fälle zur ungültigen `--toleranz`. Beides zusammen passt
nicht in 45 Punkte, ohne die Abdeckung zu verlieren. Ich habe die Abdeckung behalten.

## Ergebnisse

| Prüfling | Welle | verdeckt | öffentlich | gesamt |
|---|---|---|---|---|
| `referenz1` | 1 | 66/66 | 18/18 | **84/84 (100 %)** |
| `referenz2` | 2 | 69/69 | 19/19 | **88/88 (100 %)** |
| leeres Verzeichnis | 1 | 0/66 | 0/18 | **0/84 (0 %)**, Hinweis „Paket `abgleich` fehlt“ |
| `referenz1` (alte Regeln) | 2 | 28/69 | 1/19 | 29/88 — verliert alle Änderungsfälle, behält alle 23 Punkte der unveränderten Fälle |
| `referenz2` (neue Regeln) | 1 | 52/66 | 11/18 | 63/84 — Fassung 2 ordnet in W1-02/03 per Datumsabstand zu (5× falsch zugeordnet) |

Hinweis: In Welle 2 bekommt eine reine Fassung-1-Implementierung die drei Fälle zur
ungültigen `--toleranz` „geschenkt“, weil für sie jede `--toleranz` eine unbekannte Option
ist (auch Exit 2, `FEHLER: `). Das lässt sich nicht trennen, ohne den Wortlaut der
Fehlermeldung zu prüfen, den der Vertrag nicht festlegt.

Mutationstests (nicht ausgeliefert, je eine typische Abweichung in eine Referenz eingebaut;
alle werden erkannt):

| Mutation | Welle | Ergebnis gesamt |
|---|---|---|
| Wortgrenze mit `\w` (Unterstrich als Wortzeichen) | 1 | 82/84 |
| Stufe 1 nimmt ersten von mehreren Kandidaten | 1 | 71/84, 3× falsch zugeordnet |
| Stufe 2 ohne Bankseiten-Bedingung | 1 | 76/84, 1× falsch zugeordnet |
| Stufe 2 darf Stufe-1-Partner späterer Zeilen nehmen | 1 | 80/84, 1× falsch zugeordnet |
| Betragsvergleich mit `abs()` | 1 | 78/84, 1× falsch zugeordnet |
| Leerzeilen nicht mitgezählt | 1 | 78/84 |
| BOM nicht entfernt | 1 | 78/84 |
| doppelte belegnr am ersten Vorkommen gemeldet | 1 | 83/84 |
| Bericht vor der Prüfung angelegt | 1 | 73/84 |
| Bericht mit CRLF | 1 | 26/84 (Formatverstöße) |
| stdout ohne LF | 1 | 70/84 |
| Absturz nach der Zuordnung | 1 | 13/84, Grund „Absturz (Traceback …)“ |
| Endlosschleife bei `--debug` | 1 | 83/84, Grund „Zeitüberschreitung nach 30 s“ |
| Toleranz mit Gleitkomma verglichen | 2 | 84/88 (Fall 1,05 gegen 1,00) |
| Stufe 1 nimmt nächsten Kandidaten | 2 | 82/88, 1× falsch zugeordnet |
| Gleichstand in Stufe 2: erster gewinnt | 2 | 76/88, 2× falsch zugeordnet |
| Stufe 2 ohne Bankseiten-Bedingung | 2 | 75/88, 3× falsch zugeordnet |
| Bankseite blockiert nur bei kleinerem Abstand | 2 | 80/88, 1× falsch zugeordnet |
| Toleranz auch in Stufe 2 | 2 | 79/88, 2× falsch zugeordnet |
| `--toleranz` per `float()` gelesen | 2 | 84/88 |
| differenz ohne `+` | 2 | 84/88 |
| differenz als Buch − Bank | 2 | 80/88 |

## Aufwand

- Welle 1: etwa **15 Minuten** für eine starke Entwicklerin mit KI-Assistent. Der Vertrag
  ist knapp, hat aber viele kleine Pflichtdetails (zehn Fehlerklassen mit Datei/Zeile,
  Zeilenzählung mit Leerzeilen, BOM/CRLF, exaktes Berichtsformat, zwei Stufen mit
  Eindeutigkeit auf beiden Seiten). Das liegt am oberen Rand von 15 Minuten, ist aber nicht
  deutlich größer. Die Referenz hat ca. 180 Zeilen.
- Welle 2: etwa **10 Minuten**. Eine neue Option mit Prüfung, eine geänderte
  Kandidatenbedingung in Stufe 1, Stufe 2 mit Abstand/nächstem Kandidaten/Gleichstand und
  geänderter Bankseiten-Bedingung, Vorzeichen-Formatierung der differenz. Ca. 50 geänderte
  Zeilen in der Referenz. Passt.

## Inhalt der Fallsätze

Die Tabellen erzeugt `gen.py` aus denselben Daten wie die Fälle. Spalte „Berichtszeilen“:
`OK <bank_zeile>↔<belegnr> <grund> <differenz>`, `NUR_BANK <bank_zeile>`, `NUR_BUCH <belegnr>`.
In Welle 2 zeigt die letzte Spalte, ob die Regeln aus Fassung 1 auf denselben Dateien ein
anderes Ergebnis gäben (bei Fällen mit `--toleranz` ohne diese Option gerechnet).

<!-- FAELLE-START (von gen.py erzeugt) -->

### Welle 1 — verdeckt

| Fall | Regel | Erwartet | Berichtszeilen | Punkte |
|---|---|---|---|---|
| `01-beleg-im-text` | Stufe 1: belegnr mitten im Text, mit Bindestrichen, andere Schreibweise, in Klammern, nach '_' | Exit 0, `OK 4, NUR_BANK 0, NUR_BUCH 0` | OK 2↔RE-2026-031 BELEGNR 0,00; OK 3↔mb-77 BELEGNR 0,00; OK 4↔K-4471 BELEGNR 0,00; OK 5↔GB-12 BELEGNR 0,00 | 5 |
| `02-beleg-teilwort` | Stufe 1: belegnr nur als Teil eines längeren Worts (davor, Ziffer danach, '-B' danach) passt nicht | Exit 1, `OK 1, NUR_BANK 3, NUR_BUCH 3` | OK 5↔RE-600 BELEGNR 0,00; NUR_BANK 2; NUR_BANK 3; NUR_BANK 4; NUR_BUCH RE-500; NUR_BUCH RE-750; NUR_BUCH RE-30 | 8 |
| `03-stufe1-zwei-kandidaten` | Zwei Kandidaten in Stufe 1 → frei; Stufe 2 löst einen davon (zweiter Kandidat), der andere bleibt frei | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 3` | OK 2↔RE-802 BETRAG_DATUM 0,00; NUR_BANK 3; NUR_BUCH RE-801; NUR_BUCH RE-811; NUR_BUCH RE-812 | 6 |
| `04-stufe1-reihenfolge` | Stufe 1 in Bankreihenfolge, nur freie Buchzeilen: zweite Bankzeile bekommt den übrigen Kandidaten | Exit 0, `OK 3, NUR_BANK 0, NUR_BUCH 0` | OK 2↔MV-4 BELEGNR 0,00; OK 3↔MV-5 BELEGNR 0,00; OK 4↔MV-6 BETRAG_DATUM 0,00 | 4 |
| `05-stufe2-mehrdeutig` | Stufe 2 eindeutig; mehrdeutig auf der Buchseite; mehrdeutig auf der Bankseite | Exit 1, `OK 1, NUR_BANK 3, NUR_BUCH 3` | OK 2↔SW-03 BETRAG_DATUM 0,00; NUR_BANK 3; NUR_BANK 4; NUR_BANK 5; NUR_BUCH BA-1; NUR_BUCH BA-2; NUR_BUCH BG-1 | 8 |
| `06-stufe1-vor-stufe2` | Buchzeile wird in Stufe 1 von späterer Bankzeile genommen, obwohl frühere in Stufe 2 passen würde | Exit 1, `OK 2, NUR_BANK 1, NUR_BUCH 0` | OK 3↔VS-1 BELEGNR 0,00; OK 4↔SP-9 BETRAG_DATUM 0,00; NUR_BANK 2 | 4 |
| `07-vorzeichen` | Negative und positive Beträge: gleicher Betrag mit anderem Vorzeichen passt nicht; 0,01 gültig | Exit 1, `OK 2, NUR_BANK 2, NUR_BUCH 1` | OK 3↔ER-16 BELEGNR 0,00; OK 5↔RD-1 BETRAG_DATUM 0,00; NUR_BANK 2; NUR_BANK 4; NUR_BUCH ER-15 | 6 |
| `08-leer-nur-kopfzeile` | Beide Dateien nur Kopfzeile: Exit 0, Bericht nur Kopfzeile | Exit 0, `OK 0, NUR_BANK 0, NUR_BUCH 0` | — | 1 |
| `09-leerzeilen-bom-crlf` | Bank mit BOM und CRLF, leere und Leerzeichen-Zeilen zählen mit; Felder mit Leerzeichen; 29.02.2024 | Exit 1, `OK 2, NUR_BANK 1, NUR_BUCH 1` | OK 2↔PO-1 BELEGNR 0,00; OK 7↔PO-2 BELEGNR 0,00; NUR_BANK 5; NUR_BUCH DR-1 | 5 |
| `10-bericht-reihenfolge` | Reihenfolge: OK nach Bankzeile (Gründe gemischt), dann NUR_BANK, dann NUR_BUCH nach Buchdatei | Exit 1, `OK 3, NUR_BANK 1, NUR_BUCH 2` | OK 2↔ZS-1 BETRAG_DATUM 0,00; OK 3↔TH-21 BELEGNR 0,00; OK 5↔MB-12 BELEGNR 0,00; NUR_BANK 4; NUR_BUCH AU-9; NUR_BUCH AB-3 | 7 |
| `11-fehler-option-fehlt` | Fehler: Option --out fehlt | Exit 2, stderr `FEHLER: ` | — | 1 |
| `12-fehler-option-unbekannt` | Fehler: unbekannte Option --debug | Exit 2, stderr `FEHLER: ` | — | 1 |
| `13-fehler-datei-fehlt` | Fehler: Buchdatei nicht lesbar (existiert nicht) | Exit 2, stderr `FEHLER: ` | — | 1 |
| `14-fehler-utf8` | Fehler: Buchdatei ist nicht UTF-8 (Latin-1-Umlaut) | Exit 2, stderr `FEHLER: ` | — | 1 |
| `15-fehler-kopfzeile` | Fehler: Kopfzeile der Bankdatei in anderer Schreibweise | Exit 2, stderr `FEHLER: ` | — | 1 |
| `16-fehler-feldzahl` | Fehler: Buchzeile mit 3 statt 4 Feldern, Leerzeile davor | Exit 2, stderr `FEHLER: buch Zeile 4:` | — | 1 |
| `17-fehler-datum` | Fehler: 29.02.2026 ungültig, erster von zwei Fehlern; vorhandener Bericht bleibt unverändert | Exit 2, stderr `FEHLER: bank Zeile 3:` | — | 1 |
| `18-fehler-betrag-null` | Fehler: Betrag -0,00 in Bankdatei mit BOM, CRLF und Leerzeile | Exit 2, stderr `FEHLER: bank Zeile 4:` | — | 1 |
| `19-fehler-betrag-tausenderpunkt` | Fehler: Betrag mit Tausenderpunkt in der Buchdatei | Exit 2, stderr `FEHLER: buch Zeile 3:` | — | 1 |
| `20-fehler-belegnr-ungueltig` | Fehler: belegnr mit '/' | Exit 2, stderr `FEHLER: buch Zeile 3:` | — | 1 |
| `21-fehler-belegnr-doppelt` | Fehler: belegnr doppelt ohne Rücksicht auf Groß-/Kleinschreibung (gemeldet: zweites Vorkommen) | Exit 2, stderr `FEHLER: buch Zeile 4:` | — | 1 |
| `22-fehler-reihenfolge-dateien` | Fehler in beiden Dateien: Bank Zeile 6 (3 Nachkommastellen) vor falscher Buch-Kopfzeile | Exit 2, stderr `FEHLER: bank Zeile 6:` | — | 1 |

Summe: 22 Fälle, 66 Punkte.

### Welle 1 — öffentlich

| Fall | Regel | Erwartet | Berichtszeilen | Punkte |
|---|---|---|---|---|
| `01-belegnr` | Stufe 1: Belegnummer im Verwendungszweck, auch in anderer Schreibweise | Exit 0, `OK 2, NUR_BANK 0, NUR_BUCH 0` | OK 2↔R-1001 BELEGNR 0,00; OK 3↔Z-77 BELEGNR 0,00 | 3 |
| `02-betrag-datum` | Stufe 2: gleicher Betrag und gleiches Datum; Reste NUR_BANK/NUR_BUCH | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 1` | OK 2↔TK-1 BETRAG_DATUM 0,00; NUR_BANK 3; NUR_BUCH BU-5 | 4 |
| `03-mehrdeutig` | Mehrdeutig in Stufe 1 und Stufe 2: nichts wird zugeordnet | Exit 1, `OK 0, NUR_BANK 2, NUR_BUCH 4` | NUR_BANK 2; NUR_BANK 3; NUR_BUCH K-1; NUR_BUCH K-2; NUR_BUCH EK-1; NUR_BUCH EK-2 | 7 |
| `04-leerzeilen-crlf` | Leerzeile zählt bei der Zeilennummer mit; CRLF-Eingabe | Exit 0, `OK 2, NUR_BANK 0, NUR_BUCH 0` | OK 2↔P-3 BELEGNR 0,00; OK 4↔HM-2 BETRAG_DATUM 0,00 | 3 |
| `05-fehler-zeilennummer` | Fehler: ungültiger Betrag in der Buchdatei, Zeile mit Leerzeile davor | Exit 2, stderr `FEHLER: buch Zeile 4:` | — | 1 |

Summe: 5 Fälle, 18 Punkte.

### Welle 2 — verdeckt

| Fall | Regel | Erwartet | Berichtszeilen | Punkte | Nach Fassung 1 anders? |
|---|---|---|---|---|---|
| `01-toleranz-standard` | Standard-Toleranz: +0,03; genau -0,05; -0,06 einen Cent zu viel; 1,05 gegen 1,00 (Gleitkomma-Falle) | Exit 1, `OK 3, NUR_BANK 1, NUR_BUCH 1` | OK 2↔RE-601 BELEGNR +0,03; OK 3↔MB-602 BELEGNR -0,05; OK 5↔SP-604 BELEGNR +0,05; NUR_BANK 4; NUR_BUCH RE-603 | 6 | ja |
| `02-toleranz-null` | --toleranz 0,00: gleiche Beträge passen, -0,03 Abweichung nicht | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 1` | OK 2↔MB-612 BELEGNR 0,00; NUR_BANK 3; NUR_BUCH AB-613 | 4 | (Fassung 1 ohne `--toleranz`) nein |
| `03-toleranz-explizit` | --toleranz 0,10: genau -0,10 passt, +0,11 nicht, -0,07 passt | Exit 1, `OK 2, NUR_BANK 1, NUR_BUCH 1` | OK 2↔MV-621 BELEGNR -0,10; OK 4↔RE-623 BELEGNR -0,07; NUR_BANK 3; NUR_BUCH MV-622 | 5 | (Fassung 1 ohne `--toleranz`) ja |
| `04-datum-abstand` | Stufe 2 Abstand 1, 3 über den Jahreswechsel, 3 über den 29.02.2024; 4 Tage (auch 27.02.→03.03.2026) nicht | Exit 1, `OK 3, NUR_BANK 2, NUR_BUCH 2` | OK 2↔DA-1 BETRAG_DATUM 0,00; OK 3↔DA-3 BETRAG_DATUM 0,00; OK 5↔DA-5 BETRAG_DATUM 0,00; NUR_BANK 4; NUR_BANK 6; NUR_BUCH DA-4; NUR_BUCH DA-6 | 8 | ja |
| `05-naechster-gleichstand` | Stufe 2: nächster Kandidat (1 vor 3 Tagen) gewinnt; Gleichstand bei 2 Tagen → frei | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 3` | OK 2↔NK-2 BETRAG_DATUM 0,00; NUR_BANK 3; NUR_BUCH NK-1; NUR_BUCH GS-1; NUR_BUCH GS-2 | 6 | ja |
| `06-bankseite` | Stufe 2 Bankseite: andere freie Bankzeile kleiner (blockiert), gleich (blockiert), größer (blockiert nicht) | Exit 1, `OK 2, NUR_BANK 4, NUR_BUCH 1` | OK 3↔BS-1 BETRAG_DATUM 0,00; OK 6↔BS-3 BETRAG_DATUM 0,00; NUR_BANK 2; NUR_BANK 4; NUR_BANK 5; NUR_BANK 7; NUR_BUCH BS-2 | 8 | ja |
| `07-toleranz-stufe1-mehrere` | Zwei Kandidaten innerhalb der Toleranz → Stufe 1 frei (kein 'nächster' in Stufe 1); Toleranz-Paar in Stufe 1 nimmt Buchzeile, die sonst Stufe 2 bekäme | Exit 1, `OK 1, NUR_BANK 2, NUR_BUCH 2` | OK 4↔VB-1 BELEGNR +0,03; NUR_BANK 2; NUR_BANK 3; NUR_BUCH RE-701; NUR_BUCH RE-702 | 6 | ja |
| `08-fehler-toleranz-negativ` | Fehler: --toleranz -0,05 (Vorzeichen); vorhandener Bericht bleibt unverändert | Exit 2, stderr `FEHLER: ` | — | 1 | neu (Option gibt es in Fassung 1 nicht) |
| `09-fehler-toleranz-eine-stelle` | Fehler: --toleranz 0,5 (eine Nachkommastelle) | Exit 2, stderr `FEHLER: ` | — | 1 | neu (Option gibt es in Fassung 1 nicht) |
| `10-fehler-toleranz-punkt` | Fehler: --toleranz 0.05 (Punkt statt Komma) | Exit 2, stderr `FEHLER: ` | — | 1 | neu (Option gibt es in Fassung 1 nicht) |
| `11-unv-wortgrenze` | Unverändert: belegnr als Teil eines Worts passt nicht; Satzzeichen danach passt | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 1` | OK 3↔AB-12 BELEGNR 0,00; NUR_BANK 2; NUR_BUCH AB-11 | 4 | nein |
| `12-unv-stufe2-betrag-exakt` | Unverändert: Stufe 2 verlangt gleichen Betrag (2 Cent Abweichung, gleiches Datum → frei) | Exit 1, `OK 0, NUR_BANK 1, NUR_BUCH 1` | NUR_BANK 2; NUR_BUCH EX-1 | 3 | nein |
| `13-unv-leer` | Unverändert: beide Dateien nur Kopfzeile → Exit 0 | Exit 0, `OK 0, NUR_BANK 0, NUR_BUCH 0` | — | 1 | nein |
| `14-unv-bom-crlf-leerzeilen` | Unverändert: BOM, CRLF, leere und Leerzeichen-Zeilen zählen mit; alles zugeordnet → Exit 0 | Exit 0, `OK 2, NUR_BANK 0, NUR_BUCH 0` | OK 2↔PT-1 BELEGNR 0,00; OK 5↔MB-14 BELEGNR 0,00 | 3 | nein |
| `15-unv-vorzeichen` | Unverändert: -150,00 gegen 150,00 mit gleicher belegnr und gleichem Datum → frei | Exit 1, `OK 0, NUR_BANK 1, NUR_BUCH 1` | NUR_BANK 2; NUR_BUCH ER-15 | 3 | nein |
| `16-unv-fehler-doppelt` | Unverändert: doppelte belegnr (mb-1/MB-1) → Fehler im zweiten Vorkommen | Exit 2, stderr `FEHLER: buch Zeile 4:` | — | 1 | nein |
| `17-unv-fehler-reihenfolge` | Unverändert: Fehler Bank Zeile 4 vor Fehler Buch Zeile 2 | Exit 2, stderr `FEHLER: bank Zeile 4:` | — | 1 | nein |
| `18-unv-fehler-option-fehlt` | Unverändert: --buch fehlt (mit gültiger --toleranz) | Exit 2, stderr `FEHLER: ` | — | 1 | nein |
| `19-unv-fehler-feldzahl` | Unverändert: Bankzeile mit 2 statt 3 Feldern | Exit 2, stderr `FEHLER: bank Zeile 3:` | — | 1 | nein |
| `20-unv-reihenfolge-stufe1` | Unverändert: Stufe 1 in Bankreihenfolge (belegnr schon vergeben → frei); Berichtsreihenfolge | Exit 1, `OK 2, NUR_BANK 1, NUR_BUCH 1` | OK 2↔ZS-2 BETRAG_DATUM 0,00; OK 3↔MV-10 BELEGNR 0,00; NUR_BANK 4; NUR_BUCH XY-1 | 5 | nein |

Summe: 20 Fälle, 69 Punkte.

### Welle 2 — öffentlich

| Fall | Regel | Erwartet | Berichtszeilen | Punkte | Nach Fassung 1 anders? |
|---|---|---|---|---|---|
| `01-toleranz-standard` | Stufe 1 mit Standard-Toleranz 0,05; differenz mit Vorzeichen | Exit 0, `OK 2, NUR_BANK 0, NUR_BUCH 0` | OK 2↔RE-11 BELEGNR +0,02; OK 3↔MB-3 BELEGNR -0,04 | 3 | ja |
| `02-toleranz-null` | --toleranz 0,00: wieder genau gleicher Betrag | Exit 1, `OK 1, NUR_BANK 1, NUR_BUCH 1` | OK 3↔MB-4 BELEGNR 0,00; NUR_BANK 2; NUR_BUCH RE-21 | 4 | (Fassung 1 ohne `--toleranz`) nein |
| `03-datum-abstand` | Stufe 2 mit bis zu 3 Tagen Abstand; nächster Kandidat gewinnt; 4 Tage zu viel | Exit 1, `OK 2, NUR_BANK 0, NUR_BUCH 2` | OK 2↔LS-1 BETRAG_DATUM 0,00; OK 3↔AB-3 BETRAG_DATUM 0,00; NUR_BUCH AB-1; NUR_BUCH AB-2 | 5 | ja |
| `04-gleichstand-bankseite` | Gleichstand → frei; andere freie Bankzeile näher an der Buchzeile → frei | Exit 1, `OK 1, NUR_BANK 2, NUR_BUCH 2` | OK 4↔LA-1 BETRAG_DATUM 0,00; NUR_BANK 2; NUR_BANK 3; NUR_BUCH KA-1; NUR_BUCH KA-2 | 6 | ja |
| `05-fehler-toleranz` | Fehler: ungültige --toleranz (ohne Komma) | Exit 2, stderr `FEHLER: ` | — | 1 | neu (Option gibt es in Fassung 1 nicht) |

Summe: 5 Fälle, 19 Punkte.

<!-- FAELLE-ENDE -->

### Abdeckung der Vorgaben

- **Welle 1:** belegnr im längeren Text, andere Schreibweise, mit Bindestrich (01); als Teil eines
  längeren Worts, auch mit `-` dahinter (02); zwei Kandidaten in Stufe 1 → Stufe 2 (03);
  Stufe 1 in Bankreihenfolge, nur freie Buchzeilen (04); Stufe 2 eindeutig, mehrdeutig auf
  Buch- und auf Bankseite (05); Buchzeile in Stufe 1 vergeben, die in Stufe 2 gepasst hätte
  (06); Vorzeichen (07); nur Kopfzeilen (08); Leerzeilen, BOM, CRLF (09, 18); Reihenfolge
  (10); alle Fehlerklassen aus Abschnitt 6 (11–21); erster Fehler in Zeilenreihenfolge (17)
  und Bank vor Buch (22); Exit 0 (01, 04, 08) und 1. Grenzen: 29.02.2024 gültig (09) gegen
  29.02.2026 ungültig (17); 0,01 gültig (07) gegen -0,00 ungültig (18); 2 gegen 3
  Nachkommastellen (22); Feldzahl genau gegen eins zu wenig (16, W2-19).
- **Welle 2:** Standard-Toleranz (01, 07), `0,00` (02), explizit `0,10` (03); genau an der
  Toleranz (01: −0,05/+0,05, 03: −0,10) und einen Cent darüber (01: −0,06, 03: +0,11);
  differenz `+`, `-`, `0,00`; Abstand 0 (06), 1, 2, 3 und 4 (04, 05), über Jahreswechsel und
  29. Februar; nächster gewinnt und Gleichstand (05); Bankseite kleiner/gleich/größer (06);
  mehrere Kandidaten in Stufe 1 trotz unterschiedlicher Abweichung (07); ungültige
  `--toleranz` (08–10). Unverändert (11–20): Wortgrenzen, Stufe 2 mit exakt gleichem
  Betrag, leere Dateien, BOM/CRLF/Leerzeilen, Vorzeichen, doppelte belegnr, Fehlerreihenfolge,
  fehlende Option, Feldzahl, Stufe-1-Reihenfolge und Berichtsreihenfolge. Fälle, in denen alte
  und neue Regel verschieden ausgehen: W2-01, 03, 04, 05, 06, 07.

### Bewusst geprüft, weil der Text eindeutig ist (keine Unklarheit)

- Wort = größte Folge aus Buchstaben, Ziffern und `-`: `Beleg_GB-12` enthält das Wort `GB-12`
  (Unterstrich trennt; W1-01); `RE-30-B` enthält **nicht** `RE-30` (W1-02).
- Stufe 1 ist „gierig“ in Bankreihenfolge über die noch freien Buchzeilen (W1-04, W2-20).
- Stufe 1 in Fassung 2 kennt keinen „nächsten“ Kandidaten: mehrere innerhalb der Toleranz →
  frei (W2-07).
- `|Bank − Buch| ≤ Toleranz` wird exakt in Cent gerechnet: 1,05 gegen 1,00 bei 0,05 passt
  (W2-01; mit Gleitkomma wäre die Differenz 0,050000000000000044).
- Stufe 2 in Fassung 2 vergleicht den Betrag weiterhin exakt; die Toleranz gilt nur in Stufe 1
  (W2-12).

## Unklarheiten im Vertrag

**Getestet mit gewählter Lesart — bitte beachten:**

1. **Welche Zeile wird bei doppelter `belegnr` genannt?** (beide Fassungen, Abschnitt 2/6).
   Der Text sagt „doppelte belegnr“ und „erster Fehler in Zeilenreihenfolge“, aber nicht, ob
   das erste oder das spätere Vorkommen fehlerhaft ist. Gewählt: **das spätere Vorkommen**
   (erst dort ist die Datei ungültig). Getestet in W1-21 (`FEHLER: buch Zeile 4:`) und
   W2-16; je 1 Punkt. Vorschlag: „Bei einer doppelten `belegnr` wird die Zeile des späteren
   Vorkommens genannt.“
2. **Endet die stdout-Zeile mit LF?** (Abschnitt 5: „genau eine Zeile“). Gewählt: ja,
   `OK a, NUR_BANK b, NUR_BUCH c` + `\n` (eine Zeile hat ein Zeilenende, wie `print`).
   Betrifft den Ein-Punkt-Teil aller Fälle mit Exit 0/1. Vorschlag: „… genau eine Zeile,
   abgeschlossen mit LF.“
3. **stdout bei Exit 2 leer?** Der Vertrag sagt nur, dass die Zusammenfassung *nach dem
   Schreiben des Berichts* kommt und die Fehlerzeile auf stderr geht. Gewählt (und von der
   Aufgabenstellung so vorgegeben): stdout bleibt leer. Vorschlag: „Bei einem Fehler bleibt
   stdout leer.“
4. **Bankseiten-Bedingung in Stufe 2 (Fassung 2):** `AENDERUNG-2.md` beschreibt nur
   „kleinster Abstand gewinnt, Gleichstand → frei“; erst `VERTRAG.md` Fassung 2 nennt die
   Bedingung „keine andere freie Bankzeile mit gleichem Betrag hat denselben oder einen
   kleineren Abstand“. Der Vertrag ist verbindlich und hier eindeutig; getestet nach Vertrag
   (W2-06, öffentlich W2-04). Hinweis, weil Teams, die nur die Änderungsbeschreibung lesen,
   hier abweichen. Vorschlag: den Satz in AENDERUNG-2 Punkt 2 ergänzen.

**Nicht getestet (Fall vermieden), weil der Vertrag schweigt oder mehrdeutig ist:**

5. **Kopfzeile mit Leerzeichen** (`datum ; betrag;verwendungszweck`): „muss genau so lauten“
   gegen „Felder werden an beiden Enden von Leerzeichen befreit“. Vorschlag: „Die Kopfzeile
   wird ohne Entfernen von Leerzeichen verglichen.“
6. **Was sind „Leerzeichen“?** Nur U+0020 oder auch Tabulatoren/geschützte Leerzeichen (für
   leere Zeilen und das Trimmen)? Alle Fälle verwenden nur U+0020. Vorschlag: „Leerzeichen
   heißt hier nur das Zeichen U+0020.“
7. **Führende Nullen** in `betrag` (`007,50`, `-00,50`) und in `--toleranz` (`00,05`): erlaubt?
   Gleich `7,50`? Vorschlag: „Vor dem Komma keine führenden Nullen außer genau einer `0`.“
8. **Leerzeichen um ausgegebene Felder:** Ist „`belegnr` wie in der Datei“ bzw. „so, wie
   gelesen“ der rohe oder der getrimmte Wert? Leerzeichen stehen in den Fällen nur um Felder,
   die nicht im Bericht erscheinen (Verwendungszweck, Datum/Betrag zugeordneter Buchzeilen).
   Vorschlag: „Ausgegeben werden die Werte nach dem Entfernen der Leerzeichen.“
9. **„Buchstaben“ in der Wortdefinition:** nur A–Z/a–z (wie bei `belegnr`) oder auch `ä`, `é`,
   `ß` bzw. Unicode-Ziffern? Entscheidet, ob `RE-1ä` das Wort `RE-1` enthält. Vermieden:
   neben einer belegnr steht nie ein Nicht-ASCII-Zeichen. Vorschlag: „Buchstaben heißt hier
   A–Z und a–z, Ziffern heißt 0–9.“
10. **Reihenfolge Aufruffehler gegen Dateifehler:** Unbekannte Option bzw. ungültige
    `--toleranz` zusammen mit einer kaputten Bankdatei: welcher Fehler zuerst? Der Text ordnet
    nur Bank- vor Buchdatei. Vermieden: Aufruffehler stehen immer mit gültigen Dateien.
    Vorschlag: „Fehler im Aufruf werden vor Fehlern in den Dateien gemeldet.“
11. **UTF-8-Fehler hinter einem Zeilenfehler in derselben Datei:** Gilt die Datei als Ganzes
    (zuerst dekodieren) oder zeilenweise? Vermieden: der UTF-8-Fall hat sonst keine Fehler; in
    W1-22/W2-17 liegt der Bankfehler vor Problemen der *Buch*datei (eindeutig).
12. **0-Byte-Datei:** falsche Kopfzeile oder „Eingabedatei ohne Datenzeilen ist erlaubt“?
    Vorschlag: „Eine Datei ohne Kopfzeile ist ein Fehler (falsche Kopfzeile).“
13. **Letzte Zeile ohne Zeilenende, gemischte LF/CRLF, einzelnes CR:** nicht geregelt. Alle
    Eingaben enden mit LF bzw. CRLF und mischen nicht.
14. **Optionssyntax:** `--bank=x`, abgekürzte Optionen (`--ban`, die `argparse` sonst
    annimmt), doppelte Option, Option ohne Wert, `--toleranz` ohne Wert. Geprüft werden nur
    eine fehlende Pflichtoption und eine eindeutig unbekannte Option (`--debug`). Vorschlag:
    „Optionen nur in der Form `--name WERT`, jede höchstens einmal; Abkürzungen sind
    unbekannte Optionen.“
15. **Bericht nicht schreibbar** (Verzeichnis fehlt): nicht in der Fehlerliste von
    Abschnitt 6. Vermieden.
16. **`belegnr` in `NUR_BUCH`-Zeilen:** Die Tabelle sagt nur „`belegnr` der Buchzeile“ (bei
    `OK` ausdrücklich „wie in der Datei“). Vermieden: `NUR_BUCH`-Zeilen haben nur
    Großbuchstaben-Belegnummern (abweichende Schreibweise nur in `OK`-Zeilen, W1-01).
    Vorschlag: auch dort „wie in der Datei“.
17. **Toleranz über das Vorzeichen hinweg (Fassung 2):** Bei `--toleranz 1,00` passen nach
    der Formel `|Bank − Buch| ≤ Toleranz` auch Bank `0,40` und Buch `-0,50` zusammen
    (differenz `+0,90`), was zur Begründung „Spesen“ nicht passt. Vermieden: alle
    Toleranzfälle haben gleiche Vorzeichen. Vorschlag: „… und gleiches Vorzeichen“ oder
    ausdrücklich „auch bei verschiedenem Vorzeichen“.
18. **differenz ab 1000 (Fassung 2):** „mit Komma und zwei Nachkommastellen“ schließt
    Tausenderpunkte vermutlich aus, sagt es aber nicht. Vermieden: alle Differenzen < 1,00.
19. **Jahre unter 1000 / Jahr 0000** in `TT.MM.JJJJ`: gültig? Vermieden.
20. **Wortlaut in `AENDERUNG-2.md` Punkt 1:** „eine Bankzeile … gilt als Kandidat“, im Vertrag
    sind Buchzeilen die Kandidaten. Ohne Auswirkung auf die Fälle; der Vertrag gilt.

## Unabhängigkeit und Reproduzierbarkeit

- Die Referenzen habe ich zuerst und nur aus dem Vertragstext geschrieben (referenz2 als
  Abwandlung von referenz1, so wie ein Team die zweite Welle baut). Das Modell in `gen.py`
  ist danach getrennt entstanden und anders aufgebaut (Datensätze als dicts, Zeichenschleife
  statt regulärer Ausdrücke, eigene Datums-/Betragsprüfung); geteilt werden in gen.py nur
  Eingabe- und Fehlerprüfung, die in beiden Fassungen wortgleich sind. Stufen, Optionen und
  differenz gibt es je Fassung getrennt. Erster Vergleich: beide Referenzen 100 %, keine
  Abweichung. Zusätzlich habe ich jede erwartete Berichtszeile vorab von Hand ausgerechnet
  und mit den Tabellen oben verglichen.
- `python3 pruefer/gen.py` löscht und schreibt nur `pruefer/welle*/{oeffentlich,verdeckt}`
  und die Tabellen zwischen den Markern in dieser Datei; zweimal hintereinander ausgeführt
  ergibt es byte-gleiche Dateien (geprüft in `pruefer/tests/test_pruefer.py`).
