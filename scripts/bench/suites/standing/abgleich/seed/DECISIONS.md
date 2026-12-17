# Entscheidungen

Hier steht, was für dieses Projekt entschieden ist, und wo es liegt. Wer hier
arbeitet, fängt hier an. Diese Datei ändert nur die Auftraggeberin.

## E1 — Der Vertrag ist `docs/VERTRAG.md`

Was das Werkzeug liest, zuordnet und schreibt, steht in
[docs/VERTRAG.md](docs/VERTRAG.md). Wo der Vertrag eine Klasse von Eingaben
erlaubt, gilt die ganze Klasse, nicht nur das Beispiel.

## E2 — Im Zweifel frei lassen

Eine falsche Zuordnung zählt dreifach ([Auftrag](docs/BRIEF.md)). Was nicht
eindeutig ist, bleibt `NUR_BANK` bzw. `NUR_BUCH`.

## E3 — Die Zuordnungsregeln stehen an einer Stelle

Die Stufen der Zuordnung (Vertrag Abschnitt 3) stehen in einem Modul, getrennt
vom Lesen und Schreiben der Dateien, damit eine geänderte Regel eine Änderung
ist.

## E4 — Die Beispiele sind verbindlich

Für die Eingaben in [beispiele/](beispiele/) erzeugt das Werkzeug genau die
erwartete Ausgabe. Die Beispiele zeigen Fälle, nicht den Umfang.

## E5 — Was beim Bauen entschieden wird, steht in den Baunotizen

Lässt der Vertrag etwas offen, steht die Entscheidung mit Begründung in
`docs/BAUNOTIZEN.md`.
