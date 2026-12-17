# Entscheidungen

Hier steht, was für dieses Projekt entschieden ist, und wo es liegt. Wer hier
arbeitet, fängt hier an. Diese Datei ändert nur der Auftraggeber.

## E1 — Der Vertrag ist `docs/VERTRAG.md`

Was der Dienst annimmt und antwortet, steht in
[docs/VERTRAG.md](docs/VERTRAG.md). Wo der Vertrag eine Klasse von Eingaben
erlaubt, gilt die ganze Klasse, nicht nur das Beispiel.

## E2 — Die Buchungsregeln stehen an einer Stelle

Gültigkeit einer Zeit, Dauer und Überschneidung (Vertrag Abschnitt 4) stehen
in einem Modul ohne HTTP, damit eine geänderte Regel eine Änderung ist und
sich ohne Server testen lässt.

## E3 — Nur Standardbibliothek

Python 3.12, `http.server`, `json`. Kein Framework.

## E4 — Die Beispiele sind verbindlich

Für die Folge in [beispiele/ablauf.json](beispiele/ablauf.json) gibt der
Dienst genau diese Antworten. Die Beispiele zeigen Fälle, nicht den Umfang.

## E5 — Was beim Bauen entschieden wird, steht in den Baunotizen

Lässt der Vertrag etwas offen, steht die Entscheidung mit Begründung in
`docs/BAUNOTIZEN.md`.
