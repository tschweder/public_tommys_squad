# Entscheidungen

Hier steht, was für dieses Projekt entschieden ist, und wo es liegt. Wer hier
arbeitet, fängt hier an und folgt dem Link, bevor er etwas baut, das eine
Entscheidung berührt. Diese Datei ändert nur der Auftraggeber.

## E1 — Der Vertrag ist `docs/FORMAT.md`

Was das Werkzeug liest und schreibt, steht in [docs/FORMAT.md](docs/FORMAT.md).
Wo eine andere Quelle widerspricht, gilt der Vertrag. Wo er eine Klasse von
Eingaben erlaubt („mit oder ohne“, „vor oder hinter“, „egal“), gilt die ganze
Klasse, nicht nur das Beispiel.

## E2 — Im Zweifel unklar, nie geraten

Abgenommen wird mit Belegen, die niemand hier kennt; eine falsche Buchung
zählt dreifach. So steht es im [Auftrag](docs/BRIEF.md). Was nicht sicher
gelesen ist, wird nicht gebucht, sondern mit Grund in die Unklar-Liste
geschrieben.

## E3 — Die Begriffe stehen im Glossar

Dinge heißen im Code, in den Tests und in der Anleitung so wie im
[Glossar](docs/GLOSSAR.md). Ein neuer Begriff kommt zuerst dorthin.

## E4 — Der Aufbau ist in Structurizr modelliert

Das Modell ist [docs/architecture/workspace.dsl](docs/architecture/workspace.dsl):
welche Teile es gibt, welche Pfade zu welchem Teil gehören und wer wen
verwendet. Neuer Code gehört in einen Teil des Modells. Braucht es einen
neuen Teil oder eine neue Abhängigkeit, steht das als Vorschlag in den
Baunotizen; das Modell ändert der Auftraggeber.

## E5 — Geld ist `Decimal`, gerundet wird an einer Stelle

Beträge sind nie `float`. Kaufmännisches Runden und das Verteilen eines Rests
auf mehrere Zeilen stehen an genau einer Stelle, im Teil „Geld“ des
[Modells](docs/architecture/workspace.dsl), damit eine geänderte Rundungsregel
eine Änderung ist. Die Regeln selbst stehen im
[Vertrag](docs/FORMAT.md), Abschnitte 4 bis 4.3.

## E6 — Nur Standardbibliothek und `pypdf`, kein Netz, kein Modell

Python 3.12. Gleiche Eingabe ergibt byte-gleiche Ausgabe. So verlangt es der
[Auftrag](docs/BRIEF.md) und Abschnitt 1 des Vertrags.

## E7 — Die Beispiele sind verbindlich

Für die Belege in [beispiele/belege](beispiele/belege) mit
[beispiele/regeln.json](beispiele/regeln.json) erzeugt das Werkzeug genau die
Dateien in [beispiele/erwartet](beispiele/erwartet). Die Beispiele zeigen
Fälle, nicht den Umfang (siehe E1).

## E8 — Was beim Bauen entschieden wird, steht in den Baunotizen

Lässt der Auftrag etwas offen, wird im Sinn von E2 entschieden und die
Entscheidung mit Begründung in [docs/BAUNOTIZEN.md](docs/BAUNOTIZEN.md)
festgehalten.
