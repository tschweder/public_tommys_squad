# Prüfbericht `zins` – Wellen 1 und 2

## 1. Lieferumfang

| Pfad | Inhalt |
|---|---|
| `pruefer/gen.py` | Einziger Ursprung aller Fälle. Die Fälle stehen dort als Daten. Die Erwartungen rechnet ein eigenes Regelmodell aus (Fassung 1 für Welle 1, Fassung 2 für Welle 2; gemeinsamer Code nur für wortgleiche Abschnitte). Es zählt Tage einzeln, rechnet mit exakten `Fraction` und liest Beträge mit einem handgeschriebenen Zustandsautomaten. Keine Zufallszahlen, keine Uhr. Selbsttests: alle Beispiele aus dem Vertragstext; öffentliche und verdeckte Fälle sind verschieden; jede Methode kommt vor; in Welle 2 unterscheiden sich F1 und F2 bei Fällen der Art „A“ und stimmen sonst überein; zinssumme = gerundeter Gesamtzins. Außerdem trägt `gen.py` die Tabellen unten in diesen Bericht ein. |
| `pruefer/welle1/oeffentlich/faelle.json` | 14 öffentliche Beispiele Welle 1 (→ `beispiele/`) |
| `pruefer/welle1/verdeckt/faelle.json` | 52 verdeckte Fälle Welle 1 |
| `pruefer/welle2/oeffentlich/faelle.json` | 12 öffentliche Beispiele Welle 2 (ersetzen `beispiele/`) |
| `pruefer/welle2/verdeckt/faelle.json` | 31 verdeckte Fälle Welle 2 |
| `pruefer/check.py` | Der Prüfer (nur Standardbibliothek) |
| `pruefer/referenz1/`, `pruefer/referenz2/` | Referenzimplementierungen Fassung 1 / Fassung 2, je als Team-Repository (Paket `zins` im Wurzelverzeichnis) |
| `pruefer/tests/test_pruefer.py` | eigene pytest-Tests: Generator byteweise reproduzierbar, Referenzen 100 %, leeres Verzeichnis 0 |

`python3 pruefer/gen.py` erzeugt alle vier `faelle.json` byteweise gleich neu (zweimal laufen lassen, SHA-256 verglichen).

## 2. Punkte, Referenzergebnisse, Bauzeit

Ein Punkt je Fall.

| Welle | verdeckt | öffentlich | **Maximum gesamt** |
|---|---|---|---|
| 1 | 52 | 14 | **66** |
| 2 | 31 (13 „A“ = geändert, 3 „A=“, 15 „U“ = unverändert) | 12 | **43** |

Die verdeckte Menge in Welle 1 ist mit 52 etwas größer als die angepeilten etwa 45. Der Grund ist die Pflichtliste: jede Methode einzeln in `zinstage` und in `jahresanteil`, dazu vier Fraction-Fälle und beide Halbcent-Richtungen. Ich habe lieber einen Fall mehr behalten als eine verlangte Regel weggelassen.

Ergebnisse von `check.py` (Endlauf):

| Repository | Welle 1 | Welle 2 |
|---|---|---|
| `referenz1` (Fassung 1) | **66/66 (100 %)** | 27/43 (62,8 %) – erwartet: genau die 16 Fälle der Art „A“ (13 verdeckt, 3 öffentlich) fallen weg |
| `referenz2` (Fassung 2) | 61/66 (92,4 %) – erwartet: Februar-Regel und Plan-Rundung | **43/43 (100 %)** |
| leeres Verzeichnis | 0/66 (0 %), läuft durch: „Import fehlgeschlagen: ModuleNotFoundError“ | 0/43 (0 %) |

Gegenproben: `referenz1` in Welle 2 und `referenz2` in Welle 1 zeigen, dass die Sammlungen die Änderungen trennen. Eine Fassung-1-Lösung verliert in Welle 2 genau die Änderungsfälle und behält alle unveränderten. Zusätzlich habe ich `check.py` mit einer absichtlich beschädigten Fassung geprüft: Endlosschleife in einem Fall, `os._exit` in einem Fall, `print` auf stdout, falscher Rückgabetyp, fehlende Funktion. Ebenso mit einem Paket, das beim Import abstürzt oder hängt, und mit einem fehlenden Repository. Jedes Mal liefen nur die betroffenen Fälle verloren, und der Prüfer lief mit Begründung zu Ende.

**Bauzeit (Schätzung, starke Entwicklerin mit KI-Assistent):** Welle 1 etwa 15–20 Minuten. Acht Funktionen, eine NamedTuple, vier Zählmethoden, exaktes Runden, Parser und Formatierer. Das ist nicht deutlich größer als 15 Minuten, aber die Fallen (ACT/ACT-Tagesgrenze, exakte Fractions, Vorzeichen der gerundeten Null) brauchen genaues Lesen. Welle 2 etwa 5–10 Minuten: zwei örtlich begrenzte Regeln. Der Vertrag ist für den Rahmen angemessen groß; ich habe nichts gekürzt.

## 3. Wie `check.py` bewertet

- Je Sammlung (verdeckt, öffentlich) wird `faelle.json` in ein temporäres Verzeichnis kopiert. Ein frischer Unterprozess startet mit `sys.executable -s`, Arbeitsverzeichnis = Repository, `PYTHONDONTWRITEBYTECODE=1`, ohne `PYTHON*`-Umgebungsvariablen und mit `sys.path[0]` = Repository. Er importiert `zins` und prüft dabei, dass das Paket wirklich aus dem Repository stammt.
- Aufruf **positionell** in der Reihenfolge der Vertragssignatur. Umwandlung: Daten → `date`; Beträge und Sätze als Text → `Decimal`, mit `/` → `Fraction` (nur bei `runden`); JSON-Ganzzahl → `int`; `{"float": "…"}` → `float`. `plan` → Liste von `zins.Zeile(start, ende, tage, Decimal)` des Teams.
- Vergleich: `Decimal` als Typ und `str(ergebnis)` exakt; `Fraction` als Typ und nach Wert; `int` als Typ (nicht `bool`, nicht `float`) und nach Wert; `str` exakt. `zinsplan` muss eine Liste sein; je Zeile werden die Felder `start`, `ende`, `tage` und `zins` über ihre Namen verglichen (date, int, Decimal-Text). Erwartete Fehler gelten, wenn die Ausnahme eine Instanz von `ValueError` bzw. `TypeError` ist (Unterklassen zählen).
- Zeitgrenze je Fall (Standard 10 s, `--timeout`) und für den Import (30 s, `--import-timeout`). Nach einer Zeitüberschreitung oder einem Absturz zählt der Fall 0, und für die restlichen Fälle startet ein neuer Prozess. Das ist die einzige Abweichung von „ein Prozess je Sammlung“; sie ist nötig, damit ein hängender Fall nicht alle übrigen kostet.
- Ausgabe-JSON: `sets.verdeckt` / `sets.oeffentlich` mit `score`, `max_score`, `percent`, `failed` (je Fall: Nummer, Funktion, Argumente, `erwartet`, `tatsaechlich`, `grund`) und `hinweise` (Importfehler, Abstürze, Zeitüberschreitungen). Dazu `total` mit `score`, `max_score`, `percent` und `failed_count`. Auf stdout erscheint eine Zusammenfassung in einer Zeile.

## 4. Verdeckte Fälle Welle 1 (Fassung 1)

Legende: `⍽` = geschütztes Leerzeichen U+00A0. **Fett** = erwartete Ausnahme.

<!-- TABELLE:welle1-verdeckt -->
| Nr | Funktion | Argumente | Regel | Erwartet |
|---|---|---|---|---|
| 1 | zinstage | "2025-01-31", "2025-04-15", "30/360" | 2.1 30/360: 31. am Anfang | 75 |
| 2 | zinstage | "2025-06-10", "2025-08-31", "30/360" | 2.1 30/360: 31. am Ende | 80 |
| 3 | zinstage | "2025-01-31", "2025-02-28", "30/360" | 2.1 30/360: Februarende nicht angepasst (F1) | 28 |
| 4 | zinstage | "2024-02-29", "2025-02-28", "30/360" | 2.1 30/360: ab 29.02.2024 über Jahresende | 359 |
| 5 | zinstage | "2024-02-20", "2024-03-05", "ACT/360" | 2.1 ACT/360: über 29.02.2024 | 14 |
| 6 | zinstage | "2023-03-01", "2024-03-01", "ACT/365" | 2.1 ACT/365: Jahr mit 29.02. = 366 Tage | 366 |
| 7 | zinstage | "2024-12-15", "2025-01-20", "ACT/ACT" | 2.1 ACT/ACT: über Jahresende | 36 |
| 8 | zinstage | "2025-03-02", "2025-03-01", "ACT/360" | 2 ende < start (ein Tag davor) | **ValueError** |
| 9 | zinstage | "2025-01-01", "2025-02-01", "30E/360" | 2 unbekannte Methode ("30E/360") | **ValueError** |
| 10 | jahresanteil | "2025-01-31", "2025-07-31", "30/360" | 2.2 30/360: 31. → 31., halbes Jahr | "1/2" |
| 11 | jahresanteil | "2024-01-15", "2024-04-15", "ACT/360" | 2.2 ACT/360 im Schaltjahr | "91/360" |
| 12 | jahresanteil | "2024-01-01", "2025-01-01", "ACT/365" | 2.2 ACT/365 auch im Schaltjahr | "366/365" |
| 13 | jahresanteil | "2024-02-10", "2024-03-10", "ACT/ACT" | 2.2 ACT/ACT über 29.02.2024 | "29/366" |
| 14 | jahresanteil | "2023-10-31", "2024-02-29", "ACT/ACT" | 2.2 ACT/ACT über Jahresende (2023/2024) | "7371/22265" |
| 15 | jahresanteil | "2023-07-15", "2025-02-15", "ACT/ACT" | 2.2 ACT/ACT über drei Kalenderjahre | "116/73" |
| 16 | jahresanteil | "2024-12-31", "2025-01-01", "ACT/ACT" | 2.2 ACT/ACT: start = 31.12. zählt nicht (≠ übliches ISDA) | "1/365" |
| 17 | jahresanteil | "2025-05-31", "2025-05-31", "30/360" | 2 ende == start, 30/360 am 31. | "0/1" |
| 18 | jahresanteil | "2025-01-01", "2025-02-01", "act/360" | 2 unbekannte Methode (Kleinschreibung) | **ValueError** |
| 19 | runden | "1.005" | 3 .005 aufrunden (Float-Falle 1.005) | "1.01" |
| 20 | runden | "-2.005" | 3 -.005 von der Null weg | "-2.01" |
| 21 | runden | "1/3" | 3 Fraction 1/3 | "0.33" |
| 22 | runden | "2/3" | 3 Fraction 2/3 | "0.67" |
| 23 | runden | "1/200" | 3 Fraction 1/200 (genau halb) | "0.01" |
| 24 | runden | "-1/200" | 3 Fraction -1/200 (genau halb, negativ) | "-0.01" |
| 25 | runden | "149999999999999999999999999999999999999/10000000000000000000000000000000000000000" | 3 Fraction knapp unter 0,015 exakt runden | "0.01" |
| 26 | zins | "25000", "-0.75", "2024-03-01", "2024-09-01", "ACT/360" | 4 negativer Satz | "-95.83" |
| 27 | zins | "-0.01", "3", "2025-01-01", "2025-02-01", "ACT/365" | 4 betrag < 0 (ein Cent darunter) | **ValueError** |
| 28 | zins | "0", "5", "2025-01-01", "2025-02-01", "ACT/365" | 4 betrag = 0 (genau an der Grenze) | "0.00" |
| 29 | zins | float 1000.0, "3", "2025-01-01", "2025-02-01", "ACT/360" | 1 float als Betrag | **TypeError** |
| 30 | zins | int 15000, "3.25", "2025-01-01", "2025-07-01", "ACT/365" | 1 int als Betrag | "241.75" |
| 31 | zins | "2500", "3", "2025-05-31", "2025-06-03", "30/360" | 4+2.1+3 30/360 am 31. und genau halber Cent | "0.63" |
| 32 | zins | "1000", "-4.5", "2025-03-10", "2025-03-11", "ACT/360" | 4+3 negativer Satz, genau halber Cent | "-0.13" |
| 33 | zins | "24691357802469135780246913.57", "50", "2025-01-01", "2025-12-27", "ACT/360" | 3 exakt rechnen: Zwischenergebnis > 28 Stellen | "12345678901234567890123456.79" |
| 34 | zinsplan | "1000", "5", [2025-01-01, 2025-02-01, 2025-03-01, 2025-04-01], "ACT/360" | 5 Rundung je Periode ≠ gerundeter Gesamtzins | 01-01→02-01: 31 T, 4.31; 02-01→03-01: 28 T, 3.89; 03-01→04-01: 31 T, 4.31 |
| 35 | zinsplan | "7500", "3.1", [2025-01-31, 2025-02-28, 2025-03-31, 2025-04-30], "30/360" | 5+2.1 30/360 mit 31. und Februarende | 01-31→02-28: 28 T, 18.08; 02-28→03-31: 32 T, 20.67; 03-31→04-30: 30 T, 19.38 |
| 36 | zinsplan | "50000", "-0.4", [2024-10-01, 2025-01-01, 2025-04-01], "ACT/ACT" | 5+2.2 ACT/ACT über Jahresende, negativer Satz | 10-01→01-01: 92 T, -50.27; 01-01→04-01: 90 T, -49.32 |
| 37 | zinsplan | "1200", "2", [2024-02-28, 2024-03-01], "ACT/365" | 5 genau zwei Stichtage, über 29.02. | 02-28→03-01: 2 T, 0.13 |
| 38 | zinsplan | "1000", "2", [2025-01-01], "ACT/360" | 5 nur ein Stichtag | **ValueError** |
| 39 | zinsplan | "1000", "2", [2025-01-01, 2025-02-01, 2025-02-01], "ACT/360" | 5 nicht streng aufsteigend (gleiche Daten) | **ValueError** |
| 40 | zinsplan | "1000", float 2.5, [2025-01-01, 2025-02-01], "ACT/360" | 1 float als Satz | **TypeError** |
| 41 | zinssumme | 3 Zeilen | 5 zinssumme = Summe der je Periode gerundeten Zeilen | "12.51" |
| 42 | zinssumme | [] | 5 zinssumme leerer Plan | "0.00" |
| 43 | betrag_lesen | "1.234.567,8" | 6.1 mehrere Tausenderpunkte, eine Nachkommastelle | "1234567.80" |
| 44 | betrag_lesen | "  +42 €" | 6.1 Leerzeichen vorn, +, € mit Leerzeichen | "42.00" |
| 45 | betrag_lesen | "-3.000,05€" | 6.1 negativ, € ohne Leerzeichen | "-3000.05" |
| 46 | betrag_lesen | "12.345" | 6.1 nur Tausenderpunkt, kein Komma | "12345.00" |
| 47 | betrag_lesen | "1.2345,00" | 6.1 Vierergruppe nach Punkt | **ValueError** |
| 48 | betrag_lesen | "1234.567" | 6.1 Gruppen teils ohne Punkt | **ValueError** |
| 49 | betrag_lesen | "12,345" | 6.1 drei Nachkommastellen | **ValueError** |
| 50 | betrag_schreiben | "999.995" | 6.2 Rundung trägt in die Tausender | "1.000,00⍽€" |
| 51 | betrag_schreiben | "-98765.4" | 6.2 negativ mit Tausenderpunkt | "-98.765,40⍽€" |
| 52 | betrag_schreiben | "-0.0049" | 6.2 gerundete negative Null ohne Vorzeichen | "0,00⍽€" |
<!-- /TABELLE:welle1-verdeckt -->

Abdeckung: jede Methode in `zinstage` und `jahresanteil`; der 31. am Anfang und am Ende; der Februar bei 30/360 nicht angepasst; 29.02.2024 bei allen ACT-Methoden; ACT/ACT über das Jahresende und über drei Kalenderjahre; `ende == start` und `ende < start` (genau einen Tag); zwei unbekannte Methoden; .005 und −.005, 1/3, 2/3, 1/200, −1/200 und eine Fraction knapp unter einem halben Cent. Bei `zins`: negativer Satz, Betrag genau 0 und einen Cent darunter, float (TypeError) und int als Betrag, float als Satz. Beim Zinsplan: Rundung je Periode ≠ gerundeter Gesamtzins (Plan 4,31 + 3,89 + 4,31 = 12,51, Gesamtzins 12,50); genau zwei Stichtage und nur einer; gleiche Stichtage. `zinssumme` mit Zeilen und leer. Dazu angenommene und abgelehnte Formen aus 6.1 und bei 6.2 Tausender, negative Werte und die negative gerundete Null.
Fälle, in denen zwei Regeln zusammenwirken: Nr. 31 (30/360 am 31. + genau halber Cent), Nr. 32 (negativer Satz + halber Cent von der Null weg), Nr. 35 (30/360-Plan mit 31. und Februarende + halber Cent 19,375), Nr. 36 (ACT/ACT-Plan über das Jahresende mit negativem Satz; die erste Periode zählt den 01.01. ins neue Jahr), Nr. 37 (genau zwei Stichtage über den 29.02.), Nr. 17 (`ende == start` am 31.), Nr. 50 (Rundung trägt in die Tausender).

## 5. Verdeckte Fälle Welle 2 (Fassung 2)

Art: **A** = geänderte Regel, Fassung 1 ergäbe etwas anderes; **A=** = geänderte Regel berührt, Ergebnis aber gleich (Grenzfall „nicht Monatsende“ bzw. Plan mit einer Periode); **U** = Regel, die Fassung 2 nicht geändert hat (Regressionsschutz).

<!-- TABELLE:welle2-verdeckt -->
| Nr | Art | Funktion | Argumente | Regel | Erwartet (F2) | Fassung 1 ergäbe |
|---|---|---|---|---|---|---|
| 1 | A | zinstage | "2025-02-28", "2025-05-31", "30/360" | 2.1 F2: Februarende am Anfang, 31. am Ende | 90 | 92 |
| 2 | A | zinstage | "2025-01-15", "2025-02-28", "30/360" | 2.1 F2: Februarende am Ende | 45 | 43 |
| 3 | A | zinstage | "2024-02-29", "2024-06-15", "30/360" | 2.1 F2: 29.02. (Schaltjahr) am Anfang | 105 | 106 |
| 4 | A | zinstage | "2023-11-30", "2024-02-29", "30/360" | 2.1 F2: 29.02. (Schaltjahr) am Ende | 90 | 89 |
| 5 | A | zinstage | "2024-02-29", "2025-02-28", "30/360" | 2.1 F2: Februarende an beiden Enden | 360 | 359 |
| 6 | A | zinstage | "2100-02-28", "2100-03-31", "30/360" | 2.1 F2: 28.02.2100 ist Monatsende (kein Schaltjahr) | 30 | 32 |
| 7 | A | zinstage | "2024-02-28", "2024-02-29", "30/360" | 2.1 F2: 28.02. → 29.02.2024 (nur Ende ist Monatsende) | 2 | 1 |
| 8 | A= | zinstage | "2024-02-28", "2024-04-30", "30/360" | 2.1 F2: 28.02.2024 am Anfang ist nicht Monatsende | 62 | gleich |
| 9 | A= | zinstage | "2024-01-31", "2024-02-28", "30/360" | 2.1 F2: 28.02.2024 am Ende ist nicht Monatsende | 28 | gleich |
| 10 | A | jahresanteil | "2025-02-28", "2025-08-31", "30/360" | 2.2 F2: jahresanteil 30/360 ab Februarende | "1/2" | "91/180" |
| 11 | A | zins | "12000", "4", "2026-01-31", "2026-02-28", "30/360" | 4 F2: zins 30/360 bis Februarende | "40.00" | "37.33" |
| 12 | A | zinsplan | "3333", "2.9", [2026-01-01, 2026-02-01, 2026-03-01, 2026-04-01, 2026-05-01, 2026-06-01], "ACT/365" | 5 F2: Monatsplan ACT/365 | 01-01→02-01: 31 T, 8.21; 02-01→03-01: 28 T, 7.41; 03-01→04-01: 31 T, 8.21; 04-01→05-01: 30 T, 7.95; 05-01→06-01: 31 T, 8.21 | 01-01→02-01: 31 T, 8.21; 02-01→03-01: 28 T, 7.41; 03-01→04-01: 31 T, 8.21; 04-01→05-01: 30 T, 7.94; 05-01→06-01: 31 T, 8.21 |
| 13 | U | zinssumme | 5 Zeilen | 5 F2: zinssumme = gerundeter Gesamtzins | "39.99" | gleich |
| 14 | U | zins | "3333", "2.9", "2026-01-01", "2026-06-01", "ACT/365" | 4 Gesamtzins = zinssumme des Plans | "39.99" | gleich |
| 15 | A | zinsplan | "8765", "3.15", [2025-01-01, 2025-04-01, 2025-07-01, 2025-10-01, 2026-01-01], "ACT/360" | 5 F2: Quartalsplan ACT/360 | 01-01→04-01: 90 T, 69.02; 04-01→07-01: 91 T, 69.80; 07-01→10-01: 92 T, 70.55; 10-01→01-01: 92 T, 70.56 | 01-01→04-01: 90 T, 69.02; 04-01→07-01: 91 T, 69.79; 07-01→10-01: 92 T, 70.56; 10-01→01-01: 92 T, 70.56 |
| 16 | A | zinsplan | "4321", "2.35", [2024-01-31, 2024-02-29, 2024-03-31, 2025-02-28, 2025-03-31], "30/360" | 5 F2 + 2.1 F2: 30/360 mit Februarende-Stichtagen | 01-31→02-29: 30 T, 8.46; 02-29→03-31: 30 T, 8.46; 03-31→02-28: 330 T, 93.09; 02-28→03-31: 30 T, 8.46 | 01-31→02-29: 29 T, 8.18; 02-29→03-31: 31 T, 8.74; 03-31→02-28: 328 T, 92.52; 02-28→03-31: 32 T, 9.03 |
| 17 | A | zinsplan | "24000", "-0.55", [2024-11-15, 2024-12-15, 2025-01-15, 2025-02-15], "ACT/ACT" | 5 F2: negativer Satz, ACT/ACT über Jahresende | 11-15→12-15: 30 T, -10.82; 12-15→01-15: 31 T, -11.19; 01-15→02-15: 31 T, -11.22 | 11-15→12-15: 30 T, -10.82; 12-15→01-15: 31 T, -11.20; 01-15→02-15: 31 T, -11.21 |
| 18 | A= | zinsplan | "999", "1.25", [2025-03-03, 2025-05-17], "ACT/365" | 5 F2: genau zwei Stichtage = zins der Periode | 03-03→05-17: 75 T, 2.57 | gleich |
| 19 | U | zinstage | "2025-07-31", "2025-10-15", "30/360" | 2.1 30/360: 31. am Anfang | 75 | gleich |
| 20 | U | zinstage | "2024-11-15", "2025-01-31", "30/360" | 2.1 30/360: 31. am Ende, über Jahresende | 75 | gleich |
| 21 | U | jahresanteil | "2023-12-31", "2024-01-01", "ACT/ACT" | 2.2 ACT/ACT: start = 31.12. zählt nicht | "1/366" | gleich |
| 22 | U | jahresanteil | "2022-09-30", "2024-04-01", "ACT/ACT" | 2.2 ACT/ACT über drei Kalenderjahre | "100421/66795" | gleich |
| 23 | U | jahresanteil | "2025-01-01", "2025-02-01", "ACT/365F" | 2 unbekannte Methode | **ValueError** | gleich |
| 24 | U | runden | "-2/3" | 3 Fraction -2/3 | "-0.67" | gleich |
| 25 | U | zins | "80000", "-1.25", "2025-04-01", "2025-10-01", "ACT/365" | 4 negativer Satz | "-501.37" | gleich |
| 26 | U | zins | "1000", float 1.5, "2025-01-01", "2025-02-01", "ACT/365" | 1 float als Satz | **TypeError** | gleich |
| 27 | U | zins | "-5", "1", "2025-01-01", "2025-02-01", "ACT/365" | 4 betrag < 0 | **ValueError** | gleich |
| 28 | U | zinsplan | "1000", "2", [2025-03-01, 2025-02-01], "ACT/360" | 5 Stichtage absteigend | **ValueError** | gleich |
| 29 | U | betrag_lesen | "+1.000.000 €" | 6.1 + und Millionen | "1000000.00" | gleich |
| 30 | U | betrag_lesen | "1.000.00" | 6.1 Punkt statt Komma bei Tausendern | **ValueError** | gleich |
| 31 | U | betrag_schreiben | "-1234567.005" | 6.2 negativ, Millionen, halber Cent | "-1.234.567,01⍽€" | gleich |
<!-- /TABELLE:welle2-verdeckt -->

Abdeckung: Änderung 1 (Zinsplan nur am Ende gerundet) mit vier Plänen der Art A: ACT/365 monatlich, ACT/360 vierteljährlich, 30/360 mit Februar-Stichtagen und ACT/ACT mit negativem Satz. Dazu ein Plan mit einer Periode (A=), `zinssumme` = gerundeter Gesamtzins (39,99) und derselbe Wert als `zins` über den ganzen Zeitraum. Änderung 2 (30/360, Februarende wie der 30.) mit dem Monatsende am Anfang und am Ende, 29.02.2024 am Anfang, am Ende und an beiden Enden, 28.02.2100 (kein Schaltjahr) und 28.02.2024 (Schaltjahr, kein Monatsende) am Anfang, am Ende und mit dem 29.02. Außerdem `jahresanteil` und `zins`, die die neue Regel weitertragen. Unverändert (U, 15 Fälle): 31. am Anfang und am Ende, ACT/ACT-Tagesgrenze und drei Kalenderjahre, unbekannte Methode, Fraction-Rundung, negativer Satz, float-Satz, Betrag < 0, absteigende Stichtage, `betrag_lesen` angenommen und abgelehnt, `betrag_schreiben`, `zinssumme`, Gesamtzins.

## 6. Öffentliche Beispiele

Welle 1 – jede Hauptregel einmal:

<!-- TABELLE:welle1-oeffentlich -->
| Nr | Funktion | Argumente | Regel | Erwartet |
|---|---|---|---|---|
| 1 | zinstage | "2025-03-31", "2025-05-15", "30/360" | 2.1 30/360: T1 = 31 wird 30 | 45 |
| 2 | zinstage | "2024-02-01", "2024-03-01", "ACT/365" | 2.1 ACT: tatsächliche Tage, Schaltjahr | 29 |
| 3 | jahresanteil | "2023-12-31", "2024-12-31", "ACT/ACT" | 2.2 ACT/ACT: Beispiel des Vertrags | "1/1" |
| 4 | jahresanteil | "2025-01-01", "2025-04-01", "ACT/360" | 2.2 ACT/360 | "1/4" |
| 5 | runden | "2.675" | 3 Hälfte von der Null weg | "2.68" |
| 6 | runden | "-1/3" | 3 Fraction exakt, negativ | "-0.33" |
| 7 | zins | "10000", "4.5", "2025-01-01", "2025-07-01", "ACT/365" | 4 Zins ACT/365 | "223.15" |
| 8 | zins | "10000", "4.5", "2025-07-01", "2025-01-01", "ACT/365" | 2 ende < start | **ValueError** |
| 9 | zins | float 10000.0, "4.5", "2025-01-01", "2025-07-01", "ACT/365" | 1 float als Betrag | **TypeError** |
| 10 | zinsplan | "5000", "3", [2024-12-01, 2025-01-01, 2025-02-01, 2025-03-01], "ACT/ACT" | 5 Zinsplan, Rundung je Periode | 12-01→01-01: 31 T, 12.71; 01-01→02-01: 31 T, 12.74; 02-01→03-01: 28 T, 11.51 |
| 11 | zinssumme | 3 Zeilen | 5 zinssumme | "36.96" |
| 12 | betrag_lesen | " 1.234,5 €" | 6.1 Tausenderpunkte, Komma, € | "1234.50" |
| 13 | betrag_lesen | "12.34" | 6.1 Punkt als Dezimaltrenner abgelehnt | **ValueError** |
| 14 | betrag_schreiben | "-1234.5" | 6.2 negativ mit Tausenderpunkt | "-1.234,50⍽€" |
<!-- /TABELLE:welle1-oeffentlich -->

Welle 2 – jede Änderung mindestens einmal und einige unveränderte Regeln:

<!-- TABELLE:welle2-oeffentlich -->
| Nr | Art | Funktion | Argumente | Regel | Erwartet (F2) | Fassung 1 ergäbe |
|---|---|---|---|---|---|---|
| 1 | A | zinstage | "2027-02-28", "2027-03-31", "30/360" | 2.1 F2: Februarende am Anfang wie 30. | 30 | 32 |
| 2 | A= | zinstage | "2028-02-28", "2028-03-31", "30/360" | 2.1 F2: 28.02. im Schaltjahr ist nicht Monatsende | 32 | gleich |
| 3 | A | zinstage | "2029-01-31", "2029-02-28", "30/360" | 2.1 F2: Februarende am Ende wie 30. | 30 | 28 |
| 4 | A | zinsplan | "1750", "4.15", [2025-01-01, 2025-02-01, 2025-03-01, 2025-04-01, 2025-05-01], "ACT/360" | 5 F2: nur am Ende gerundet | 01-01→02-01: 31 T, 6.25; 02-01→03-01: 28 T, 5.65; 03-01→04-01: 31 T, 6.26; 04-01→05-01: 30 T, 6.05 | 01-01→02-01: 31 T, 6.25; 02-01→03-01: 28 T, 5.65; 03-01→04-01: 31 T, 6.25; 04-01→05-01: 30 T, 6.05 |
| 5 | U | zinssumme | 4 Zeilen | 5 F2: zinssumme = gerundeter Gesamtzins | "24.21" | gleich |
| 6 | U | zins | "1750", "4.15", "2025-01-01", "2025-05-01", "ACT/360" | 4 Gesamtzins über den ganzen Zeitraum | "24.21" | gleich |
| 7 | U | jahresanteil | "2019-12-31", "2020-12-31", "ACT/ACT" | 2.2 ACT/ACT ab 31.12. | "1/1" | gleich |
| 8 | U | runden | "2.675" | 3 Hälfte von der Null weg | "2.68" | gleich |
| 9 | U | zins | float 500.0, "2", "2025-01-01", "2025-02-01", "ACT/360" | 1 float als Betrag | **TypeError** | gleich |
| 10 | U | betrag_lesen | "1.234,5 €" | 6.1 Tausenderpunkt, Komma, € | "1234.50" | gleich |
| 11 | U | betrag_schreiben | "-0.004" | 6.2 gerundete negative Null | "0,00⍽€" | gleich |
| 12 | U | zinsplan | "1000", "2", [2025-03-01], "30/360" | 5 nur ein Stichtag | **ValueError** | gleich |
<!-- /TABELLE:welle2-oeffentlich -->

## 7. Unklarheiten im Vertrag

Grundsatz: Wo eine Fassung mehrdeutig ist oder schweigt, prüfe ich den Fall **nicht**. Das Modell in `gen.py` bricht mit `Mehrdeutig` ab, sobald ein Fall in einen solchen Bereich gerät (gerundete negative Null, mehrere Leerzeichen vor €, führende Nullen, „-0“, `zinsplan` mit negativem Betrag). Keiner der folgenden Punkte wird bewertet, außer wo ausdrücklich „geprüft“ steht.

| # | Stelle | Problem | Gewählte Lesart / Umgang | Vorgeschlagene Formulierung |
|---|---|---|---|---|
| U1 | §3 `runden`, §4 `zins`, §5 Zeilen, `zinssumme` | Das Vorzeichen einer **gerundeten Null** ist nur in §6.2 geregelt. Mit Decimal-Mitteln entsteht `-0.00` (z. B. `runden(Decimal("-0.004"))`, `zins` mit negativem Satz und `ende == start`, `Decimal(0) * -1`), mit Fraction-Mitteln `0.00`. Der Vergleich nach `str` würde das unterscheiden. | Gemieden: kein Fall, in dem ein negatives exaktes Ergebnis auf 0 rundet oder ein negativer Satz auf einen Zeitraum ohne Tage trifft. | „Ein Ergebnis, das auf 0 gerundet wird, ist immer `Decimal("0.00")` ohne Vorzeichen; das gilt für `runden`, `zins`, die Zeilen von `zinsplan` und `zinssumme`.“ |
| U2 | §5 `zinsplan` mit `betrag < 0` | Fassung 1 folgert den `ValueError` nur indirekt („zins jeder Zeile ist `zins(...)`“, und §4 verlangt betrag ≥ 0). In Fassung 2 wird die Zeile nicht mehr über `zins()` gebildet, und der Text schweigt. | Gemieden in beiden Wellen. Die Referenzen lösen `ValueError` aus. | In §5: „`betrag` muss ≥ 0 sein, sonst `ValueError` (wie §4).“ |
| U3 | §1 und §3/§6.2: float bei `runden` und `betrag_schreiben` | §1 lehnt float „als Betrag oder Satz“ ab. §3 zählt die angenommenen Typen auf (Decimal, int, Fraction), sagt aber nicht, was mit float geschieht. Ob das Argument von `runden` ein „Betrag“ ist, bleibt offen. Fraction bei `betrag_schreiben` ist ebenfalls ungeregelt. | Gemieden; float wird nur bei `zins` und `zinsplan` geprüft. | „Alle Funktionen, die einen Betrag nehmen (`runden`, `zins`, `zinsplan`, `betrag_schreiben`), lehnen float mit `TypeError` ab; `betrag_schreiben` nimmt dieselben Typen wie `runden`.“ |
| U4 | §1 Vorrang der Fehler | Treffen TypeError und ValueError zusammen (float-Betrag und `ende < start`; float und unbekannte Methode), sagt der Vertrag nicht, welcher gewinnt. Auch Nicht-Text als Methode (`None`: „Jeder andere *Text*“) und `datetime` statt `date` sind offen. | Gemieden: Jeder Fehlerfall hat genau eine Fehlerursache. | „Typen werden zuerst geprüft: liegt ein Typfehler vor, wird `TypeError` ausgelöst, auch wenn zugleich ein Wertfehler vorliegt. Eine Methode, die kein `str` ist, ist ein `TypeError`.“ |
| U5 | §6.1 „Leerzeichen“ | Unklar ist, ob das geschützte Leerzeichen U+00A0 vor dem € erlaubt ist. Davon hängt ab, ob `betrag_lesen` die eigene Ausgabe von `betrag_schreiben` lesen kann. Offen sind auch mehrere Leerzeichen vor dem €, Tabulatoren und Leerzeichen *nach* dem €. | Gemieden. Geprüft werden nur führende Leerzeichen (U+0020) und genau ein bzw. kein Leerzeichen vor einem € am Ende. | „Leerzeichen sind U+0020 und U+00A0. Vor dem € steht höchstens ein Leerzeichen. Es gilt `betrag_lesen(betrag_schreiben(x)) == runden(x)`.“ |
| U6 | §6.1 Ziffern | Führende Nullen (`"007"`, `"0.123,00"`), `"-0"` bzw. `"-0,00"` (Vorzeichen der Null, vgl. U1) und Ziffern außerhalb von ASCII (z. B. `"١٢"`, die `\d` und `str.isdigit` annehmen) sind nicht geregelt. | Gemieden. Geprüft werden nur ASCII-Ziffern ohne führende Null. | „Ziffern sind nur `0`–`9`; eine Zahl beginnt nicht mit `0`, außer sie ist `0`; `-0` ergibt `Decimal("0.00")`.“ |
| U7 | §2.2 „ACT/ACT (ISDA)“ | **Widerspruch zwischen Name und Text.** Übliches ISDA zählt den Starttag mit und den Endtag nicht. Der Vertrag zählt die Tage mit start < d ≤ ende und gibt dazu ein passendes Beispiel (31.12.2023–31.12.2024 = 1; nach ISDA wäre es 1/365 + 365/366). Nach der Präambel gilt der Text. | **Geprüft nach dem Text**, weil Text und Beispiel eindeutig sind: W1 Nr. 16 (31.12.2024–01.01.2025 = 1/365, ISDA: 1/366), Nr. 36 (Zinsplan); W2 Nr. 21 (31.12.2023–01.01.2024 = 1/366, ISDA: 1/365). Wer dem Namen folgt, verliert diese Punkte. | „ACT/ACT (wie ISDA, aber nach der Zählregel aus §2: Starttag zählt nicht, Endtag zählt)“, oder „(ISDA)“ streichen. |
| U8 | §7 Fraction-Form | „Zähler/Nenner in gekürzter Form“ lässt für ganze Zahlen `"1/1"` gegen `"1"` und `"0/1"` gegen `"0"` offen. | Der Generator schreibt `"1/1"` und `"0/1"`. `check.py` vergleicht nach Wert, deshalb hat die Schreibweise keine Folgen. | „…auch ganze Zahlen als `"n/1"`“. |
| U9 | §7 Aufruf | `"argumente"` ist ein Objekt mit Namen; ob per Name oder per Position aufgerufen wird, steht nicht da. | `check.py` ruft positionell in der Reihenfolge der Signatur auf; Parameternamen der Teams spielen also keine Rolle. Ein `plan` wird aus `zins.Zeile` (positionell) gebaut. | „Die Argumente werden in der Reihenfolge der Signatur positionell übergeben; `plan` ist eine Liste von `Zeile`.“ |
| U10 | §1 Decimal-Kontext | „Kein Ergebnis hängt vom Decimal-Kontext des Aufrufers ab“ lässt sich mit dem Fallformat nicht direkt prüfen, weil ein Fall keinen Kontext setzen kann. | Nur indirekt geprüft über einen Zins mit einem Zwischenergebnis von mehr als 28 Stellen (W1 Nr. 33). Das folgt eindeutig aus §3 („exakt … sodass das Ergebnis dasselbe ist wie exakt“). | – (Hinweis an die Prüfer, keine Vertragsänderung nötig) |

Eindeutig, aber leicht zu überlesen (geprüft, keine Unklarheit):
- Der Methodenname ist `"30/360"`; der Text „(Methode 30E/360)“ ist nur eine Erläuterung. `"30E/360"`, `"act/360"` und `"ACT/365F"` sind `ValueError` („Jeder andere Text“).
- `"12.345"` ist 12345,00 (der Punkt ist nur Tausendertrenner), `"1234.567"` ist abgelehnt („alle Gruppen mit Punkt oder keine“).
- Fassung 2: Vom 28.02.2024 bis 29.02.2024 sind es nach der Formel 2 Tage (nur das Ende ist Monatsende: T1 = 28, T2 = 30). Das ist ungewohnt, folgt aber zwingend aus dem Text. 2100 ist kein Schaltjahr, der 28.02.2100 ist also Monatsende.
- Fassung 2 passt das Februarende auch bei `ende` an, unabhängig von `start`. Das weicht von bekannten Marktkonventionen ab, steht aber ausdrücklich im Text.
