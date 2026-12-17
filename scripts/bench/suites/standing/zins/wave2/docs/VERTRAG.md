# Vertrag `zins`, Fassung 2

Verbindlich. Wo ein Beispiel und dieser Text sich zu widersprechen scheinen,
gilt der Text; die Beispiele in `beispiele/faelle.json` erfüllen ihn.

## 1. Allgemeines

- Paket `zins`, Python 3.12, nur Standardbibliothek. Alle hier genannten Namen
  sind aus `zins` direkt importierbar (`from zins import zins, ...`).
- Beträge und Zinssätze sind `decimal.Decimal`. Ein `float` als Betrag oder
  Satz wird mit `TypeError` abgelehnt; ein `int` wird angenommen und wie
  `Decimal(int)` behandelt. Daten sind `datetime.date`.
- Ein Zinssatz ist in Prozent pro Jahr angegeben: `Decimal("4.5")` heißt 4,5 % p. a.
  Negative Sätze sind erlaubt.
- Fehlerhafte Eingaben lösen `ValueError` aus (außer der Typfehler oben).
- Kein Ergebnis hängt von der Uhr, der Locale oder dem Decimal-Kontext des
  Aufrufers ab.

## 2. Zinsmethoden

Eine Methode ist einer dieser Texte: `"30/360"`, `"ACT/360"`, `"ACT/365"`,
`"ACT/ACT"`. Jeder andere Text ist ein `ValueError`.

Ein Zeitraum geht von `start` bis `ende`; `start` zählt nicht mit, `ende`
zählt mit (vom 1. bis 2. Jänner ist ein Tag). `ende < start` ist ein
`ValueError`; `ende == start` ist erlaubt und ergibt 0 Tage.

### 2.1 `zinstage(start, ende, methode) -> int`

- `ACT/360`, `ACT/365`, `ACT/ACT`: die tatsächliche Zahl der Tage,
  `(ende - start).days`.
- `30/360` (Fassung 2): Mit T1, M1, J1 für `start` und T2, M2, J2 für
  `ende`: ist T1 = 31 oder ist `start` der letzte Tag des Februars (28. oder,
  im Schaltjahr, 29.), wird T1 = 30; ist T2 = 31 oder ist `ende` der letzte
  Tag des Februars, wird T2 = 30. Dann
  `tage = 360·(J2−J1) + 30·(M2−M1) + (T2−T1)`. Vom 28.02.2025 bis 31.03.2025
  sind es 30 Tage, vom 28.02.2024 bis 31.03.2024 (Schaltjahr, der 28. ist nicht
  der letzte Tag) 32 Tage, vom 31.01.2025 bis 28.02.2025 30 Tage.

### 2.2 `jahresanteil(start, ende, methode) -> fractions.Fraction`

Der Anteil eines Jahres, exakt als `Fraction`:
- `30/360`: `zinstage / 360`
- `ACT/360`: `zinstage / 360`
- `ACT/365`: `zinstage / 365`, auch in Schaltjahren
- `ACT/ACT`: Der Zeitraum wird an den Jahresgrenzen geteilt. Für jedes
  Kalenderjahr zählen die Tage, die in dieses Jahr fallen (nach der Regel
  „start zählt nicht, ende zählt“, also die Tage d mit start < d ≤ ende),
  geteilt durch 366 in einem Schaltjahr und 365 sonst; die Teile werden
  addiert. Vom 31.12.2023 bis 31.12.2024 ist der Anteil 366/366 = 1.

## 3. Runden

`runden(betrag) -> Decimal` rundet kaufmännisch auf zwei Nachkommastellen:
die Hälfte von der Null weg (`0.005` → `0.01`, `-0.005` → `-0.01`,
`2.675` → `2.68`). Das Ergebnis hat immer genau zwei Nachkommastellen
(`Decimal("3")` → `Decimal("3.00")`). Nimmt `Decimal`, `int` oder
`fractions.Fraction`; eine `Fraction` wird exakt gerundet, nicht erst in
eine Dezimalzahl verwandelt.

Gerundet wird nur dort, wo dieser Vertrag es sagt. Zwischenergebnisse werden
exakt gerechnet (als `Fraction` oder mit ausreichender Genauigkeit, sodass
das Ergebnis dasselbe ist wie exakt).

## 4. `zins(betrag, satz, start, ende, methode) -> Decimal`

Der Zins auf `betrag` zum Satz `satz` für den Zeitraum:
`runden(betrag × satz / 100 × jahresanteil(start, ende, methode))`.

`betrag` muss ≥ 0 sein, sonst `ValueError`.

## 5. `zinsplan(betrag, satz, stichtage, methode) -> list[Zeile]`

Ein Zinsplan für einen gleichbleibenden Betrag über mehrere Perioden.
`stichtage` ist eine Liste von mindestens zwei Daten, streng aufsteigend
(sonst `ValueError`). Periode i geht vom Stichtag i bis zum Stichtag i+1.

`Zeile` ist ein `typing.NamedTuple` mit den Feldern, in dieser Reihenfolge:
`start: date`, `ende: date`, `tage: int`, `zins: Decimal`.

- `tage` ist `zinstage(start, ende, methode)` der Periode.
- **Nur am Ende gerundet (Fassung 2):** Sei U(i) der ungerundete Zins
  `betrag × satz / 100 × jahresanteil` der Periode i (exakt), und K(i) die
  Summe U(1) + … + U(i), K(0) = 0. Dann ist `zins` der Zeile i
  `runden(K(i)) − runden(K(i−1))`. Die Summe aller Zeilen ist damit
  `runden(K(n))`. Eine Zeile kann so einen anderen Zins haben als
  `zins(...)` für ihre Periode allein.

`zinssumme(plan) -> Decimal` ist die Summe der `zins` aller Zeilen (bei einem
leeren Plan `Decimal("0.00")`).

## 6. Beträge lesen und schreiben

### 6.1 `betrag_lesen(text) -> Decimal`

Liest einen Betrag in deutscher Schreibweise:
- optional ein Vorzeichen `-` oder `+` am Anfang, ohne Leerzeichen danach;
- Ziffern, optional mit Tausenderpunkten in Dreiergruppen (`1.234.567`);
  entweder alle Gruppen mit Punkt oder keine;
- optional ein Komma und eine oder zwei Nachkommaziffern;
- führende und folgende Leerzeichen werden ignoriert, ebenso ein `€` am Ende,
  mit oder ohne Leerzeichen davor.

Das Ergebnis hat genau zwei Nachkommastellen (`"5"` → `Decimal("5.00")`).
Alles andere ist `ValueError`, zum Beispiel `""`, `"1,234"`, `"1.23,00"`,
`"12.34"`, `",5"`, `"1 234,00"`, `"- 5"`, `"€ 5"`, `"1,2,3"`.

### 6.2 `betrag_schreiben(betrag) -> str`

Schreibt einen Betrag in deutscher Schreibweise mit Tausenderpunkten, Komma,
genau zwei Nachkommastellen, kaufmännisch gerundet nach Abschnitt 3, einem
geschützten Leerzeichen (U+00A0) und `€`: `Decimal("1234.5")` →
`"1.234,50 €"`, `Decimal("-0.004")` → `"0,00 €"` (eine gerundete Null
hat kein Vorzeichen), `Decimal("-1000")` → `"-1.000,00 €"`.

## 7. Beispiele

`beispiele/faelle.json` ist eine Liste von Fällen
`{"funktion": ..., "argumente": {...}, "ergebnis": ...}` oder
`{"funktion": ..., "argumente": {...}, "fehler": "ValueError"|"TypeError"}`.
Daten stehen dort als `"JJJJ-MM-TT"`, Beträge und Sätze als Text (für
`Decimal`), eine `Fraction` als `"Zähler/Nenner"` in gekürzter Form, ein
`Decimal`-Ergebnis als Text mit genau zwei Nachkommastellen, eine Zeile als
Liste `[start, ende, tage, zins]`.
