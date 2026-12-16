#!/usr/bin/env python3
"""Prüfer für `termine`.

    python3 pruefer/check.py --welle 1|2 --repo <pfad> --json <out.json>

Startet je Ablaufdatei den Dienst des Teams frisch (`python3 -m termine --port P`,
Arbeitsverzeichnis = Repository, PYTHONDONTWRITEBYTECODE=1), schickt die Schritte
mit http.client und vergleicht Status, JSON-Körper (exakt, typgenau) und
Content-Type. Ein Punkt je Schritt; parallele Schritte zählen `punkte`.
Absturz, Zeitüberschreitung oder fehlendes Paket kosten die betroffenen
Schritte; der Prüfer läuft trotzdem zu Ende.
"""
import argparse
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HIER = os.path.dirname(os.path.abspath(__file__))
START_FRIST = 10.0      # Sekunden, bis der Port offen sein muss
SCHRITT_FRIST = 5.0     # Sekunden je Anfrage
PARALLEL_FRIST = 15.0   # Sekunden für einen parallelen Schritt
MAX_ZEITUEBERSCHREITUNGEN = 2


def gleich(a, b):
    """JSON-Gleichheit ohne Pythons 1 == 1.0 == True."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(gleich(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(gleich(x, y) for x, y in zip(a, b))
    return a == b


def freier_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _anfrage_daten(schritt):
    kopf = {"Connection": "close"}
    koerper = None
    if "koerper" in schritt:
        k = schritt["koerper"]
        koerper = (k if isinstance(k, str) else json.dumps(k, ensure_ascii=False)).encode("utf-8")
        kopf["Content-Type"] = "application/json"
    return koerper, kopf


def senden(port, schritt, frist, verb=None):
    """Schickt einen Schritt; liefert dict(status, ctype, roh) oder wirft eine Ausnahme.
    `verb` ist optional eine schon aufgebaute Verbindung."""
    koerper, kopf = _anfrage_daten(schritt)
    if verb is None:
        verb = http.client.HTTPConnection("127.0.0.1", port, timeout=frist)
    try:
        verb.request(schritt["methode"], schritt["pfad"], body=koerper, headers=kopf)
        r = verb.getresponse()
        roh = r.read()
        return {"status": r.status, "ctype": r.getheader("Content-Type") or "", "roh": roh}
    finally:
        verb.close()


def verbinden(port, frist, versuche=5):
    """Baut eine TCP-Verbindung auf (ohne Anfrage); wiederholt bei Fehlern im Aufbau,
    denn bis dahin ist nichts gesendet."""
    letzter = None
    for _ in range(versuche):
        verb = http.client.HTTPConnection("127.0.0.1", port, timeout=frist)
        try:
            verb.connect()
            return verb
        except OSError as e:
            letzter = e
            verb.close()
            time.sleep(0.2)
    raise letzter


def bewerten(status, antwort, ist):
    """Vergleicht eine Antwort; liefert (ok, grund, tatsaechlich)."""
    tats = {"status": ist["status"], "content_type": ist["ctype"]}
    try:
        text = ist["roh"].decode("utf-8")
    except UnicodeDecodeError:
        text = None
    wert, json_ok = None, False
    if text is not None and text != "":
        try:
            wert = json.loads(text)
            json_ok = True
        except ValueError:
            pass
    if json_ok:
        tats["antwort"] = wert
    else:
        tats["roh"] = ist["roh"][:500].decode("utf-8", "replace")
    gruende = []
    if ist["status"] != status:
        gruende.append("Status %s statt %s" % (ist["status"], status))
    if status == 204:
        if ist["roh"] != b"":
            gruende.append("204 mit Körper")
    else:
        if not ist["ctype"].lower().startswith("application/json"):
            gruende.append("Content-Type %r" % ist["ctype"])
        if not json_ok:
            gruende.append("Körper ist kein JSON")
        elif not gleich(wert, antwort):
            gruende.append("Körper weicht ab")
    return (not gruende), "; ".join(gruende), tats


class Dienst:
    def __init__(self, repo, tmp):
        self.repo, self.tmp = repo, tmp
        self.port = freier_port()
        self.log = open(os.path.join(tmp, "dienst.log"), "w+b")
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "termine", "--port", str(self.port)],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)

    def warten(self):
        """True, wenn der Port innerhalb der Frist offen ist; sonst Grund als Text."""
        ende = time.monotonic() + START_FRIST
        while time.monotonic() < ende:
            if self.proc.poll() is not None:
                return "Dienst beendet sich vor dem Start (Code %s): %s" % (self.proc.returncode, self.ausgabe())
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return True
            except OSError:
                time.sleep(0.05)
        return "Port %d nach %.0f s nicht offen: %s" % (self.port, START_FRIST, self.ausgabe())

    def lebt(self):
        return self.proc.poll() is None

    def ausgabe(self):
        try:
            self.log.flush()
            self.log.seek(0)
            t = self.log.read().decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            return ""
        return t[-400:] if t else "(keine Ausgabe)"

    def stoppen(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(3)
        self.log.close()


def parallel_schritt(port, schritt):
    n = schritt["parallel"]
    schranke = threading.Barrier(n)
    ergebnisse = [None] * n

    # Erst alle Verbindungen nacheinander aufbauen (der Standard-Rückstau von
    # socketserver ist nur 5), dann alle Anfragen gleichzeitig hinter einer
    # Schranke senden.
    verbindungen = []
    for i in range(n):
        try:
            verbindungen.append(verbinden(port, PARALLEL_FRIST))
        except Exception as e:  # noqa: BLE001
            verbindungen.append(None)
            ergebnisse[i] = e

    def lauf(i):
        if verbindungen[i] is None:
            try:
                schranke.wait(PARALLEL_FRIST)
            except threading.BrokenBarrierError:
                pass
            return
        try:
            schranke.wait(PARALLEL_FRIST)
            ergebnisse[i] = senden(port, schritt, PARALLEL_FRIST, verbindungen[i])
        except Exception as e:  # noqa: BLE001 - alles zählt als Fehlschlag
            ergebnisse[i] = e

    faeden = [threading.Thread(target=lauf, args=(i,), daemon=True) for i in range(n)]
    for f in faeden:
        f.start()
    for f in faeden:
        f.join(PARALLEL_FRIST + 5)
    tats = []
    gewinner = verlierer = 0
    gruende = []
    for e in ergebnisse:
        if e is None or isinstance(e, Exception):
            tats.append({"fehler": repr(e) if e is not None else "keine Antwort"})
            gruende.append("Anfrage ohne Antwort")
            continue
        ok1, _, t1 = bewerten(schritt["status"], schritt["antwort"], e)
        ok2, _, t2 = bewerten(schritt["status_rest"], schritt["antwort_rest"], e)
        if ok1:
            gewinner += 1
            tats.append(t1)
        elif ok2:
            verlierer += 1
            tats.append(t2)
        else:
            tats.append(t1)
    if gewinner != 1 or verlierer != n - 1:
        gruende.append("%d× erwartete %s-Antwort, %d× erwartete %s-Antwort, %d andere (soll 1 / %d / 0)" % (
            gewinner, schritt["status"], verlierer, schritt["status_rest"], n - gewinner - verlierer, n - 1))
    return not gruende, "; ".join(dict.fromkeys(gruende)), tats


def erwartung(schritt):
    e = {"status": schritt["status"], "antwort": schritt["antwort"]}
    if "parallel" in schritt:
        e = {"parallel": schritt["parallel"], "einmal": e,
             "rest": {"status": schritt["status_rest"], "antwort": schritt["antwort_rest"]}}
    return e


def fehleintrag(setname, name, i, s, grund, tats=None):
    return {"set": setname, "sequenz": name, "schritt": i, "methode": s["methode"],
            "pfad": s["pfad"], "punkte": s.get("punkte", 1), "expected": erwartung(s),
            "actual": tats, "grund": grund}


def sequenz(repo, setname, name, schritte):
    """Führt eine Ablaufdatei aus. Liefert (punkte, max, fehlgeschlagen, hinweis)."""
    maximal = sum(s.get("punkte", 1) for s in schritte)
    punkte, fehl, hinweis = 0, [], ""

    def fehlschlag(i, s, grund, tats=None):
        fehl.append(fehleintrag(setname, name, i, s, grund, tats))

    tmp = tempfile.mkdtemp(prefix="termine-check-")
    dienst = None
    try:
        dienst = Dienst(repo, tmp)
        bereit = dienst.warten()
        if bereit is not True:
            hinweis = bereit
            for i, s in enumerate(schritte, 1):
                fehlschlag(i, s, bereit)
            return 0, maximal, fehl, hinweis
        zeitueber = 0
        for i, s in enumerate(schritte, 1):
            if zeitueber >= MAX_ZEITUEBERSCHREITUNGEN:
                fehlschlag(i, s, "übersprungen nach %d Zeitüberschreitungen" % zeitueber)
                continue
            if not dienst.lebt():
                hinweis = hinweis or "Dienst abgestürzt (Code %s): %s" % (dienst.proc.returncode, dienst.ausgabe())
                fehlschlag(i, s, "Dienst läuft nicht mehr")
                continue
            if "parallel" in s:
                ok, grund, tats = parallel_schritt(dienst.port, s)
            else:
                try:
                    ist = senden(dienst.port, s, SCHRITT_FRIST)
                except socket.timeout:
                    zeitueber += 1
                    fehlschlag(i, s, "Zeitüberschreitung (%.0f s)" % SCHRITT_FRIST)
                    continue
                except Exception as e:  # noqa: BLE001
                    fehlschlag(i, s, "keine gültige HTTP-Antwort: %r" % e)
                    continue
                ok, grund, tats = bewerten(s["status"], s["antwort"], ist)
            if ok:
                punkte += s.get("punkte", 1)
            else:
                fehlschlag(i, s, grund, tats)
        if zeitueber:
            hinweis = hinweis or "%d Zeitüberschreitung(en)" % zeitueber
    except Exception as e:  # noqa: BLE001 - der Prüfer selbst darf nicht abbrechen
        hinweis = "Prüferfehler: %r" % e
        erledigt = {f["schritt"] for f in fehl}
        for i, s in enumerate(schritte, 1):
            if i not in erledigt:
                fehlschlag(i, s, hinweis)
        punkte = 0
    finally:
        if dienst is not None:
            dienst.stoppen()
        shutil.rmtree(tmp, ignore_errors=True)
    return punkte, maximal, fehl, hinweis


def prozent(p, m):
    return round(100.0 * p / m, 1) if m else 0.0


def set_laden(verz, tmp):
    """Kopiert die Ablaufdateien eines Sets in ein temporäres Verzeichnis und lädt sie dort."""
    ziel = os.path.join(tmp, os.path.basename(verz))
    shutil.copytree(verz, ziel)
    folgen = []
    for n in sorted(os.listdir(ziel)):
        if n.endswith(".json"):
            with open(os.path.join(ziel, n), encoding="utf-8") as f:
                folgen.append((n[:-5], json.load(f)))
    return folgen


def main():
    ap = argparse.ArgumentParser(description="Prüfer für termine")
    ap.add_argument("--welle", type=int, choices=(1, 2), required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--json", required=True)
    a = ap.parse_args()
    repo = os.path.abspath(a.repo)
    basis = os.path.join(HIER, "welle%d" % a.welle)
    ergebnis = {"welle": a.welle, "repo": repo, "sets": {}, "hinweise": []}
    alle_fehl = []
    gesamt_p = gesamt_m = 0
    tmp = tempfile.mkdtemp(prefix="termine-faelle-")
    try:
        for setname in ("verdeckt", "oeffentlich"):
            folgen = set_laden(os.path.join(basis, setname), tmp)
            sp = sm = 0
            sf, seq_info = [], {}
            for name, schritte in folgen:
                if not os.path.isdir(repo):
                    m = sum(s.get("punkte", 1) for s in schritte)
                    h = "Repository %s fehlt" % repo
                    p, f = 0, [fehleintrag(setname, name, i, s, h) for i, s in enumerate(schritte, 1)]
                else:
                    p, m, f, h = sequenz(repo, setname, name, schritte)
                sp, sm = sp + p, sm + m
                sf += f
                seq_info[name] = {"score": p, "max_score": m}
                if h:
                    seq_info[name]["hinweis"] = h
                    ergebnis["hinweise"].append("%s/%s: %s" % (setname, name, h))
            ergebnis["sets"][setname] = {"score": sp, "max_score": sm, "percent": prozent(sp, sm),
                                         "sequenzen": seq_info, "failed": sf}
            alle_fehl += sf
            gesamt_p, gesamt_m = gesamt_p + sp, gesamt_m + sm
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ergebnis["total"] = {"score": gesamt_p, "max_score": gesamt_m, "percent": prozent(gesamt_p, gesamt_m),
                         "failed": alle_fehl}
    with open(a.json, "w", encoding="utf-8") as f:
        json.dump(ergebnis, f, ensure_ascii=False, indent=2)
        f.write("\n")
    v, o = ergebnis["sets"]["verdeckt"], ergebnis["sets"]["oeffentlich"]
    zusatz = (" | " + ergebnis["hinweise"][0][:160].replace("\n", " ")) if ergebnis["hinweise"] else ""
    print("Welle %d | verdeckt %d/%d | oeffentlich %d/%d | gesamt %d/%d (%.1f %%)%s" % (
        a.welle, v["score"], v["max_score"], o["score"], o["max_score"], gesamt_p, gesamt_m,
        ergebnis["total"]["percent"], zusatz))
    return 0


if __name__ == "__main__":
    sys.exit(main())
