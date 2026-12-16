#!/usr/bin/env python3
"""Generator für alle Prüffälle des Wettbewerbs `termine`.

Eine Quelle: alle Fälle liegen hier als strukturierte Daten. Die erwarteten
Antworten berechnet ein Regelmodell nach dem Vertragstext (Fassung 1 für
Welle 1, Fassung 2 für Welle 2). Zusätzlich trägt jeder Schritt eine von Hand
abgeleitete Kurz-Erwartung (`soll`); weicht das Modell davon ab, bricht der
Generator ab. Ein Schutz (`Mehrdeutig`) bricht ebenfalls ab, wenn ein Fall
eine Stelle berührt, an der der Vertrag mehrdeutig oder stumm ist.

Deterministisch: feste Seeds, keine Uhrzeit. `python3 pruefer/gen.py`
erzeugt alle Dateien Byte für Byte neu.
"""
import json
import os
import random
import re
import sys
from datetime import date, datetime, timedelta

HIER = os.path.dirname(os.path.abspath(__file__))
SEED = 20261214
FEHLT = object()  # Schritt ohne Körper


class Mehrdeutig(Exception):
    """Ein Fall berührt eine Stelle, die der Vertrag nicht eindeutig regelt."""


# --------------------------------------------------------------------------
# Regelmodell
# --------------------------------------------------------------------------
# Gemeinsam für beide Fassungen (wortgleich in Fassung 1 und 2): Pfade,
# Methoden, Körperprüfung, Räume, Zeitformat, Dauer, Titel, Liste, Tag-Filter,
# Löschen. Verschieden: Überschneidung (inklusiv/exklusiv) und die
# Öffnungszeiten samt Vorrang 422 (nur Fassung 2).

def _fehler(code, **mehr):
    k = {"fehler": code}
    k.update(mehr)
    return k


def _zeit(wert):
    """Vertrag §4: 'JJJJ-MM-TTTHH:MM', genau 16 Zeichen, gültig, Minuten 00/15/30/45."""
    if type(wert) is not str or len(wert) != 16:
        return None
    if wert[4] != "-" or wert[7] != "-" or wert[10] != "T" or wert[13] != ":":
        return None
    ziffern = wert[0:4] + wert[5:7] + wert[8:10] + wert[11:13] + wert[14:16]
    if any(z not in "0123456789" for z in ziffern):
        return None
    j, mo, t = int(wert[0:4]), int(wert[5:7]), int(wert[8:10])
    h, mi = int(wert[11:13]), int(wert[14:16])
    if mi not in (0, 15, 30, 45) or h > 23:
        return None
    try:
        return datetime(j, mo, t, h, mi)
    except ValueError:
        return None


def _text(wert, maximal):
    """name/titel: Text, nach Entfernen der Leerzeichen an beiden Enden 1..maximal Zeichen."""
    if type(wert) is not str:
        return None
    # Schutz: andere Leerraumzeichen als U+0020 an den Enden sind mehrdeutig
    # ("Leerzeichen" vs. str.strip()).
    if wert != wert.strip() and wert.strip(" ") != wert.strip():
        raise Mehrdeutig("anderer Leerraum als U+0020 am Rand: %r" % wert)
    g = wert.strip(" ")
    # Schutz: Zeichenzählung nur mit ASCII an der Grenze testen.
    if not g.isascii() and maximal - 2 <= len(g) <= maximal + 2:
        raise Mehrdeutig("Nicht-ASCII-Text an der Längengrenze: %r" % wert)
    if 1 <= len(g) <= maximal:
        return g
    return None


class Modell:
    def __init__(self, fassung):
        assert fassung in (1, 2)
        self.fassung = fassung
        self.raeume = []      # [(id, name)] in Anlagereihenfolge
        self.buchungen = []   # [dict] in Anlagereihenfolge
        self.n_raum = 0
        self.n_buchung = 0

    # ---- nur hier unterscheiden sich die Fassungen ----
    def _ueberschneidung(self, a_von, a_bis, b_von, b_bis):
        if self.fassung == 1:   # Fassung 1: von1 <= bis2 und von2 <= bis1
            return a_von <= b_bis and b_von <= a_bis
        return a_von < b_bis and b_von < a_bis   # Fassung 2: echt

    def _ausserhalb(self, von, bis):
        if self.fassung == 1:
            return False
        # Fassung 2: von nicht vor 07:00, bis nicht nach 22:00 (bis = 22:00 erlaubt)
        return (von.hour, von.minute) < (7, 0) or (bis.hour, bis.minute) > (22, 0)

    # ---- gemeinsam ----
    @staticmethod
    def _id(teil):
        if teil == "0":
            raise Mehrdeutig("Id '0': führende Null oder unbekannte Id?")
        if teil and all(c in "0123456789" for c in teil) and teil[0] != "0":
            return int(teil)
        return None

    def anfrage(self, methode, ziel, koerper):
        pfad, frage, query = ziel.partition("?")
        teile = pfad.split("/")
        if pfad == "/raeume":
            art, nr = "raeume", None
        elif len(teile) == 4 and teile[0] == "" and teile[1] == "raeume" and teile[3] == "buchungen" \
                and self._id(teile[2]) is not None:
            art, nr = "raum_buchungen", self._id(teile[2])
        elif len(teile) == 3 and teile[0] == "" and teile[1] == "buchungen" and self._id(teile[2]) is not None:
            art, nr = "buchung", self._id(teile[2])
        else:
            return 404, _fehler("NICHT_GEFUNDEN")             # 404 Pfad
        if frage and art != "raum_buchungen":
            raise Mehrdeutig("Query-Parameter auf %s sind nicht geregelt" % pfad)
        if methode not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise Mehrdeutig("Methode %s nicht geregelt" % methode)
        if methode in ("POST", "PUT", "PATCH") and koerper is FEHLT:
            raise Mehrdeutig("leerer Körper bei %s nicht getestet" % methode)
        if koerper is None:
            raise Mehrdeutig("koerper null: JSON-Wert null oder 'fehlt'?")

        if art == "raum_buchungen" and nr not in [r for r, _ in self.raeume]:
            return 404, _fehler("NICHT_GEFUNDEN")             # 404 Raum vor 405
        erlaubt = {"raeume": ("GET", "POST"), "raum_buchungen": ("GET", "POST"),
                   "buchung": ("GET", "DELETE")}[art]
        if methode not in erlaubt:
            if art == "buchung" and nr not in [b["id"] for b in self.buchungen]:
                raise Mehrdeutig("unbekannte Buchungs-Id + falsche Methode: 404 oder 405?")
            return 405, _fehler("METHODE")

        if art == "raeume" and methode == "GET":
            return 200, [{"id": r, "name": n} for r, n in sorted(self.raeume)]
        if art == "raeume":
            k = self._objekt(koerper)
            if k is None:
                return 400, _fehler("UNGUELTIG", feld=None)
            roh = k.get("name", FEHLT)
            name = _text(roh, 40) if roh is not FEHLT else None
            if name is None:
                return 400, _fehler("UNGUELTIG", feld="name")
            belegt = [n for _, n in self.raeume if n.casefold() == name.casefold()]
            if belegt and roh != name:
                raise Mehrdeutig("Namensgleichheit erst nach Kürzen: %r" % roh)
            if belegt:
                return 409, _fehler("NAME_VERGEBEN")
            self.n_raum += 1
            self.raeume.append((self.n_raum, name))
            return 201, {"id": self.n_raum, "name": name}
        if art == "raum_buchungen" and methode == "GET":
            liste = [b for b in self.buchungen if b["raum"] == nr]
            werte = [w for s, _, w in (p.partition("=") for p in query.split("&") if p) if s == "tag"]
            if len(werte) > 1:
                raise Mehrdeutig("mehrfacher tag-Parameter")
            if werte:
                tag = werte[0]
                if tag == "":
                    raise Mehrdeutig("leerer tag-Parameter")
                gueltig = None
                if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", tag):
                    try:
                        gueltig = date(int(tag[:4]), int(tag[5:7]), int(tag[8:]))
                    except ValueError:
                        gueltig = None
                if gueltig is None:
                    try:
                        date.fromisoformat(tag)
                        raise Mehrdeutig("tag %r: nicht JJJJ-MM-TT, aber von fromisoformat akzeptiert" % tag)
                    except ValueError:
                        pass
                    return 400, _fehler("UNGUELTIG", feld="tag")
                liste = [b for b in liste if b["von"][:10] == tag]
            liste = sorted(liste, key=lambda b: (b["von"], b["id"]))
            return 200, [dict(b) for b in liste]
        if art == "raum_buchungen":
            k = self._objekt(koerper)
            if k is None:
                return 400, _fehler("UNGUELTIG", feld=None)
            von = _zeit(k.get("von"))
            if von is None:
                return 400, _fehler("UNGUELTIG", feld="von")
            bis = _zeit(k.get("bis"))
            if bis is None or not bis > von or bis.date() != von.date() \
                    or bis - von > timedelta(hours=8):
                return 400, _fehler("UNGUELTIG", feld="bis")
            roh = k.get("titel", FEHLT)
            titel = _text(roh, 80) if roh is not FEHLT else None
            if titel is None:
                return 400, _fehler("UNGUELTIG", feld="titel")
            if self._ausserhalb(von, bis):              # Fassung 2: 422 vor 409
                return 422, _fehler("AUSSERHALB")
            mit = sorted(b["id"] for b in self.buchungen if b["raum"] == nr and
                         self._ueberschneidung(von, bis, _zeit(b["von"]), _zeit(b["bis"])))
            if mit:
                return 409, _fehler("KONFLIKT", mit=mit)
            self.n_buchung += 1
            b = {"id": self.n_buchung, "raum": nr, "von": k["von"], "bis": k["bis"], "titel": titel}
            self.buchungen.append(b)
            return 201, dict(b)
        # art == "buchung"
        treffer = [b for b in self.buchungen if b["id"] == nr]
        if not treffer:
            return 404, _fehler("NICHT_GEFUNDEN")
        if methode == "DELETE":
            self.buchungen.remove(treffer[0])
            return 204, None
        return 200, dict(treffer[0])

    @staticmethod
    def _objekt(koerper):
        if isinstance(koerper, str):          # Text wird unverändert gesendet
            try:
                wert = json.loads(koerper)
            except ValueError:
                return None
        else:
            wert = koerper
        return wert if isinstance(wert, dict) else None


# --------------------------------------------------------------------------
# Fallbeschreibung
# --------------------------------------------------------------------------

class S:
    """Ein Schritt. `soll` ist die von Hand abgeleitete Kurz-Erwartung:
    '201' | '201 id=N' | '200 ids=[..]' | '200' | '204' | '404' | '405' | '422'
    | '400 <feld|null>' | '409 NAME' | '409 [ids]'."""

    def __init__(self, methode, pfad, koerper=FEHLT, regel="", soll="", parallel=0, punkte=1):
        self.methode, self.pfad, self.koerper = methode, pfad, koerper
        self.regel, self.soll, self.parallel, self.punkte = regel, soll, parallel, punkte


def RAUM(name, regel, soll):
    return S("POST", "/raeume", {"name": name}, regel, soll)


def BUCH(raum, von, bis, titel, regel, soll, **mehr):
    k = {"von": von, "bis": bis, "titel": titel}
    k.update(mehr)
    return S("POST", "/raeume/%d/buchungen" % raum, k, regel, soll)


def GET(pfad, regel, soll):
    return S("GET", pfad, FEHLT, regel, soll)


_rng = random.Random(SEED)
_WOERTER = ["Probe", "Kurs", "Treffen", "Lesung", "Chor", "Yoga", "Elternabend",
            "Spieleabend", "Vortrag", "Sitzung", "Werkstatt", "Tanz", "Kino"]


def fuell_titel(laenge):
    teile = []
    while len(" ".join(teile)) < laenge:
        teile.append(_rng.choice(_WOERTER))
    t = " ".join(teile)[:laenge]
    t = t[:-1] + "X"            # kein Leerzeichen am Ende
    assert len(t) == laenge and t == t.strip(" ")
    return t


def fuell_name(laenge):
    zeichen = "abcdefghijklmnopqrstuvwxyz"
    t = "Raum " + "".join(_rng.choice(zeichen) for _ in range(laenge - 5))
    assert len(t) == laenge
    return t


NAME40 = fuell_name(40)
NAME41 = fuell_name(41)
TITEL80 = fuell_titel(80)
TITEL81 = fuell_titel(81)
TITEL81_W2 = fuell_titel(81)

# ------------------------------- Welle 1 ----------------------------------

W1_OEFFENTLICH = [
    RAUM("  Saal  ", "Raum anlegen, Name gekürzt", "201 id=1"),
    RAUM("Küche", "Raum anlegen", "201 id=2"),
    RAUM("SAAL", "Name vergeben (casefold)", "409 NAME"),
    GET("/raeume", "Raumliste nach Id", "200 ids=[1,2]"),
    BUCH(1, "2026-03-02T09:00", "2026-03-02T10:00", " Chorprobe ", "Buchung anlegen, Titel gekürzt", "201 id=1"),
    BUCH(1, "2026-03-02T10:00", "2026-03-02T11:00", "Yoga", "gemeinsames Ende überschneidet (inklusiv)", "409 [1]"),
    BUCH(1, "2026-03-03T10:00", "2026-03-03T11:00", "Yoga", "abgelehnte Buchung verbraucht keine Id", "201 id=2"),
    BUCH(1, "2026-03-02T10:15", "2026-03-02T12:00", "Probe", "Buchung nach Lücke", "201 id=3"),
    BUCH(1, "2026-03-02T13:10", "2026-03-02T14:00", "Kurs", "Minutenraster (von)", "400 von"),
    BUCH(1, "2026-03-02T13:00", "2026-03-02T21:15", "Kurs", "Dauer über 8 Stunden (bis)", "400 bis"),
    GET("/raeume/1/buchungen?tag=2026-03-02", "Tagesfilter, sortiert nach von", "200 ids=[1,3]"),
    GET("/buchungen/2", "Buchung lesen", "200"),
    S("DELETE", "/buchungen/1", FEHLT, "Buchung löschen", "204"),
    GET("/buchungen/1", "gelöschte Buchung", "404"),
    S("PUT", "/raeume", {"name": "Foyer"}, "nicht erlaubte Methode", "405"),
    S("POST", "/raeume", '{"name": "Foyer"', "kaputtes JSON", "400 null"),
    GET("/raeume/9/buchungen", "unbekannter Raum", "404"),
]

W1_VERDECKT = [
    ("01-raeume", [
        RAUM("Werkraum", "Raum anlegen", "201 id=1"),
        RAUM("  " + NAME40 + " ", "40 Zeichen nach Kürzen (Grenze) + Kürzen", "201 id=2"),
        RAUM(NAME41, "41 Zeichen", "400 name"),
        RAUM("     ", "nur Leerzeichen -> leer nach Kürzen", "400 name"),
        RAUM("Straße", "Raum mit ß", "201 id=3"),
        RAUM("STRASSE", "casefold: STRASSE == Straße", "409 NAME"),
        GET("/raeume", "Liste nach Id, gekürzte Namen", "200 ids=[1,2,3]"),
    ]),
    ("02-zeitformat", [
        RAUM("Saal", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-04-14T09:20", "2026-04-14T10:00", "Kurs", "Minutenraster von (:20)", "400 von"),
        BUCH(1, "2026-04-14T09:00:00", "2026-04-14T10:00", "Kurs", "von 19 statt 16 Zeichen", "400 von"),
        BUCH(1, "2026-02-29T09:00", "2026-02-29T10:00", "Kurs", "ungültiges Datum (kein Schaltjahr)", "400 von"),
        BUCH(1, "2028-02-29T00:00", "2028-02-29T08:00", "Nachtkurs", "Schalttag gültig, Start 00:00, genau 8 h", "201 id=1"),
    ]),
    ("03-dauer-titel", [
        RAUM("Foyer", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-05-11T10:00", "2026-05-11T10:00", "Kurs", "bis gleich von", "400 bis"),
        BUCH(1, "2026-05-11T23:00", "2026-05-12T01:00", "Kurs", "bis am Folgetag (2 h)", "400 bis"),
        BUCH(1, "2026-05-11T20:00", "2026-05-12T00:00", "Kurs", "bis = 00:00 des Folgetags", "400 bis"),
        BUCH(1, "2026-05-12T08:00", "2026-05-12T16:15", "Kurs", "8 h 15 min", "400 bis"),
        BUCH(1, "2026-05-12T08:00", "2026-05-12T16:00", "  " + TITEL80 + "  ", "genau 8 h, Titel 80 Zeichen nach Kürzen", "201 id=1"),
        BUCH(1, "2026-05-13T08:00", "2026-05-13T09:00", TITEL81, "Titel 81 Zeichen", "400 titel"),
        BUCH(1, "2026-05-13T08:07", "2026-05-13T07:00", "", "von, bis und titel ungültig -> von", "400 von"),
        BUCH(1, "2026-05-13T09:00", "2026-05-13T08:00", 42, "bis und titel ungültig -> bis", "400 bis"),
    ]),
    ("04-ueberschneidung", [
        RAUM("Saal", "Vorbereitung", "201 id=1"),
        RAUM("Foyer", "Vorbereitung", "201 id=2"),
        BUCH(1, "2026-06-08T10:00", "2026-06-08T12:00", "Chor", "Grundbuchung", "201 id=1"),
        BUCH(1, "2026-06-08T14:00", "2026-06-08T15:00", "Yoga", "zweite Buchung", "201 id=2"),
        BUCH(1, "2026-06-08T12:00", "2026-06-08T13:00", "Kurs", "beginnt am Ende (inklusiv)", "409 [1]"),
        BUCH(1, "2026-06-08T10:30", "2026-06-08T11:30", "Kurs", "liegt ganz innen", "409 [1]"),
        BUCH(1, "2026-06-08T09:00", "2026-06-08T16:00", "Kurs", "umfasst beide, Ids aufsteigend", "409 [1,2]"),
        BUCH(2, "2026-06-08T10:00", "2026-06-08T12:00", "Chor", "gleiche Zeit, anderer Raum", "201 id=3"),
        BUCH(1, "2026-06-08T12:15", "2026-06-08T13:45", "Kurs", "Lücke zwischen zwei Buchungen", "201 id=4"),
        BUCH(1, "2026-06-08T13:45", "2026-06-08T14:00", "Kurs", "berührt id 4 und id 2 an den Enden", "409 [2,4]"),
        BUCH(1, "2026-06-08T11:00", "2026-06-08T11:15", "", "Konflikt und Titel leer: 400 vor 409", "400 titel"),
    ]),
    ("05-loeschen-liste", [
        RAUM("Turnhalle", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-07-01T09:00", "2026-07-01T10:00", "Kurs", "Buchung", "201 id=1"),
        S("DELETE", "/buchungen/1", FEHLT, "löschen", "204"),
        BUCH(1, "2026-07-01T09:00", "2026-07-01T10:00", "Kurs neu", "freigewordene Zeit, Id nicht wiederverwendet", "201 id=2"),
        BUCH(1, "2026-06-30T18:00", "2026-06-30T19:00", "Vorabend", "früherer Tag, später angelegt", "201 id=3"),
        BUCH(1, "2026-07-01T11:00", "2026-07-01T12:00", "Tanz", "unbekanntes Feld wird ignoriert", "201 id=4",
             farbe="rot"),
        GET("/raeume/1/buchungen?tag=2026-07-01", "Tagesfilter", "200 ids=[2,4]"),
        GET("/raeume/1/buchungen?seite=2", "anderer Parameter ignoriert, Sortierung nach von", "200 ids=[3,2,4]"),
        GET("/raeume/1/buchungen?tag=2026-06-31", "ungültiger tag", "400 tag"),
    ]),
    ("06-pfade-methoden", [
        RAUM("Saal", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-08-03T10:00", "2026-08-03T11:00", "Kurs", "Vorbereitung", "201 id=1"),
        GET("/raeume/", "abschließender Schrägstrich", "404"),
        GET("/buchungen/01", "Id mit führender Null", "404"),
        GET("/buchungen/7", "unbekannte Buchung", "404"),
        S("PUT", "/raeume/7/buchungen", {"von": "x"}, "unbekannter Raum vor 405", "404"),
        S("PATCH", "/raeume/1/buchungen", {"titel": "neu"}, "405 auf Buchungsliste", "405"),
        S("POST", "/buchungen/1", "{kaputt", "405 vor 400", "405"),
        GET("/raeume/7/buchungen?tag=morgen", "404 Raum vor 400 tag", "404"),
    ]),
    ("07-koerper", [
        S("POST", "/raeume", ["Saal"], "Körper ist JSON-Liste", "400 null"),
        RAUM("Saal", "Vorbereitung", "201 id=1"),
        S("POST", "/raeume/1/buchungen", '{"von": "2026-09-01T10:00",', "kaputtes JSON", "400 null"),
        S("POST", "/raeume/1/buchungen", {}, "leeres Objekt -> erstes Feld von", "400 von"),
        S("POST", "/raeume/7/buchungen", "{kaputt", "404 Raum vor 400", "404"),
    ]),
    ("08-gleichzeitig", [
        RAUM("Gymnastikraum", "Vorbereitung", "201 id=1"),
        S("POST", "/raeume/1/buchungen",
          {"von": "2026-09-14T18:00", "bis": "2026-09-14T20:00", "titel": "Volleyball"},
          "20 gleichzeitige Buchungen derselben Zeit: genau eine 201", "PAR", parallel=20, punkte=3),
        GET("/raeume/1/buchungen", "genau eine Buchung gespeichert", "200 ids=[1]"),
    ]),
]

# ------------------------------- Welle 2 ----------------------------------

W2_OEFFENTLICH = [
    RAUM("Saal", "Raum anlegen", "201 id=1"),
    BUCH(1, "2026-03-02T09:00", "2026-03-02T10:00", "Chorprobe", "Buchung anlegen", "201 id=1"),
    BUCH(1, "2026-03-02T10:00", "2026-03-02T11:00", "Yoga", "gemeinsames Ende erlaubt (exklusiv)", "201 id=2"),
    BUCH(1, "2026-03-02T09:30", "2026-03-02T10:30", "Kurs", "echte Überschneidung", "409 [1,2]"),
    BUCH(1, "2026-03-02T06:30", "2026-03-02T08:00", "Frühsport", "beginnt vor 07:00", "422"),
    BUCH(1, "2026-03-02T21:00", "2026-03-02T22:15", "Spät", "endet nach 22:00", "422"),
    BUCH(1, "2026-03-02T07:00", "2026-03-02T09:00", "Frühsport", "beginnt genau 07:00", "201 id=3"),
    BUCH(1, "2026-03-02T20:00", "2026-03-02T22:00", "Kino", "endet genau 22:00", "201 id=4"),
    BUCH(1, "2026-03-02T05:00", "2026-03-02T06:00", "", "Titel leer und außerhalb: 400 vor 422", "400 titel"),
    BUCH(1, "2026-03-02T21:30", "2026-03-02T22:30", "Spät", "außerhalb und Konflikt: 422 vor 409", "422"),
    BUCH(1, "2026-03-02T12:10", "2026-03-02T13:00", "Kurs", "Minutenraster (unverändert)", "400 von"),
    GET("/raeume/1/buchungen?tag=2026-03-02", "Tagesfilter, sortiert nach von", "200 ids=[3,1,2,4]"),
    S("DELETE", "/buchungen/2", FEHLT, "Buchung löschen", "204"),
    GET("/buchungen/2", "gelöschte Buchung", "404"),
    S("PUT", "/raeume", {"name": "Foyer"}, "nicht erlaubte Methode", "405"),
]

W2_VERDECKT = [
    ("01-ende-exklusiv", [
        RAUM("Bühne", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-05-04T10:00", "2026-05-04T12:00", "Theater", "Grundbuchung", "201 id=1"),
        BUCH(1, "2026-05-04T12:00", "2026-05-04T13:00", "Kurs", "beginnt am Ende (F1: 409)", "201 id=2"),
        BUCH(1, "2026-05-04T08:00", "2026-05-04T10:00", "Kurs", "endet am Beginn (F1: 409)", "201 id=3"),
        BUCH(1, "2026-05-04T11:45", "2026-05-04T12:15", "Kurs", "echte Überschneidung mit 1 und 2", "409 [1,2]"),
        BUCH(1, "2026-05-04T10:00", "2026-05-04T12:00", "Kurs", "exakt gleiche Zeit wie 1: anschließende 2 und 3 nicht in mit", "409 [1]"),
        BUCH(1, "2026-05-04T13:00", "2026-05-04T13:15", "Pause", "berührt Ende von 2 (F1: 409)", "201 id=4"),
        GET("/raeume/1/buchungen", "Liste nach von", "200 ids=[3,1,2,4]"),
    ]),
    ("02-oeffnungszeiten", [
        RAUM("Atelier", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-06-15T07:00", "2026-06-15T08:00", "Malen", "von genau 07:00", "201 id=1"),
        BUCH(1, "2026-06-15T06:45", "2026-06-15T08:00", "Malen", "von ein Raster vor 07:00, überlappt 1: 422 vor 409", "422"),
        BUCH(1, "2026-06-15T21:00", "2026-06-15T22:00", "Malen", "bis genau 22:00", "201 id=2"),
        BUCH(1, "2026-06-16T21:00", "2026-06-16T22:15", "Malen", "bis ein Raster nach 22:00", "422"),
        BUCH(1, "2026-06-16T00:00", "2026-06-16T08:00", "Nacht", "00:00-08:00 (F1: 201)", "422"),
        BUCH(1, "2026-06-16T22:00", "2026-06-16T22:45", {"text": "Spät"}, "außerhalb + Titel falscher Typ: 400 vor 422", "400 titel"),
        BUCH(1, "2026-06-17T14:00", "2026-06-17T22:00", "Lang", "genau 8 h bis 22:00", "201 id=3"),
    ]),
    ("03-vorrang", [
        RAUM("Saal", "Vorbereitung", "201 id=1"),
        BUCH(1, "2026-07-06T09:00", "2026-07-06T10:00", "Kurs", "Grundbuchung", "201 id=1"),
        BUCH(1, "2026-07-06T06:00", "2026-07-06T06:30", "  ", "außerhalb + Titel leer: 400 vor 422", "400 titel"),
        BUCH(1, "2026-07-06T21:00", "2026-07-07T00:00", "Spät", "bis 00:00 Folgetag: 400 bis, nicht 422", "400 bis"),
        BUCH(1, "2026-07-06T05:45", "2026-07-06T14:00", "Lang", "über 8 h und außerhalb: 400 bis", "400 bis"),
        BUCH(1, "2026-07-06T06:00", "2026-07-06T09:30", "Früh", "außerhalb + Konflikt: 422 vor 409", "422"),
        S("POST", "/raeume/5/buchungen", {"von": "2026-07-06T05:00", "bis": "2026-07-06T06:00", "titel": "x"},
          "unbekannter Raum vor 422", "404"),
        S("PATCH", "/raeume/1/buchungen", {"von": "2026-07-06T05:00", "bis": "2026-07-06T06:00", "titel": "x"},
          "405 vor 422", "405"),
    ]),
    ("04-unveraendert", [
        RAUM("Straße", "Raum anlegen", "201 id=1"),
        RAUM("STRASSE", "casefold-Namensgleichheit", "409 NAME"),
        GET("/raeume/", "abschließender Schrägstrich", "404"),
        BUCH(1, "2026-08-10T10:50", "2026-08-10T12:00", "Kurs", "Minutenraster", "400 von"),
        BUCH(1, "2026-08-10T10:00", "2026-08-10T11:00", TITEL81_W2, "Titel 81 Zeichen", "400 titel"),
        BUCH(1, "2026-04-31T10:00", "2026-04-31T11:00", "Kurs", "ungültiges Datum", "400 von"),
        BUCH(1, "2026-08-10T10:00", "2026-08-10T11:00", " Kurs ", "Buchung, Titel gekürzt", "201 id=1"),
        S("DELETE", "/buchungen/1", FEHLT, "löschen", "204"),
        BUCH(1, "2026-08-10T10:00", "2026-08-10T11:00", "Kurs", "Id nicht wiederverwendet", "201 id=2"),
        GET("/raeume/1/buchungen?tag=2026-02-30", "ungültiger tag", "400 tag"),
        S("POST", "/raeume", '{"name": ', "kaputtes JSON", "400 null"),
    ]),
    ("05-gleichzeitig", [
        RAUM("Gymnastikraum", "Vorbereitung", "201 id=1"),
        S("POST", "/raeume/1/buchungen",
          {"von": "2026-09-21T19:00", "bis": "2026-09-21T21:00", "titel": "Badminton"},
          "20 gleichzeitige Buchungen derselben Zeit: genau eine 201", "PAR", parallel=20, punkte=3),
        GET("/raeume/1/buchungen", "genau eine Buchung gespeichert", "200 ids=[1]"),
    ]),
]


# --------------------------------------------------------------------------
# Auswertung und Ausgabe
# --------------------------------------------------------------------------

def _pruefe_soll(soll, status, antwort, ort):
    ok = True
    teile = soll.split(" ", 1)
    if int(teile[0]) != status:
        ok = False
    elif len(teile) == 2:
        rest = teile[1]
        if status == 201 and rest.startswith("id="):
            ok = antwort.get("id") == int(rest[3:])
        elif status == 200 and rest.startswith("ids="):
            ok = [x["id"] for x in antwort] == json.loads(rest[4:])
        elif status == 400:
            ok = antwort == {"fehler": "UNGUELTIG", "feld": None if rest == "null" else rest}
        elif status == 409 and rest == "NAME":
            ok = antwort == {"fehler": "NAME_VERGEBEN"}
        elif status == 409:
            ok = antwort == {"fehler": "KONFLIKT", "mit": json.loads(rest)}
        else:
            ok = False
    else:
        erwartet = {404: {"fehler": "NICHT_GEFUNDEN"}, 405: {"fehler": "METHODE"},
                    422: {"fehler": "AUSSERHALB"}, 204: None}
        if status in erwartet:
            ok = antwort == erwartet[status]
    if not ok:
        raise SystemExit("Modell weicht von Hand-Erwartung ab (%s): soll %r, Modell %r %r"
                         % (ort, soll, status, antwort))


def _kurz(status, antwort):
    if status == 204:
        return "204"
    if status == 201:
        if "raum" in antwort:
            return "201 Buchung id=%d" % antwort["id"]
        return "201 Raum id=%d \"%s\"" % (antwort["id"], antwort["name"]
                                          if len(antwort["name"]) < 20 else antwort["name"][:12] + "…")
    if status == 200 and isinstance(antwort, list):
        return "200 Liste ids=%s" % json.dumps([x["id"] for x in antwort])
    if status == 200:
        return "200 Buchung id=%d" % antwort["id"]
    t = "%d %s" % (status, antwort["fehler"])
    if "feld" in antwort:
        t += " feld=%s" % json.dumps(antwort["feld"])
    if "mit" in antwort:
        t += " mit=%s" % json.dumps(antwort["mit"])
    return t


def ablauf(schritte, fassung, ort):
    """Berechnet die Schritte (Vertragsformat) und Übersichtszeilen."""
    modell = Modell(fassung)
    anderes = Modell(3 - fassung)
    aus, zeilen = [], []
    for i, s in enumerate(schritte, 1):
        try:
            if s.parallel:
                antworten = [modell.anfrage(s.methode, s.pfad, s.koerper) for _ in range(s.parallel)]
                alt = [anderes.anfrage(s.methode, s.pfad, s.koerper) for _ in range(s.parallel)]
            else:
                status, antwort = modell.anfrage(s.methode, s.pfad, s.koerper)
                alt_status, alt_antwort = anderes.anfrage(s.methode, s.pfad, s.koerper)
        except Mehrdeutig as m:
            raise SystemExit("%s Schritt %d berührt eine mehrdeutige Stelle: %s" % (ort, i, m))
        if s.parallel:
            (status, antwort), rest = antworten[0], antworten[1:]
            assert status == 201 and len({json.dumps(r) for r in rest}) == 1 and rest[0][0] == 409, ort
            schritt = {"methode": s.methode, "pfad": s.pfad, "koerper": s.koerper,
                       "parallel": s.parallel, "punkte": s.punkte,
                       "status": status, "antwort": antwort,
                       "status_rest": rest[0][0], "antwort_rest": rest[0][1]}
            kurz = "1× %s, %d× %s" % (_kurz(status, antwort), len(rest), _kurz(*rest[0]))
            diff = antworten != alt
        else:
            _pruefe_soll(s.soll, status, antwort, "%s Schritt %d" % (ort, i))
            schritt = {"methode": s.methode, "pfad": s.pfad}
            if s.koerper is not FEHLT:
                schritt["koerper"] = s.koerper
            schritt["status"] = status
            schritt["antwort"] = antwort
            kurz = _kurz(status, antwort)
            diff = (status, antwort) != (alt_status, alt_antwort)
        aus.append(schritt)
        zeilen.append({"schritt": i, "anfrage": "%s %s" % (s.methode, s.pfad), "regel": s.regel,
                       "erwartet": kurz, "punkte": s.punkte, "anders": diff,
                       "anders_kurz": "" if not diff or s.parallel else _kurz(alt_status, alt_antwort)})
    return aus, zeilen


def _schreibe(pfad, daten):
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    text = json.dumps(daten, ensure_ascii=False, indent=2) + "\n"
    with open(pfad, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _leere(verz):
    if os.path.isdir(verz):
        for n in sorted(os.listdir(verz)):
            if n.endswith(".json"):
                os.remove(os.path.join(verz, n))


def _md_zelle(t):
    return str(t).replace("|", "\\|")


def welle(nr, oeffentlich, verdeckt):
    basis = os.path.join(HIER, "welle%d" % nr)
    andere = 3 - nr
    for teil in ("oeffentlich", "verdeckt"):
        _leere(os.path.join(basis, teil))
    md = ["# Übersicht Welle %d (erzeugt von gen.py, Vertrag Fassung %d)" % (nr, nr), ""]
    summe = {}
    sets = [("oeffentlich", [("ablauf", oeffentlich)]), ("verdeckt", verdeckt)]
    for teil, sequenzen in sets:
        punkte = schritte_n = anders_n = 0
        md += ["## %s" % teil, "",
               "| Fall | Schritt | Anfrage | Regel | Erwartet (F%d) | Pkt | Fassung %d ergäbe |" % (nr, andere),
               "|---|---|---|---|---|---|---|"]
        for name, schritte in sequenzen:
            aus, zeilen = ablauf(schritte, nr, "welle%d/%s/%s" % (nr, teil, name))
            datei = "ablauf.json" if teil == "oeffentlich" else name + ".json"
            _schreibe(os.path.join(basis, teil, datei), aus)
            for z in zeilen:
                punkte += z["punkte"]
                schritte_n += 1
                anders_n += z["punkte"] if z["anders"] else 0
                md.append("| %s | %d | `%s` | %s | %s | %d | %s |" % (
                    name, z["schritt"], _md_zelle(z["anfrage"]), _md_zelle(z["regel"]),
                    _md_zelle(z["erwartet"]), z["punkte"],
                    (_md_zelle(z["anders_kurz"]) or "anders") if z["anders"] else "gleich"))
        summe[teil] = (len(sequenzen), schritte_n, punkte, anders_n)
        md += ["", "%s: %d Folgen, %d Schritte, %d Punkte; davon %d Punkte mit anderem Ergebnis unter "
               "Fassung %d, %d Punkte gleich." % (teil, len(sequenzen), schritte_n, punkte, anders_n,
                                                 andere, punkte - anders_n), ""]
    with open(os.path.join(basis, "UEBERSICHT.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(md))
    return summe


def main():
    gesamt = {}
    for nr, oe, ve in ((1, W1_OEFFENTLICH, W1_VERDECKT), (2, W2_OEFFENTLICH, W2_VERDECKT)):
        gesamt[nr] = welle(nr, oe, ve)
    for nr, s in gesamt.items():
        for teil, (folgen, schritte, punkte, anders) in s.items():
            print("Welle %d %-11s %d Folgen, %2d Schritte, %2d Punkte (%d anders unter Fassung %d)"
                  % (nr, teil, folgen, schritte, punkte, anders, 3 - nr))


if __name__ == "__main__":
    sys.exit(main())
