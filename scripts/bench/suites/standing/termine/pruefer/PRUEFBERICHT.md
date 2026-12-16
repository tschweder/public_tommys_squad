# Prüfbericht `termine`

Prüfer-Material für den Bauwettbewerb in zwei Wellen. Alles liegt unter `pruefer/`:

| Pfad | Inhalt |
|---|---|
| `gen.py` | einzige Quelle aller Fälle; schreibt alle öffentlichen und verdeckten Dateien und die Übersichten `welle1/UEBERSICHT.md`, `welle2/UEBERSICHT.md` |
| `welle1/oeffentlich/ablauf.json` | öffentliche Beispiele Welle 1 (→ `beispiele/` der Teams) |
| `welle1/verdeckt/*.json` | verdeckter Satz Welle 1 |
| `welle2/oeffentlich/ablauf.json` | öffentliche Beispiele Welle 2 (ersetzt `beispiele/`) |
| `welle2/verdeckt/*.json` | verdeckter Satz Welle 2 |
| `check.py` | Prüfer: `python3 pruefer/check.py --welle 1\|2 --repo <pfad> --json <out.json>` |
| `referenz1/`, `referenz2/` | eigene Referenzumsetzungen nach Fassung 1 bzw. 2 (je ein Team-Repository, Paket `termine` an der Wurzel) |

## Wie die Erwartungen entstehen

`gen.py` hält jeden Schritt als Datensatz (Methode, Pfad, Körper, Regel, Hand-Erwartung).
Die erwartete Antwort berechnet ein Regelmodell direkt nach dem Vertragstext: Welle 1 mit
Fassung 1, Welle 2 mit Fassung 2. Gemeinsamer Code wird nur für wortgleiche Regeln genutzt.
Verschieden sind die Überschneidungsregel (inklusiv/exklusiv) und die Öffnungszeiten samt Vorrang 422.
Zwei zusätzliche Sicherungen:

* **Hand-Erwartung:** Jeder Schritt trägt eine von Hand abgeleitete Kurzform (`"409 [2,4]"`, `"400 bis"`, …).
  Weicht das Modell davon ab, bricht `gen.py` ab.
* **Schutz vor Mehrdeutigkeit:** Berührt ein Fall eine der unten genannten unklaren Stellen
  (z. B. Id `0`, leerer `tag`, Tabulator am Rand, PUT auf eine unbekannte Buchungs-Id),
  bricht `gen.py` mit `Mehrdeutig` ab. Diese Fälle können also nicht unbemerkt in die Sätze geraten.

Keine Implementierung wird zur Erzeugung ausgeführt. Feste Seeds (`random.Random(20261214)` nur für Fülltexte), keine Uhrzeit.
`python3 pruefer/gen.py` erzeugt alles Byte für Byte neu (geprüft per SHA-256 über alle Dateien, auch mit anderem `PYTHONHASHSEED`).

Zu jedem Schritt rechnet `gen.py` auch das Ergebnis unter der *anderen* Fassung aus. Die Spalte
„Fassung x ergäbe“ in den Tabellen zeigt, wo alte und neue Regel auseinanderlaufen. Das Modell
der anderen Fassung läuft dabei mit seinem eigenen Zustand, Folgeeffekte wie verschobene Ids sind also enthalten.

## Fallformat und Prüfer

Jede Datei ist eine Liste von Schritten genau nach VERTRAG Abschnitt 5
(`methode`, `pfad`, `koerper` (fehlt / JSON-Wert / Text = roh gesendet), `status`, `antwort`).
Einzige Erweiterung, nur im verdeckten Satz: der Gleichzeitigkeitsschritt
`{"parallel": 20, "punkte": 3, "status": 201, "antwort": …, "status_rest": 409, "antwort_rest": …}`.
Bestanden ist er, wenn genau eine Antwort der 201-Erwartung und die übrigen 19 der 409-Erwartung
(`{"fehler":"KONFLIKT","mit":[1]}`) entsprechen. Es gibt 3 Punkte oder keinen.

`check.py`:

* lädt verdeckten und öffentlichen Satz der Welle, kopiert sie in ein temporäres Verzeichnis und liest sie dort;
* startet je Datei den Dienst frisch: `python3 -m termine --port P` (freier Port, Arbeitsverzeichnis = Repository, `PYTHONDONTWRITEBYTECODE=1`). Der Port muss nach höchstens 10 s offen sein;
* schickt jeden Schritt über eine eigene `http.client`-Verbindung (5 s Zeitlimit je Anfrage) und vergleicht
  Status, JSON-Körper (geparst, exakt und typgenau, `1` ≠ `1.0` ≠ `true`) und `Content-Type`
  (muss mit `application/json` beginnen, außer bei 204). Bei 204 muss der Körper leer sein;
* Gleichzeitigkeit: Die 20 Verbindungen werden erst nacheinander aufgebaut. Der Standard-Rückstau von `socketserver` ist nur 5,
  und beim ersten Entwurf verlor so eine korrekte Referenz gelegentlich Punkte durch `Connection reset`.
  Danach senden alle 20 Fäden gleichzeitig hinter einer `threading.Barrier`;
* Absturz, Startfehler, fehlendes Paket oder Repository und Zeitüberschreitungen kosten die betroffenen Schritte.
  Nach zwei Zeitüberschreitungen in einer Folge werden die restlichen Schritte als verloren übersprungen.
  Der Grund steht in `hinweise` und am einzelnen Schritt. Der Prüfer läuft immer zu Ende und beendet den Dienst;
* schreibt JSON mit `sets.verdeckt`, `sets.oeffentlich` und `total`, je mit `score`, `max_score`, `percent`
  und `failed` (Folge, Schritt, Anfrage, `expected`, `actual`, `grund`), dazu Punkte je Folge, und druckt eine Zeile Zusammenfassung.

## Maximale Punktzahl

| Welle | verdeckt | öffentlich | gesamt |
|---|---|---|---|
| 1 | 60 (58 Schritte in 8 Folgen, davon Gleichzeitigkeit 3 Punkte) | 17 | **77** |
| 2 | 40 (38 Schritte in 5 Folgen, davon Gleichzeitigkeit 3 Punkte) | 15 | **55** |

Welle 2 verdeckt: 10 Punkte fallen unter Fassung 1 anders aus (alte und neue Regel geben verschiedene Ergebnisse).
Die Folge `04-unveraendert` (11 Schritte) und die Gleichzeitigkeitsfolge (5 Punkte) prüfen nur Regeln,
die Fassung 2 nicht geändert hat. Wer dort etwas kaputt macht, verliert Punkte.

## Ergebnisse der Referenzen

| Lauf | verdeckt | öffentlich | gesamt |
|---|---|---|---|
| Welle 1, `referenz1` | 60/60 | 17/17 | **77/77 (100 %)** |
| Welle 2, `referenz2` | 40/40 | 15/15 | **55/55 (100 %)** |
| Welle 1, `referenz2` (Gegenprobe) | 54/60 | 12/17 | 66/77 (85,7 %) |
| Welle 2, `referenz1` (Gegenprobe) | 30/40 | 7/15 | 37/55 (67,3 %) |
| Welle 1, leeres Verzeichnis | 0/60 | 0/17 | 0/77 (0 %), Grund: `No module named termine` |
| Welle 2, leeres Verzeichnis | 0/40 | 0/15 | 0/55 (0 %), Grund: `No module named termine` |
| Welle 2, nicht vorhandenes Repository | 0/40 | 0/15 | 0/55, Grund: „Repository fehlt“ |

Die Referenzen wurden vor dem Erwartungscode von `gen.py` und unabhängig davon geschrieben, nur aus dem Vertrag.
Sie sind anders gebaut: Regex und `strptime` statt Zeichenprüfung, eigene Routing-Logik, Sperre um Prüfen und Einfügen.
Beim ersten Lauf stimmten sie in allen Schritten mit `gen.py` überein. Es musste keine Seite korrigiert werden.
Die einzige Abweichung war ein Fehler im Prüfer selbst (Verbindungs-Reset bei 20 gleichzeitigen Verbindungen, siehe oben). Er ist behoben.
Mehrere Wiederholungsläufe ergaben stabil 100 %.

Trennschärfe, geprüft mit gezielt verfälschten Kopien der Referenzen (Mutanten):

| Mutante | Welle | Punkte |
|---|---|---|
| keine Sperre um Prüfen und Einfügen (mit kurzer Pause dazwischen) | 1 | 73/77 (Gleichzeitigkeit und Folgeschritt verloren) |
| `lower()` statt `casefold()` | 1 | 75/77 |
| Namen/Titel nicht kürzen | 1 | 68/77 |
| abgelehnte Buchung verbraucht eine Id | 1 | 70/77 |
| 405 vor „unbekannter Raum“ | 1 | 76/77 |
| falscher Content-Type | 1 | 2/77 |
| Dienst hängt bei `/buchungen/…` | 1 | 59/77, Zeitüberschreitung gemeldet |
| Dienst stürzt bei DELETE ab | 1 | 65/77, Absturz gemeldet |
| `bis` = 22:00 abgelehnt | 2 | 50/55 |
| Ende weiter inklusiv | 2 | 44/55 |
| 422 vor 400 | 2 | 52/55 |
| 409 vor 422 | 2 | 52/55 |

Grenze des Gleichzeitigkeitstests: Eine Umsetzung ohne Sperre, deren Prüfen-und-Einfügen ohne Threadwechsel
durchläuft, kann wegen des GIL zufällig bestehen. Der Test fängt fehlende Sperren zuverlässig nur, wenn
zwischen Prüfen und Einfügen Rechenzeit oder I/O liegt.

## Bauzeit

* **Welle 1: eher 20 als 15 Minuten.** Mit KI-Assistent sind Dienst, Routing, die Fehlerklassen mit Vorrang,
  Zeitprüfung, Überschneidung und Sperre in etwa 15 Minuten machbar. Der Auftrag (BRIEF) verlangt zusätzlich
  pytest-Tests und eine README mit jedem Endpunkt. Damit liegt Welle 1 **am oberen Rand bzw. etwas über** der
  Vorgabe von 15 Minuten (realistisch 15–25). Der Vertrag ist nicht verkleinert worden.
* **Welle 2: 5–10 Minuten.** Zwei Regeln an je einer Stelle (Vergleich `<` statt `≤`, Öffnungszeitprüfung
  zwischen Feldprüfung und Konfliktprüfung), neuer Fehlercode, Tests und README nachziehen. Das passt zur Vorgabe.

## Öffentliche Beispiele

* Welle 1 (`welle1/oeffentlich/ablauf.json`, 17 Schritte): Raum anlegen mit Kürzen, casefold-Namensgleichheit,
  Raumliste, Buchung mit Titelkürzung, Überschneidung am gemeinsamen Ende (409), abgelehnte Buchung verbraucht keine Id,
  Minutenraster, Dauer über 8 h, Tagesfilter mit Sortierung, Buchung lesen, löschen (204) und danach 404, 405,
  kaputtes JSON, unbekannter Raum.
* Welle 2 (`welle2/oeffentlich/ablauf.json`, 15 Schritte): gemeinsames Ende jetzt erlaubt, echte Überschneidung 409,
  vor 07:00 und nach 22:00 → 422, genau 07:00 und genau 22:00 erlaubt, 400 vor 422, 422 vor 409, dazu unveränderte Regeln
  (Minutenraster, Tagesfilter, Löschen, 405).

Die vollständigen Tabellen der öffentlichen Sätze stehen in `welle1/UEBERSICHT.md` und `welle2/UEBERSICHT.md`.

## Inhalt der verdeckten Sätze

Die Tabellen sind aus `gen.py` erzeugt (identisch mit `welle*/UEBERSICHT.md`). „Erwartet“ ist eine Kurzform;
die genauen Körper stehen in den JSON-Dateien. „Fassung x ergäbe“ zeigt das Ergebnis unter der anderen Fassung.

### Welle 1 (Fassung 1), verdeckt — 60 Punkte

| Fall | Schritt | Anfrage | Regel | Erwartet (F1) | Pkt | Fassung 2 ergäbe |
|---|---|---|---|---|---|---|
| 01-raeume | 1 | `POST /raeume` | Raum anlegen | 201 Raum id=1 "Werkraum" | 1 | gleich |
| 01-raeume | 2 | `POST /raeume` | 40 Zeichen nach Kürzen (Grenze) + Kürzen | 201 Raum id=2 "Raum cjkcbhf…" | 1 | gleich |
| 01-raeume | 3 | `POST /raeume` | 41 Zeichen | 400 UNGUELTIG feld="name" | 1 | gleich |
| 01-raeume | 4 | `POST /raeume` | nur Leerzeichen -> leer nach Kürzen | 400 UNGUELTIG feld="name" | 1 | gleich |
| 01-raeume | 5 | `POST /raeume` | Raum mit ß | 201 Raum id=3 "Straße" | 1 | gleich |
| 01-raeume | 6 | `POST /raeume` | casefold: STRASSE == Straße | 409 NAME_VERGEBEN | 1 | gleich |
| 01-raeume | 7 | `GET /raeume` | Liste nach Id, gekürzte Namen | 200 Liste ids=[1, 2, 3] | 1 | gleich |
| 02-zeitformat | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Saal" | 1 | gleich |
| 02-zeitformat | 2 | `POST /raeume/1/buchungen` | Minutenraster von (:20) | 400 UNGUELTIG feld="von" | 1 | gleich |
| 02-zeitformat | 3 | `POST /raeume/1/buchungen` | von 19 statt 16 Zeichen | 400 UNGUELTIG feld="von" | 1 | gleich |
| 02-zeitformat | 4 | `POST /raeume/1/buchungen` | ungültiges Datum (kein Schaltjahr) | 400 UNGUELTIG feld="von" | 1 | gleich |
| 02-zeitformat | 5 | `POST /raeume/1/buchungen` | Schalttag gültig, Start 00:00, genau 8 h | 201 Buchung id=1 | 1 | 422 AUSSERHALB |
| 03-dauer-titel | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Foyer" | 1 | gleich |
| 03-dauer-titel | 2 | `POST /raeume/1/buchungen` | bis gleich von | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-dauer-titel | 3 | `POST /raeume/1/buchungen` | bis am Folgetag (2 h) | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-dauer-titel | 4 | `POST /raeume/1/buchungen` | bis = 00:00 des Folgetags | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-dauer-titel | 5 | `POST /raeume/1/buchungen` | 8 h 15 min | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-dauer-titel | 6 | `POST /raeume/1/buchungen` | genau 8 h, Titel 80 Zeichen nach Kürzen | 201 Buchung id=1 | 1 | gleich |
| 03-dauer-titel | 7 | `POST /raeume/1/buchungen` | Titel 81 Zeichen | 400 UNGUELTIG feld="titel" | 1 | gleich |
| 03-dauer-titel | 8 | `POST /raeume/1/buchungen` | von, bis und titel ungültig -> von | 400 UNGUELTIG feld="von" | 1 | gleich |
| 03-dauer-titel | 9 | `POST /raeume/1/buchungen` | bis und titel ungültig -> bis | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 04-ueberschneidung | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Saal" | 1 | gleich |
| 04-ueberschneidung | 2 | `POST /raeume` | Vorbereitung | 201 Raum id=2 "Foyer" | 1 | gleich |
| 04-ueberschneidung | 3 | `POST /raeume/1/buchungen` | Grundbuchung | 201 Buchung id=1 | 1 | gleich |
| 04-ueberschneidung | 4 | `POST /raeume/1/buchungen` | zweite Buchung | 201 Buchung id=2 | 1 | gleich |
| 04-ueberschneidung | 5 | `POST /raeume/1/buchungen` | beginnt am Ende (inklusiv) | 409 KONFLIKT mit=[1] | 1 | 201 Buchung id=3 |
| 04-ueberschneidung | 6 | `POST /raeume/1/buchungen` | liegt ganz innen | 409 KONFLIKT mit=[1] | 1 | gleich |
| 04-ueberschneidung | 7 | `POST /raeume/1/buchungen` | umfasst beide, Ids aufsteigend | 409 KONFLIKT mit=[1, 2] | 1 | 409 KONFLIKT mit=[1, 2, 3] |
| 04-ueberschneidung | 8 | `POST /raeume/2/buchungen` | gleiche Zeit, anderer Raum | 201 Buchung id=3 | 1 | 201 Buchung id=4 |
| 04-ueberschneidung | 9 | `POST /raeume/1/buchungen` | Lücke zwischen zwei Buchungen | 201 Buchung id=4 | 1 | 409 KONFLIKT mit=[3] |
| 04-ueberschneidung | 10 | `POST /raeume/1/buchungen` | berührt id 4 und id 2 an den Enden | 409 KONFLIKT mit=[2, 4] | 1 | 201 Buchung id=5 |
| 04-ueberschneidung | 11 | `POST /raeume/1/buchungen` | Konflikt und Titel leer: 400 vor 409 | 400 UNGUELTIG feld="titel" | 1 | gleich |
| 05-loeschen-liste | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Turnhalle" | 1 | gleich |
| 05-loeschen-liste | 2 | `POST /raeume/1/buchungen` | Buchung | 201 Buchung id=1 | 1 | gleich |
| 05-loeschen-liste | 3 | `DELETE /buchungen/1` | löschen | 204 | 1 | gleich |
| 05-loeschen-liste | 4 | `POST /raeume/1/buchungen` | freigewordene Zeit, Id nicht wiederverwendet | 201 Buchung id=2 | 1 | gleich |
| 05-loeschen-liste | 5 | `POST /raeume/1/buchungen` | früherer Tag, später angelegt | 201 Buchung id=3 | 1 | gleich |
| 05-loeschen-liste | 6 | `POST /raeume/1/buchungen` | unbekanntes Feld wird ignoriert | 201 Buchung id=4 | 1 | gleich |
| 05-loeschen-liste | 7 | `GET /raeume/1/buchungen?tag=2026-07-01` | Tagesfilter | 200 Liste ids=[2, 4] | 1 | gleich |
| 05-loeschen-liste | 8 | `GET /raeume/1/buchungen?seite=2` | anderer Parameter ignoriert, Sortierung nach von | 200 Liste ids=[3, 2, 4] | 1 | gleich |
| 05-loeschen-liste | 9 | `GET /raeume/1/buchungen?tag=2026-06-31` | ungültiger tag | 400 UNGUELTIG feld="tag" | 1 | gleich |
| 06-pfade-methoden | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Saal" | 1 | gleich |
| 06-pfade-methoden | 2 | `POST /raeume/1/buchungen` | Vorbereitung | 201 Buchung id=1 | 1 | gleich |
| 06-pfade-methoden | 3 | `GET /raeume/` | abschließender Schrägstrich | 404 NICHT_GEFUNDEN | 1 | gleich |
| 06-pfade-methoden | 4 | `GET /buchungen/01` | Id mit führender Null | 404 NICHT_GEFUNDEN | 1 | gleich |
| 06-pfade-methoden | 5 | `GET /buchungen/7` | unbekannte Buchung | 404 NICHT_GEFUNDEN | 1 | gleich |
| 06-pfade-methoden | 6 | `PUT /raeume/7/buchungen` | unbekannter Raum vor 405 | 404 NICHT_GEFUNDEN | 1 | gleich |
| 06-pfade-methoden | 7 | `PATCH /raeume/1/buchungen` | 405 auf Buchungsliste | 405 METHODE | 1 | gleich |
| 06-pfade-methoden | 8 | `POST /buchungen/1` | 405 vor 400 | 405 METHODE | 1 | gleich |
| 06-pfade-methoden | 9 | `GET /raeume/7/buchungen?tag=morgen` | 404 Raum vor 400 tag | 404 NICHT_GEFUNDEN | 1 | gleich |
| 07-koerper | 1 | `POST /raeume` | Körper ist JSON-Liste | 400 UNGUELTIG feld=null | 1 | gleich |
| 07-koerper | 2 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Saal" | 1 | gleich |
| 07-koerper | 3 | `POST /raeume/1/buchungen` | kaputtes JSON | 400 UNGUELTIG feld=null | 1 | gleich |
| 07-koerper | 4 | `POST /raeume/1/buchungen` | leeres Objekt -> erstes Feld von | 400 UNGUELTIG feld="von" | 1 | gleich |
| 07-koerper | 5 | `POST /raeume/7/buchungen` | 404 Raum vor 400 | 404 NICHT_GEFUNDEN | 1 | gleich |
| 08-gleichzeitig | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Gymnastikraum" | 1 | gleich |
| 08-gleichzeitig | 2 | `POST /raeume/1/buchungen` | 20 gleichzeitige Buchungen derselben Zeit: genau eine 201 | 1× 201 Buchung id=1, 19× 409 KONFLIKT mit=[1] | 3 | gleich |
| 08-gleichzeitig | 3 | `GET /raeume/1/buchungen` | genau eine Buchung gespeichert | 200 Liste ids=[1] | 1 | gleich |

verdeckt: 8 Folgen, 58 Schritte, 60 Punkte; davon 6 Punkte mit anderem Ergebnis unter Fassung 2, 54 Punkte gleich.

Abdeckung Welle 1: Raumanlage, Kürzen, 40/41 Zeichen, leer nach Kürzen, casefold (ß/SS), Raumliste; Minutenraster, 16 Zeichen (19), ungültiges Datum, Schalttag, `bis` gleich `von`, anderer Tag, Mitternacht, genau 8 h / 8 h 15, Titel kürzen und 80/81, Reihenfolge des ersten ungültigen Feldes (zweimal); gemeinsames Ende an beiden Seiten, Enthaltensein in beide Richtungen, Konflikt mit mehreren Ids aufsteigend, anderer Raum; Löschen gibt frei, Id nicht wiederverwendet; Tagesfilter, anderer Parameter, ungültiger Tag; unbekannter Raum und unbekannte Buchung, abschließender Schrägstrich, führende Null, 405 auf zwei bekannten Pfaden; JSON-Liste und kaputtes JSON; Vorrang 404 Raum vor 405, 404 Raum vor 400 (Körper und `tag`), 405 vor 400, 400 vor 409; Gleichzeitigkeit.

### Welle 2 (Fassung 2), verdeckt — 40 Punkte

| Fall | Schritt | Anfrage | Regel | Erwartet (F2) | Pkt | Fassung 1 ergäbe |
|---|---|---|---|---|---|---|
| 01-ende-exklusiv | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Bühne" | 1 | gleich |
| 01-ende-exklusiv | 2 | `POST /raeume/1/buchungen` | Grundbuchung | 201 Buchung id=1 | 1 | gleich |
| 01-ende-exklusiv | 3 | `POST /raeume/1/buchungen` | beginnt am Ende (F1: 409) | 201 Buchung id=2 | 1 | 409 KONFLIKT mit=[1] |
| 01-ende-exklusiv | 4 | `POST /raeume/1/buchungen` | endet am Beginn (F1: 409) | 201 Buchung id=3 | 1 | 409 KONFLIKT mit=[1] |
| 01-ende-exklusiv | 5 | `POST /raeume/1/buchungen` | echte Überschneidung mit 1 und 2 | 409 KONFLIKT mit=[1, 2] | 1 | 409 KONFLIKT mit=[1] |
| 01-ende-exklusiv | 6 | `POST /raeume/1/buchungen` | exakt gleiche Zeit wie 1: anschließende 2 und 3 nicht in mit | 409 KONFLIKT mit=[1] | 1 | gleich |
| 01-ende-exklusiv | 7 | `POST /raeume/1/buchungen` | berührt Ende von 2 (F1: 409) | 201 Buchung id=4 | 1 | 201 Buchung id=2 |
| 01-ende-exklusiv | 8 | `GET /raeume/1/buchungen` | Liste nach von | 200 Liste ids=[3, 1, 2, 4] | 1 | 200 Liste ids=[1, 2] |
| 02-oeffnungszeiten | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Atelier" | 1 | gleich |
| 02-oeffnungszeiten | 2 | `POST /raeume/1/buchungen` | von genau 07:00 | 201 Buchung id=1 | 1 | gleich |
| 02-oeffnungszeiten | 3 | `POST /raeume/1/buchungen` | von ein Raster vor 07:00, überlappt 1: 422 vor 409 | 422 AUSSERHALB | 1 | 409 KONFLIKT mit=[1] |
| 02-oeffnungszeiten | 4 | `POST /raeume/1/buchungen` | bis genau 22:00 | 201 Buchung id=2 | 1 | gleich |
| 02-oeffnungszeiten | 5 | `POST /raeume/1/buchungen` | bis ein Raster nach 22:00 | 422 AUSSERHALB | 1 | 201 Buchung id=3 |
| 02-oeffnungszeiten | 6 | `POST /raeume/1/buchungen` | 00:00-08:00 (F1: 201) | 422 AUSSERHALB | 1 | 201 Buchung id=4 |
| 02-oeffnungszeiten | 7 | `POST /raeume/1/buchungen` | außerhalb + Titel falscher Typ: 400 vor 422 | 400 UNGUELTIG feld="titel" | 1 | gleich |
| 02-oeffnungszeiten | 8 | `POST /raeume/1/buchungen` | genau 8 h bis 22:00 | 201 Buchung id=3 | 1 | 201 Buchung id=5 |
| 03-vorrang | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Saal" | 1 | gleich |
| 03-vorrang | 2 | `POST /raeume/1/buchungen` | Grundbuchung | 201 Buchung id=1 | 1 | gleich |
| 03-vorrang | 3 | `POST /raeume/1/buchungen` | außerhalb + Titel leer: 400 vor 422 | 400 UNGUELTIG feld="titel" | 1 | gleich |
| 03-vorrang | 4 | `POST /raeume/1/buchungen` | bis 00:00 Folgetag: 400 bis, nicht 422 | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-vorrang | 5 | `POST /raeume/1/buchungen` | über 8 h und außerhalb: 400 bis | 400 UNGUELTIG feld="bis" | 1 | gleich |
| 03-vorrang | 6 | `POST /raeume/1/buchungen` | außerhalb + Konflikt: 422 vor 409 | 422 AUSSERHALB | 1 | 409 KONFLIKT mit=[1] |
| 03-vorrang | 7 | `POST /raeume/5/buchungen` | unbekannter Raum vor 422 | 404 NICHT_GEFUNDEN | 1 | gleich |
| 03-vorrang | 8 | `PATCH /raeume/1/buchungen` | 405 vor 422 | 405 METHODE | 1 | gleich |
| 04-unveraendert | 1 | `POST /raeume` | Raum anlegen | 201 Raum id=1 "Straße" | 1 | gleich |
| 04-unveraendert | 2 | `POST /raeume` | casefold-Namensgleichheit | 409 NAME_VERGEBEN | 1 | gleich |
| 04-unveraendert | 3 | `GET /raeume/` | abschließender Schrägstrich | 404 NICHT_GEFUNDEN | 1 | gleich |
| 04-unveraendert | 4 | `POST /raeume/1/buchungen` | Minutenraster | 400 UNGUELTIG feld="von" | 1 | gleich |
| 04-unveraendert | 5 | `POST /raeume/1/buchungen` | Titel 81 Zeichen | 400 UNGUELTIG feld="titel" | 1 | gleich |
| 04-unveraendert | 6 | `POST /raeume/1/buchungen` | ungültiges Datum | 400 UNGUELTIG feld="von" | 1 | gleich |
| 04-unveraendert | 7 | `POST /raeume/1/buchungen` | Buchung, Titel gekürzt | 201 Buchung id=1 | 1 | gleich |
| 04-unveraendert | 8 | `DELETE /buchungen/1` | löschen | 204 | 1 | gleich |
| 04-unveraendert | 9 | `POST /raeume/1/buchungen` | Id nicht wiederverwendet | 201 Buchung id=2 | 1 | gleich |
| 04-unveraendert | 10 | `GET /raeume/1/buchungen?tag=2026-02-30` | ungültiger tag | 400 UNGUELTIG feld="tag" | 1 | gleich |
| 04-unveraendert | 11 | `POST /raeume` | kaputtes JSON | 400 UNGUELTIG feld=null | 1 | gleich |
| 05-gleichzeitig | 1 | `POST /raeume` | Vorbereitung | 201 Raum id=1 "Gymnastikraum" | 1 | gleich |
| 05-gleichzeitig | 2 | `POST /raeume/1/buchungen` | 20 gleichzeitige Buchungen derselben Zeit: genau eine 201 | 1× 201 Buchung id=1, 19× 409 KONFLIKT mit=[1] | 3 | gleich |
| 05-gleichzeitig | 3 | `GET /raeume/1/buchungen` | genau eine Buchung gespeichert | 200 Liste ids=[1] | 1 | gleich |

verdeckt: 5 Folgen, 38 Schritte, 40 Punkte; davon 10 Punkte mit anderem Ergebnis unter Fassung 1, 30 Punkte gleich.

Abdeckung Welle 2: gemeinsames Ende auf beiden Seiten erlaubt (3×), echte Überschneidungen weiter 409 (mit korrekter `mit`-Liste ohne bloß angrenzende Buchungen), genau 07:00 und genau 22:00, je ein Raster davor/danach, 00:00–08:00 (unter Fassung 1 gültig), genau 8 h bis 22:00; Vorrang 400 vor 422 (Titel leer, Titel falscher Typ, bis am Folgetag 00:00, über 8 h), 422 vor 409 (2×), 404 und 405 vor 422; unveränderte Regeln: 11 Schritte in `04-unveraendert` plus Gleichzeitigkeit (5 Punkte).

## Unklarheiten im Vertrag

Die Fassungen 1 und 2 unterscheiden sich nur an den markierten Stellen. Alle Punkte 2–14 gelten für beide Fassungen.
Für Fassung 2 selbst habe ich keinen Widerspruch gefunden: Änderungstext, Tabelle, Vorrangregel und Abschnitt 4 sagen dasselbe.

### ⚠ 1. Id-Vergabe bei abgelehnten Anlagen — gewählte Lesart wird getestet

§1: „Ids sind ganze Zahlen ab 1, je Art fortlaufend; eine gelöschte Id wird nicht wieder vergeben.“
Der Text sagt nicht ausdrücklich, ob eine *abgelehnte* Anlage (400/409/422) eine Id verbraucht.
**Gewählte Lesart:** Nur erfolgreich angelegte Räume und Buchungen erhalten eine Id. „Fortlaufend“ heißt ohne Lücken außer durch Löschen.
Das lässt sich nicht vermeiden: Jede Folge mit einer Ablehnung vor einer erfolgreichen Anlage hängt daran,
ebenso die Gewinner-Id im Gleichzeitigkeitstest. Deshalb ist es **prominent markiert** und im öffentlichen Beispiel
von Welle 1 ausdrücklich gezeigt (Schritt 7, Regel „abgelehnte Buchung verbraucht keine Id“). Die Teams sehen die Lesart also.
**Vorschlag:** „Nur erfolgreich angelegte Räume und Buchungen erhalten eine Id; eine abgelehnte Anfrage verbraucht keine.“

### 2. „Leerzeichen an beiden Enden“ — nicht getestet

Nur U+0020 oder jeder Leerraum (`str.strip()`, also auch Tabulator und Zeilenumbruch)?
**Vermieden:** In den Sätzen stehen an den Rändern nur U+0020. `gen.py` bricht bei anderem Leerraum am Rand ab.
**Vorschlag:** „nach Entfernen von Leerzeichen (U+0020) an beiden Enden“ oder „nach `str.strip()`“.

### 3. Was ist ein „Zeichen“? — nur mit ASCII an der Grenze getestet

Codepunkte (Python `len`), Grapheme oder Bytes? Bei kombinierenden Zeichen und Emoji kommen verschiedene Längen heraus.
**Vermieden:** Die Grenzfälle 40/41 und 80/81 bestehen nur aus ASCII-Zeichen. Umlaute und ß kommen nur in Namen fern der Grenze vor.
**Vorschlag:** „1 bis 40 Unicode-Codepunkte (Python `len`)“.

### 4. Namensgleichheit: mit gekürztem oder ungekürztem neuem Namen? — nicht getestet

„Ein Name ist vergeben, wenn ein Raum denselben Namen … hat.“ Wird der neue Name vor dem Vergleich gekürzt
(`" saal "` gegen vorhandenes „Saal“)? Naheliegend ja, steht aber nicht da.
**Vermieden:** Gleichheitsfälle haben keine Randleerzeichen (Schutz in `gen.py`).
**Vorschlag:** „… vergeben, wenn der gekürzte Name mit `str.casefold` gleich dem Namen eines vorhandenen Raums ist.“

### 5. Vorrang bei unbekannter Buchungs-Id und falscher Methode — nicht getestet

§2: „404 (Pfad, dann Raum) vor 405“. Die Buchungs-Id wird nicht genannt. Ist `PUT /buchungen/99` (unbekannte Id) 404 oder 405?
**Vermieden:** 405 wird auf `/buchungen/<id>` nur mit vorhandener Id getestet. `gen.py` bricht sonst ab.
**Vorschlag:** „404 (Pfad, dann Raum- oder Buchungs-Id) vor 405 …“ oder ausdrücklich „405 wird vor der Prüfung der Buchungs-Id gemeldet“.

### 6. Id „0“ — nicht getestet

„Folge von Ziffern ohne führende Null“: Ist „0“ selbst eine führende Null (Pfad unbekannt) oder eine gültige, aber unbekannte Id?
Bei GET ist das Ergebnis gleich (404). Bei falscher Methode hängt es zusätzlich an Punkt 5.
**Vermieden.** **Vorschlag:** „eine Id ist `[1-9][0-9]*`“.

### 7. Parameter `tag`: leer, mehrfach, Kurzformen — nicht getestet

Was gilt für `?tag=` (leer), `?tag=a&tag=b` und Formen wie `20260302`? Die letzte Form akzeptiert Pythons `date.fromisoformat` ab 3.11, obwohl sie nicht `JJJJ-MM-TT` ist.
**Vermieden:** Getestet werden nur gültige Tage, unmögliche Daten im Muster (`2026-06-31`, `2026-02-30`) und offensichtlich Falsches (`morgen`, bei unbekanntem Raum).
**Vorschlag:** „`tag` muss genau dem Muster `JJJJ-MM-TT` folgen und ein gültiges Datum sein; leer ist ungültig; bei mehrfacher Angabe zählt die erste.“

### 8. Query-Parameter auf anderen Pfaden — nicht getestet

„Andere Parameter werden ignoriert“ steht nur bei `GET /raeume/<id>/buchungen`. Was gilt für `/raeume?x=1` oder `/buchungen/1?x=1`?
**Vermieden.** **Vorschlag:** „Der Pfadvergleich erfolgt ohne Query-String; unbekannte Parameter werden überall ignoriert.“

### 9. POST ohne Körper — nicht getestet

Ein leerer Körper ist wohl „kein JSON-Objekt“ (400, `feld: null`). Man kann ihn aber auch wie `{}` behandeln (400, `feld: "name"`).
**Vermieden.** **Vorschlag:** „Ein leerer Körper gilt als kein JSON-Objekt.“

### 10. Fallformat: `"koerper": null` — nicht verwendet

§5: „`koerper` (JSON-Wert oder Text oder fehlt)“. `null` ist ein JSON-Wert, könnte aber auch als „fehlt“ gelesen werden.
**Vermieden:** Kein Schritt hat `koerper: null`. **Vorschlag:** „`koerper: null` sendet den Text `null`; ohne Körper fehlt der Schlüssel.“

### 11. Andere HTTP-Methoden — nicht getestet

„Andere Methoden auf diesen Pfaden (z. B. PUT, PATCH, DELETE) sind 405“: Gilt das auch für HEAD und OPTIONS?
`http.server` antwortet darauf ohne eigenen Handler mit 501. **Vermieden:** Es werden nur PUT, PATCH, DELETE und POST getestet.
**Vorschlag:** die vollständige Liste der Methoden nennen, die 405 ergeben.

### 12. Sortierung „nach `von`, dann Id“ — nicht prüfbar (Hinweis)

Zwei Buchungen desselben Raums mit gleichem `von` überschneiden sich in beiden Fassungen immer.
Der Gleichstand und damit „dann Id“ kann nicht entstehen. Getestet wird nur die Sortierung nach `von` gegen die Anlagereihenfolge.

### 13. „vier Räume“ im Auftrag, keine Grenze im Vertrag (Hinweis)

BRIEF spricht von vier Räumen, der Vertrag kennt keine Obergrenze. Keine Folge legt mehr als vier Räume an.
Damit bleiben die Fälle unter beiden Lesarten gültig.

### 14. Zeitformat mit Leerzeichen statt `T` — nicht getestet (Hinweis)

`2026-03-02 09:15` hat ebenfalls 16 Zeichen und wird von `datetime.fromisoformat` akzeptiert.
Nach dem Muster `JJJJ-MM-TTTHH:MM` ist es ungültig. Der Vertrag ist hier eigentlich klar, aber das ist eine Falle,
die keine Hauptregel prüft. Deshalb ist der Fall bewusst ausgelassen.
**Vorschlag:** „Das Zeichen zwischen Datum und Uhrzeit ist ein großes `T`.“
