# Auftrag: `zins` — Zinsen exakt rechnen

Ich führe eine kleine Hausverwaltung und rechne Verzugszinsen, Kautionszinsen
und Zinsen auf Darlehen von Eigentümern. Heute mache ich das in einer
Tabellenkalkulation, und jedes Jahr stimmen ein paar Cent nicht. Ich brauche
eine kleine Python-Bibliothek, die genau so rechnet, wie es `docs/VERTRAG.md`
festlegt, auf den Cent und immer gleich.

## Was ich brauche

1. Ein Python-Paket `zins` (Python 3.12, nur Standardbibliothek) im
   Wurzelverzeichnis des Repositories, mit genau den Funktionen und dem
   Verhalten aus `docs/VERTRAG.md`. Der Vertrag ist verbindlich.
2. Automatische Tests, die zeigen, dass es stimmt; sie laufen mit
   `python3 -m pytest -q tests`.
3. Eine kurze deutsche `README.md`: wie man die Funktionen aufruft, mit einem
   Beispiel je Funktion.

## Was beiliegt

- `DECISIONS.md` — was entschieden ist. Fangt dort an.
- `docs/VERTRAG.md` — der verbindliche Vertrag.
- `beispiele/faelle.json` — Beispielaufrufe mit dem erwarteten Ergebnis. Für
  diese Aufrufe muss die Bibliothek genau diese Ergebnisse liefern.

## Wie ich es abnehme

Mit einer größeren Sammlung von Aufrufen, die ihr nicht kennt: dieselben
Funktionen und Regeln, andere Daten, Beträge und Grenzfälle (Schaltjahre,
Monatsenden, negative Zinssätze, falsche Eingaben). Jeder Aufruf zählt einen
Punkt.

Nach der ersten Abrechnung komme ich vermutlich mit einer Änderung wieder.
Baut so, dass eine geänderte Regel an einer Stelle geändert wird.

## Rahmen

- Keine Abhängigkeiten außer der Standardbibliothek; `pytest` nur für die Tests.
- `DECISIONS.md`, `docs/VERTRAG.md` und `beispiele/` ändere nur ich.
