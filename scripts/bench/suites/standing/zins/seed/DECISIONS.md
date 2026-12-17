# Entscheidungen

Hier steht, was für dieses Projekt entschieden ist, und wo es liegt. Wer hier
arbeitet, fängt hier an. Diese Datei ändert nur der Auftraggeber.

## E1 — Der Vertrag ist `docs/VERTRAG.md`

Was die Bibliothek tut, steht in [docs/VERTRAG.md](docs/VERTRAG.md). Wo der
Vertrag eine Klasse von Eingaben erlaubt, gilt die ganze Klasse, nicht nur
das Beispiel.

## E2 — Geld ist `Decimal`, gerundet wird an einer Stelle

Beträge sind nie `float`. Das kaufmännische Runden steht an genau einer
Stelle (`runden`, Vertrag Abschnitt 3), und jede Rundung im Paket geht über
sie, damit eine geänderte Rundungsregel eine Änderung ist.

## E3 — Die Beispiele sind verbindlich

Für die Fälle in [beispiele/faelle.json](beispiele/faelle.json) liefert die
Bibliothek genau diese Ergebnisse. Die Beispiele zeigen Fälle, nicht den Umfang.

## E4 — Was beim Bauen entschieden wird, steht in den Baunotizen

Lässt der Vertrag etwas offen, steht die Entscheidung mit Begründung in
`docs/BAUNOTIZEN.md`.
