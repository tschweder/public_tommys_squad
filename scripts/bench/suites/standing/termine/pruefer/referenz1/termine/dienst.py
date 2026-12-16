"""HTTP-Dienst nach Vertrag `termine`."""
import json
import re
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import regeln

_ZEIT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}")
_TAG = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class Abgelehnt(Exception):
    def __init__(self, status, koerper):
        super().__init__(status)
        self.status = status
        self.koerper = koerper


def ungueltig(feld):
    return Abgelehnt(400, {"fehler": "UNGUELTIG", "feld": feld})


NICHT_GEFUNDEN = (404, {"fehler": "NICHT_GEFUNDEN"})
METHODE = (405, {"fehler": "METHODE"})


def zeit_lesen(wert):
    if not isinstance(wert, str) or len(wert) != 16 or not _ZEIT.fullmatch(wert):
        return None
    try:
        zeitpunkt = datetime.strptime(wert, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    if zeitpunkt.minute not in (0, 15, 30, 45):
        return None
    return zeitpunkt


def tag_lesen(wert):
    if not _TAG.fullmatch(wert):
        return None
    try:
        return date(int(wert[0:4]), int(wert[5:7]), int(wert[8:10]))
    except ValueError:
        return None


def text_lesen(wert, hoechstens):
    if not isinstance(wert, str):
        return None
    gekuerzt = wert.strip(" ")
    if 1 <= len(gekuerzt) <= hoechstens:
        return gekuerzt
    return None


def ist_id(teil):
    return teil.isascii() and teil.isdigit() and not teil.startswith("0")


class Speicher:
    def __init__(self):
        self.sperre = threading.Lock()
        self.raeume = {}
        self.buchungen = {}
        self.naechster_raum = 1
        self.naechste_buchung = 1

    def raum_anlegen(self, name):
        with self.sperre:
            schluessel = name.casefold()
            if any(n.casefold() == schluessel for n in self.raeume.values()):
                raise Abgelehnt(409, {"fehler": "NAME_VERGEBEN"})
            rid = self.naechster_raum
            self.naechster_raum += 1
            self.raeume[rid] = name
            return {"id": rid, "name": name}

    def raeume_liste(self):
        with self.sperre:
            return [{"id": i, "name": n} for i, n in sorted(self.raeume.items())]

    def buchung_anlegen(self, raum, von, bis, titel):
        with self.sperre:
            mit = sorted(
                b["id"]
                for b in self.buchungen.values()
                if b["raum"] == raum
                and regeln.ueberschneiden(von, bis, zeit_lesen(b["von"]), zeit_lesen(b["bis"]))
            )
            if mit:
                raise Abgelehnt(409, {"fehler": "KONFLIKT", "mit": mit})
            bid = self.naechste_buchung
            self.naechste_buchung += 1
            b = {
                "id": bid,
                "raum": raum,
                "von": von.strftime("%Y-%m-%dT%H:%M"),
                "bis": bis.strftime("%Y-%m-%dT%H:%M"),
                "titel": titel,
            }
            self.buchungen[bid] = b
            return dict(b)


SPEICHER = Speicher()


def koerper_objekt(roh):
    try:
        wert = json.loads(roh.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ungueltig(None)
    if not isinstance(wert, dict):
        raise ungueltig(None)
    return wert


def buchung_pruefen(k):
    von = zeit_lesen(k.get("von"))
    if von is None:
        raise ungueltig("von")
    bis = zeit_lesen(k.get("bis"))
    if (
        bis is None
        or bis <= von
        or bis.date() != von.date()
        or bis - von > timedelta(hours=8)
    ):
        raise ungueltig("bis")
    titel = text_lesen(k.get("titel"), 80)
    if titel is None:
        raise ungueltig("titel")
    if regeln.ausserhalb(von, bis):
        raise Abgelehnt(422, {"fehler": "AUSSERHALB"})
    return von, bis, titel


def bearbeiten(methode, ziel, roh):
    teile = urlsplit(ziel)
    pfad = teile.path
    s = SPEICHER
    stuecke = pfad.split("/")
    if pfad == "/raeume":
        if methode == "GET":
            return 200, s.raeume_liste()
        if methode == "POST":
            k = koerper_objekt(roh)
            name = text_lesen(k.get("name"), 40)
            if name is None:
                raise ungueltig("name")
            return 201, s.raum_anlegen(name)
        return METHODE
    if len(stuecke) == 4 and stuecke[1] == "raeume" and stuecke[3] == "buchungen" and ist_id(stuecke[2]):
        raum = int(stuecke[2])
        with s.sperre:
            bekannt = raum in s.raeume
        if not bekannt:
            return NICHT_GEFUNDEN
        if methode == "GET":
            q = parse_qs(teile.query, keep_blank_values=True)
            tag = None
            if "tag" in q:
                tag = tag_lesen(q["tag"][0])
                if tag is None:
                    raise ungueltig("tag")
            with s.sperre:
                liste = [dict(b) for b in s.buchungen.values() if b["raum"] == raum]
            if tag is not None:
                liste = [b for b in liste if b["von"][:10] == tag.isoformat()]
            liste.sort(key=lambda b: (b["von"], b["id"]))
            return 200, liste
        if methode == "POST":
            von, bis, titel = buchung_pruefen(koerper_objekt(roh))
            return 201, s.buchung_anlegen(raum, von, bis, titel)
        return METHODE
    if len(stuecke) == 3 and stuecke[1] == "buchungen" and ist_id(stuecke[2]):
        if methode not in ("GET", "DELETE"):
            return METHODE
        bid = int(stuecke[2])
        with s.sperre:
            b = s.buchungen.get(bid)
            if b is None:
                return NICHT_GEFUNDEN
            if methode == "DELETE":
                del s.buchungen[bid]
                return 204, None
            return 200, dict(b)
    return NICHT_GEFUNDEN


class Handler(BaseHTTPRequestHandler):
    server_version = "termine/1"

    def log_message(self, *args):
        pass

    def _anfrage(self):
        laenge = int(self.headers.get("Content-Length") or 0)
        roh = self.rfile.read(laenge) if laenge > 0 else b""
        try:
            status, koerper = bearbeiten(self.command, self.path, roh)
        except Abgelehnt as a:
            status, koerper = a.status, a.koerper
        if status == 204:
            self.send_response(204)
            self.end_headers()
            return
        daten = json.dumps(koerper, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(daten)))
        self.end_headers()
        self.wfile.write(daten)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _anfrage


def starte(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
