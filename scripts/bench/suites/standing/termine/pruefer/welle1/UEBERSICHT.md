# Übersicht Welle 1 (erzeugt von gen.py, Vertrag Fassung 1)

## oeffentlich

| Fall | Schritt | Anfrage | Regel | Erwartet (F1) | Pkt | Fassung 2 ergäbe |
|---|---|---|---|---|---|---|
| ablauf | 1 | `POST /raeume` | Raum anlegen, Name gekürzt | 201 Raum id=1 "Saal" | 1 | gleich |
| ablauf | 2 | `POST /raeume` | Raum anlegen | 201 Raum id=2 "Küche" | 1 | gleich |
| ablauf | 3 | `POST /raeume` | Name vergeben (casefold) | 409 NAME_VERGEBEN | 1 | gleich |
| ablauf | 4 | `GET /raeume` | Raumliste nach Id | 200 Liste ids=[1, 2] | 1 | gleich |
| ablauf | 5 | `POST /raeume/1/buchungen` | Buchung anlegen, Titel gekürzt | 201 Buchung id=1 | 1 | gleich |
| ablauf | 6 | `POST /raeume/1/buchungen` | gemeinsames Ende überschneidet (inklusiv) | 409 KONFLIKT mit=[1] | 1 | 201 Buchung id=2 |
| ablauf | 7 | `POST /raeume/1/buchungen` | abgelehnte Buchung verbraucht keine Id | 201 Buchung id=2 | 1 | 201 Buchung id=3 |
| ablauf | 8 | `POST /raeume/1/buchungen` | Buchung nach Lücke | 201 Buchung id=3 | 1 | 409 KONFLIKT mit=[2] |
| ablauf | 9 | `POST /raeume/1/buchungen` | Minutenraster (von) | 400 UNGUELTIG feld="von" | 1 | gleich |
| ablauf | 10 | `POST /raeume/1/buchungen` | Dauer über 8 Stunden (bis) | 400 UNGUELTIG feld="bis" | 1 | gleich |
| ablauf | 11 | `GET /raeume/1/buchungen?tag=2026-03-02` | Tagesfilter, sortiert nach von | 200 Liste ids=[1, 3] | 1 | 200 Liste ids=[1, 2] |
| ablauf | 12 | `GET /buchungen/2` | Buchung lesen | 200 Buchung id=2 | 1 | 200 Buchung id=2 |
| ablauf | 13 | `DELETE /buchungen/1` | Buchung löschen | 204 | 1 | gleich |
| ablauf | 14 | `GET /buchungen/1` | gelöschte Buchung | 404 NICHT_GEFUNDEN | 1 | gleich |
| ablauf | 15 | `PUT /raeume` | nicht erlaubte Methode | 405 METHODE | 1 | gleich |
| ablauf | 16 | `POST /raeume` | kaputtes JSON | 400 UNGUELTIG feld=null | 1 | gleich |
| ablauf | 17 | `GET /raeume/9/buchungen` | unbekannter Raum | 404 NICHT_GEFUNDEN | 1 | gleich |

oeffentlich: 1 Folgen, 17 Schritte, 17 Punkte; davon 5 Punkte mit anderem Ergebnis unter Fassung 2, 12 Punkte gleich.

## verdeckt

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
