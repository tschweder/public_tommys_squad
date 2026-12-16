# Übersicht Welle 2 (erzeugt von gen.py, Vertrag Fassung 2)

## oeffentlich

| Fall | Schritt | Anfrage | Regel | Erwartet (F2) | Pkt | Fassung 1 ergäbe |
|---|---|---|---|---|---|---|
| ablauf | 1 | `POST /raeume` | Raum anlegen | 201 Raum id=1 "Saal" | 1 | gleich |
| ablauf | 2 | `POST /raeume/1/buchungen` | Buchung anlegen | 201 Buchung id=1 | 1 | gleich |
| ablauf | 3 | `POST /raeume/1/buchungen` | gemeinsames Ende erlaubt (exklusiv) | 201 Buchung id=2 | 1 | 409 KONFLIKT mit=[1] |
| ablauf | 4 | `POST /raeume/1/buchungen` | echte Überschneidung | 409 KONFLIKT mit=[1, 2] | 1 | 409 KONFLIKT mit=[1] |
| ablauf | 5 | `POST /raeume/1/buchungen` | beginnt vor 07:00 | 422 AUSSERHALB | 1 | 201 Buchung id=2 |
| ablauf | 6 | `POST /raeume/1/buchungen` | endet nach 22:00 | 422 AUSSERHALB | 1 | 201 Buchung id=3 |
| ablauf | 7 | `POST /raeume/1/buchungen` | beginnt genau 07:00 | 201 Buchung id=3 | 1 | 409 KONFLIKT mit=[1, 2] |
| ablauf | 8 | `POST /raeume/1/buchungen` | endet genau 22:00 | 201 Buchung id=4 | 1 | 409 KONFLIKT mit=[3] |
| ablauf | 9 | `POST /raeume/1/buchungen` | Titel leer und außerhalb: 400 vor 422 | 400 UNGUELTIG feld="titel" | 1 | gleich |
| ablauf | 10 | `POST /raeume/1/buchungen` | außerhalb und Konflikt: 422 vor 409 | 422 AUSSERHALB | 1 | 409 KONFLIKT mit=[3] |
| ablauf | 11 | `POST /raeume/1/buchungen` | Minutenraster (unverändert) | 400 UNGUELTIG feld="von" | 1 | gleich |
| ablauf | 12 | `GET /raeume/1/buchungen?tag=2026-03-02` | Tagesfilter, sortiert nach von | 200 Liste ids=[3, 1, 2, 4] | 1 | 200 Liste ids=[2, 1, 3] |
| ablauf | 13 | `DELETE /buchungen/2` | Buchung löschen | 204 | 1 | gleich |
| ablauf | 14 | `GET /buchungen/2` | gelöschte Buchung | 404 NICHT_GEFUNDEN | 1 | gleich |
| ablauf | 15 | `PUT /raeume` | nicht erlaubte Methode | 405 METHODE | 1 | gleich |

oeffentlich: 1 Folgen, 15 Schritte, 15 Punkte; davon 8 Punkte mit anderem Ergebnis unter Fassung 1, 7 Punkte gleich.

## verdeckt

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
