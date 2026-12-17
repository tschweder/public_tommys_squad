# Vertrag `termine`, Fassung 2

Verbindlich. Die Beispiele in `beispiele/ablauf.json` erfüllen diesen Text;
wo sie sich zu widersprechen scheinen, gilt der Text.

## 1. Start

`python3 -m termine --port <n>` startet den Dienst auf `127.0.0.1:<n>` und
läuft, bis er beendet wird. Er beantwortet Anfragen nebenläufig
(`http.server.ThreadingHTTPServer` oder gleichwertig); zwei gleichzeitige
Buchungen dürfen nie beide eine Überschneidung erzeugen. Die Daten liegen im
Speicher. Ids sind ganze Zahlen ab 1, je Art (Raum, Buchung) fortlaufend; eine
gelöschte Id wird nicht wieder vergeben. Eine abgelehnte Anlage (jeder Status außer 201)
verbraucht keine Id.

## 2. Allgemeine Regeln

- Jede Antwort mit Inhalt hat `Content-Type: application/json; charset=utf-8`
  und einen JSON-Körper. Eine Antwort 204 hat keinen Körper.
- Ein Fehler hat den Körper `{"fehler": <CODE>}` und, wo unten genannt,
  weitere Felder. Codes und Status:

| Status | `fehler` | wann |
|---|---|---|
| 400 | `UNGUELTIG` | Körper ist kein JSON-Objekt, Feld fehlt, hat den falschen Typ oder einen ungültigen Wert; dazu `"feld": <Name>` (das erste ungültige Feld in der Reihenfolge der Felder unten) oder `"feld": null`, wenn der Körper kein JSON-Objekt ist |
| 404 | `NICHT_GEFUNDEN` | unbekannter Pfad, unbekannte Raum- oder Buchungs-Id |
| 405 | `METHODE` | bekannter Pfad, aber nicht erlaubte Methode |
| 409 | `NAME_VERGEBEN` | Raumname schon vergeben |
| 409 | `KONFLIKT` | Buchung überschneidet sich; dazu `"mit": [Ids]`, aufsteigend |
| 422 | `AUSSERHALB` | Buchung liegt nicht ganz in den Öffnungszeiten (Fassung 2) |

- Unbekannte Felder in einem Körper werden ignoriert.
- Ein Pfad mit abschließendem `/` ist ein anderer, unbekannter Pfad. Eine Id
  im Pfad ist eine Folge von Ziffern ohne führende Null; alles andere an
  ihrer Stelle ist ein unbekannter Pfad (404).
- Wird eine Anfrage aus mehreren Gründen abgelehnt, gilt diese Reihenfolge:
  404 (Pfad, dann Raum) vor 405 vor 400 vor 422 vor 409 (Fassung 2).

## 3. Räume

**`POST /raeume`** mit `{"name": <Text>}` legt einen Raum an.
- `name`: Text, nach Entfernen der Leerzeichen an beiden Enden 1 bis 40
  Zeichen; gespeichert wird der so gekürzte Text.
- Ein Name ist vergeben, wenn ein Raum denselben Namen ohne Rücksicht auf
  Groß- und Kleinschreibung hat (`str.casefold`).
- Antwort 201: `{"id": <Id>, "name": <Name>}`.

**`GET /raeume`** — 200: Liste aller Räume `[{"id", "name"}, ...]` nach Id.

## 4. Buchungen

Eine Zeit ist ein Text `JJJJ-MM-TTTHH:MM` (genau 16 Zeichen, gültiges Datum
und gültige Uhrzeit, z. B. `2026-03-02T09:15`), ohne Zeitzone. Gültig sind
nur Minuten 00, 15, 30 und 45.

**`POST /raeume/<id>/buchungen`** mit
`{"von": <Zeit>, "bis": <Zeit>, "titel": <Text>}` legt eine Buchung an.
Felder in dieser Reihenfolge geprüft: `von`, `bis`, `titel`.
- `von` und `bis`: Zeiten wie oben; `bis` muss später als `von` sein und am
  selben Tag liegen (`bis` = `00:00` des Folgetags ist nicht erlaubt), die
  Dauer höchstens 8 Stunden. Verletzt `bis` eine dieser Regeln, ist `bis` das
  ungültige Feld.
- `titel`: Text, nach Entfernen der Leerzeichen an beiden Enden 1 bis 80
  Zeichen; gespeichert wird der gekürzte Text.
- **Öffnungszeiten (Fassung 2):** `von` darf nicht vor 07:00 liegen und
  `bis` nicht nach 22:00 (`bis` = 22:00 ist erlaubt). Sonst 422 `AUSSERHALB`.
  Geprüft wird das erst, wenn alle Felder gültig sind.
- **Überschneidung (Ende exklusiv, Fassung 2):** Zwei Buchungen desselben
  Raums überschneiden sich, wenn `von1 < bis2` und `von2 < bis1`. Eine
  Buchung 09:00–10:00 und eine 10:00–11:00 überschneiden sich also nicht.
- Antwort 201: `{"id": <Id>, "raum": <Raum-Id>, "von": ..., "bis": ...,
  "titel": ...}`; außerhalb der Öffnungszeiten 422 `AUSSERHALB`; bei Überschneidung 409 `KONFLIKT` mit den Ids aller
  Buchungen dieses Raums, mit denen sie sich überschneidet.

**`GET /raeume/<id>/buchungen`** — 200: Liste der Buchungen dieses Raums,
sortiert nach `von`, dann Id. Mit dem Parameter `?tag=JJJJ-MM-TT` nur die
Buchungen, deren `von` an diesem Tag liegt; ein ungültiger `tag` ist 400 mit
`"feld": "tag"`. Andere Parameter werden ignoriert.

**`DELETE /buchungen/<id>`** — 204; unbekannte Id 404.

**`GET /buchungen/<id>`** — 200 mit der Buchung wie bei der Anlage.

Erlaubte Methoden: `/raeume` GET und POST; `/raeume/<id>/buchungen` GET und
POST; `/buchungen/<id>` GET und DELETE. Andere Methoden auf diesen Pfaden
(z. B. PUT, PATCH, DELETE) sind 405.

## 5. Beispiele

`beispiele/ablauf.json` ist eine Liste von Schritten
`{"methode", "pfad", "koerper" (JSON-Wert oder Text oder fehlt),
"status", "antwort" (erwarteter JSON-Körper oder null bei 204)}`. Ist
`koerper` ein Text, wird er unverändert als Körper gesendet (für kaputtes
JSON). Die Schritte laufen in dieser Reihenfolge gegen einen frisch
gestarteten Dienst.
