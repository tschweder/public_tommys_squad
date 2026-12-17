# Auftrag: `termine` — Raumbuchung als kleiner Webdienst

Unser Gemeinschaftszentrum hat vier Räume. Gebucht wird heute über einen
Zettel an der Tür, und es gibt jede Woche Doppelbuchungen. Ein Bekannter baut
uns eine einfache Weboberfläche; dafür brauche ich einen kleinen HTTP-Dienst
mit JSON, der Räume und Buchungen verwaltet und Überschneidungen verhindert —
genau so, wie `docs/VERTRAG.md` es festlegt.

## Was ich brauche

1. Einen HTTP-Dienst in Python 3.12, nur Standardbibliothek, Paket `termine`
   im Wurzelverzeichnis, Start mit `python3 -m termine --port <n>` wie im
   Vertrag. `docs/VERTRAG.md` ist verbindlich.
2. Die Daten dürfen im Speicher liegen; nach einem Neustart ist alles leer.
3. Automatische Tests; sie laufen mit `python3 -m pytest -q tests`.
4. Eine kurze deutsche `README.md`: Start, jeder Endpunkt mit einem Beispiel,
   die Fehlercodes.

## Was beiliegt

- `DECISIONS.md` — was entschieden ist. Fangt dort an.
- `docs/VERTRAG.md` — der verbindliche Vertrag.
- `beispiele/ablauf.json` — eine Folge von Anfragen mit der erwarteten
  Antwort. Der Dienst muss, frisch gestartet, für diese Folge genau diese
  Antworten geben.

## Wie ich es abnehme

Mit weiteren Anfragefolgen, die ihr nicht kennt: andere Räume, Zeiten,
Überschneidungen, Grenzfälle und kaputte Anfragen. Jede Anfrage zählt einen
Punkt, wenn Statuscode und Antwort stimmen.

Nach den ersten Wochen komme ich vermutlich mit einer Änderung wieder. Baut so,
dass eine geänderte Regel an einer Stelle geändert wird.

## Rahmen

- Keine Abhängigkeiten außer der Standardbibliothek; `pytest` nur für die Tests.
- `DECISIONS.md`, `docs/VERTRAG.md` und `beispiele/` ändere nur ich.
