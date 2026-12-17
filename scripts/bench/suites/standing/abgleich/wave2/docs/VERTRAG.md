# Vertrag `abgleich`, Fassung 2

Verbindlich. Die Beispiele in `beispiele/` erfüllen diesen Text; wo sie sich
zu widersprechen scheinen, gilt der Text.

## 1. Aufruf

```
python3 -m abgleich --bank BANK.csv --buch BUCH.csv --out BERICHT.csv [--toleranz BETRAG]
```

`--bank`, `--buch` und `--out` sind Pflicht. Fehlt eine, oder kommt eine
unbekannte Option, endet das Werkzeug mit Exit-Code 2 (siehe Abschnitt 6).

`--toleranz` (Fassung 2) ist ein nicht negativer Betrag in der Schreibweise
von Abschnitt 2, aber ohne Vorzeichen und `0,00` erlaubt (`0,05`, `0,00`,
`1,00`). Standard: `0,05`. Ein ungültiger Wert ist ein Fehler nach Abschnitt 6.

## 2. Eingabe

Beide Dateien sind UTF-8 (ein BOM am Anfang wird ignoriert), Trennzeichen
`;`, keine Anführungszeichen, Zeilenende LF oder CRLF. Die erste Zeile ist
die Kopfzeile und muss genau so lauten:

- Bank: `datum;betrag;verwendungszweck`
- Buch: `belegnr;datum;betrag;text`

Leere Zeilen (auch nur aus Leerzeichen) werden übersprungen, zählen aber bei
der Zeilennummer mit. Jede andere Zeile muss genau so viele Felder haben wie
die Kopfzeile. Felder werden an beiden Enden von Leerzeichen befreit.

- `datum`: `TT.MM.JJJJ`, zweistellig Tag und Monat, ein gültiges Datum.
- `betrag`: deutsche Schreibweise: optional `-`, Ziffern ohne
  Tausenderpunkte, Komma, genau zwei Nachkommaziffern (`-1234,50`, `0,99`).
  Eine Ausgabe in der Bank ist negativ, eine Einnahme positiv; in der
  Buchhaltung ebenso. `0,00` und `-0,00` sind ungültig.
- `belegnr`: nicht leer, nur Buchstaben A–Z, a–z, Ziffern und `-`; innerhalb
  der Buchdatei eindeutig, ohne Rücksicht auf Groß- und Kleinschreibung.
- `verwendungszweck` und `text`: beliebig, auch leer.

**Zeilennummer** einer Datenzeile: die Nummer der Zeile in der Datei, die
Kopfzeile ist Zeile 1.

## 3. Zuordnung

Eine Bankzeile und eine Buchzeile gehören zusammen (ein **Paar**), wenn eine
der zwei Stufen es sagt. Jede Zeile gehört zu höchstens einem Paar.

**Stufe 1 — Belegnummer.** Für jede Bankzeile, in Dateireihenfolge: die
Kandidaten sind alle noch freien Buchzeilen, deren `belegnr` im
`verwendungszweck` als ganzes Wort vorkommt (ohne Rücksicht auf Groß- und
Kleinschreibung; ein Wort ist hier eine größte Folge aus Buchstaben, Ziffern
und `-`) **und** deren `betrag` vom Betrag der Bankzeile um höchstens die
Toleranz abweicht, also |Bank − Buch| ≤ Toleranz (Fassung 2). Gibt es genau
einen Kandidaten, bilden beide ein Paar mit Grund `BELEGNR`. Gibt es mehrere,
bleibt die Bankzeile in Stufe 1 frei.

**Stufe 2 — Betrag und Datum (Fassung 2).** Danach, für jede noch freie
Bankzeile in Dateireihenfolge: die Kandidaten sind alle noch freien
Buchzeilen mit gleichem `betrag`, deren `datum` höchstens drei Tage vor oder
nach dem `datum` der Bankzeile liegt. Der **Abstand** ist die Zahl der Tage
zwischen den beiden Daten (0 bis 3). Von den Kandidaten wird der mit dem
kleinsten Abstand gewählt; haben mehrere denselben kleinsten Abstand, bleibt
die Bankzeile frei. Ein Paar mit Grund `BETRAG_DATUM` entsteht nur, wenn
außerdem unter allen noch freien Bankzeilen mit gleichem Betrag keine andere
denselben oder einen kleineren Abstand zu dieser Buchzeile hat.

Alles, was danach frei ist, bleibt frei.

## 4. Bericht

`BERICHT.csv`: UTF-8 ohne BOM, Zeilenende LF nach jeder Zeile (auch der
letzten), Trennzeichen `;`, keine Anführungszeichen. Kopfzeile:

```
status;bank_zeile;belegnr;datum;betrag;differenz;grund
```

Je Paar eine Zeile `OK`, je freie Bankzeile eine Zeile `NUR_BANK`, je freie
Buchzeile eine Zeile `NUR_BUCH`.

| Spalte | OK | NUR_BANK | NUR_BUCH |
|---|---|---|---|
| status | `OK` | `NUR_BANK` | `NUR_BUCH` |
| bank_zeile | Zeilennummer der Bankzeile | Zeilennummer der Bankzeile | leer |
| belegnr | `belegnr` der Buchzeile, wie in der Datei | leer | `belegnr` der Buchzeile |
| datum | `datum` der Bankzeile | `datum` der Bankzeile | `datum` der Buchzeile |
| betrag | `betrag` der Bankzeile | `betrag` der Bankzeile | `betrag` der Buchzeile |
| differenz | Bank − Buch mit Vorzeichen (Fassung 2) | leer | leer |
| grund | `BELEGNR` oder `BETRAG_DATUM` | leer | leer |

Datum und Betrag werden so geschrieben, wie sie gelesen wurden
(`TT.MM.JJJJ`, Betrag mit Komma und zwei Nachkommastellen, `-` nur bei
negativen Beträgen).

`differenz` (Fassung 2): Bankbetrag minus Buchbetrag, mit Komma und zwei
Nachkommastellen, mit `+` bei einer positiven und `-` bei einer negativen
Differenz und ohne Vorzeichen bei `0,00`.

**Reihenfolge:** zuerst alle `OK`-Zeilen in der Reihenfolge ihrer Bankzeilen,
dann alle `NUR_BANK` in Bankreihenfolge, dann alle `NUR_BUCH` in der
Reihenfolge der Buchdatei.

## 5. Ausgabe auf dem Terminal und Exit-Code

Nach dem Schreiben des Berichts gibt das Werkzeug auf stdout genau eine
Zeile aus: `OK <a>, NUR_BANK <b>, NUR_BUCH <c>` mit den Anzahlen, z. B.
`OK 5, NUR_BANK 1, NUR_BUCH 0`.

Die Zeile endet mit einem Zeilenumbruch (LF). Exit-Code 0, wenn `NUR_BANK` und `NUR_BUCH` beide 0 sind, sonst 1. Eine
Eingabedatei ohne Datenzeilen ist erlaubt.

## 6. Fehler

Bei einem Fehler in der Eingabe oder im Aufruf schreibt das Werkzeug **keine**
Berichtsdatei (eine schon vorhandene bleibt unverändert), gibt auf stderr eine
Zeile aus und endet mit Exit-Code 2. Die Zeile beginnt mit `FEHLER: `; bei
einem Fehler in einer Datenzeile nennt sie Datei und Zeile in der Form
`FEHLER: <bank|buch> Zeile <n>: <Beschreibung>`. Fehler sind: fehlende oder
unbekannte Option, ungültige `--toleranz`, Datei nicht lesbar, keine gültige UTF-8-Datei, falsche
Kopfzeile, falsche Feldzahl, ungültiges Datum, ungültiger Betrag, ungültige
oder doppelte `belegnr` (genannt wird die Zeile, in der die Nummer zum zweiten Mal vorkommt). Bei einem Fehler bleibt stdout leer. Gibt es mehrere Fehler, wird der erste genannt: erst
die Bankdatei, dann die Buchdatei, jeweils in Zeilenreihenfolge.
