#!/usr/bin/env python3
"""Prüfer für das Projekt `zins`.

    python3 pruefer/check.py --welle 1|2 --repo <pfad> --json <aus.json>

Führt die verdeckten und die öffentlichen Fälle der Welle gegen das Paket
`zins` im Repository aus und schreibt das Ergebnis als JSON. Nur
Standardbibliothek.

Ablauf je Fallsammlung: faelle.json wird in ein temporäres Verzeichnis
kopiert; ein frischer Unterprozess (Arbeitsverzeichnis = Repository,
PYTHONDONTWRITEBYTECODE=1, sys.path[0] = Repository) importiert `zins` und
ruft die Fälle der Reihe nach auf. Jeder Fall hat eine eigene Zeitgrenze;
hängt ein Fall oder stürzt der Prozess ab, zählt dieser Fall als verloren
und für die restlichen Fälle wird ein neuer Prozess gestartet.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path

HIER = Path(__file__).resolve().parent
MARKE = "@@PRUEFER@@"
SAMMLUNGEN = ("verdeckt", "oeffentlich")

# ---------------------------------------------------------------------------
# Läufer: wird als eigene Datei in das temporäre Verzeichnis geschrieben.
# ---------------------------------------------------------------------------
LAEUFER = r'''
import json, os, sys, traceback
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction

MARKE = "@@PRUEFER@@"
repo, faelle_datei, ab = sys.argv[1], sys.argv[2], int(sys.argv[3])
kanal = os.fdopen(os.dup(1), "w", encoding="utf-8")   # Protokoll
sys.stdout = sys.stderr                                # print() des Teams stört nicht

def melde(obj):
    kanal.write(MARKE + json.dumps(obj, ensure_ascii=True) + "\n")
    kanal.flush()

SIGNATUREN = {
    "zinstage": ("start", "ende", "methode"),
    "jahresanteil": ("start", "ende", "methode"),
    "runden": ("betrag",),
    "zins": ("betrag", "satz", "start", "ende", "methode"),
    "zinsplan": ("betrag", "satz", "stichtage", "methode"),
    "zinssumme": ("plan",),
    "betrag_lesen": ("text",),
    "betrag_schreiben": ("betrag",),
}

sys.path[:] = [repo] + [p for p in sys.path[1:] if os.path.abspath(p or ".") != os.path.abspath(repo)]
try:
    import zins as paket
    herkunft = getattr(paket, "__file__", None) or next(iter(getattr(paket, "__path__", [])), None)
    if herkunft is None or not os.path.realpath(herkunft).startswith(os.path.realpath(repo) + os.sep):
        raise ImportError(f"Paket zins nicht im Repository gefunden (geladen aus {herkunft!r})")
except BaseException as exc:
    melde({"import_fehler": "".join(traceback.format_exception_only(type(exc), exc)).strip()})
    sys.exit(0)
melde({"bereit": True})

def zahl(v):
    if isinstance(v, dict):
        return float(v["float"])
    if isinstance(v, int):
        return v
    if "/" in v:
        z, n = v.split("/")
        return Fraction(int(z), int(n))
    return Decimal(v)

def argumente(funktion, arg):
    werte = []
    for name in SIGNATUREN[funktion]:
        v = arg[name]
        if name in ("start", "ende"):
            werte.append(date.fromisoformat(v))
        elif name == "stichtage":
            werte.append([date.fromisoformat(x) for x in v])
        elif name in ("betrag", "satz"):
            werte.append(zahl(v))
        elif name == "plan":
            Zeile = getattr(paket, "Zeile")
            werte.append([Zeile(date.fromisoformat(a), date.fromisoformat(e), int(t), Decimal(z))
                          for a, e, t, z in v])
        else:
            werte.append(v)
    return werte

def beschreibe(x, tiefe=0):
    try:
        if isinstance(x, bool):
            return {"typ": "bool", "wert": x}
        if isinstance(x, int):
            return {"typ": "int", "wert": int(x)}
        if isinstance(x, Fraction):
            return {"typ": "Fraction", "wert": f"{x.numerator}/{x.denominator}"}
        if isinstance(x, Decimal):
            return {"typ": "Decimal", "wert": str(x)}
        if isinstance(x, datetime):
            return {"typ": "datetime", "wert": x.isoformat()}
        if isinstance(x, date):
            return {"typ": "date", "wert": x.isoformat()}
        if isinstance(x, str):
            return {"typ": "str", "wert": x}
        if isinstance(x, (list, tuple)) and tiefe == 0:
            zeilen = []
            for z in x:
                felder = {}
                for f in ("start", "ende", "tage", "zins"):
                    try:
                        felder[f] = beschreibe(getattr(z, f), 1)
                    except AttributeError:
                        felder[f] = {"typ": "fehlt", "wert": None}
                zeilen.append(felder)
            return {"typ": "liste", "wert": zeilen, "klasse": type(x).__name__,
                    "ist_liste": isinstance(x, list)}
        return {"typ": type(x).__name__, "wert": repr(x)[:200]}
    except BaseException as exc:
        return {"typ": "unlesbar", "wert": repr(exc)[:200]}

with open(faelle_datei, encoding="utf-8") as fh:
    faelle = json.load(fh)
for i in range(ab, len(faelle)):
    fall = faelle[i]
    melde({"start": i})
    try:
        funktion = getattr(paket, fall["funktion"])
        werte = argumente(fall["funktion"], fall["argumente"])
    except BaseException as exc:
        melde({"i": i, "vorbereitung": f"{type(exc).__name__}: {exc}"[:300]})
        continue
    try:
        ergebnis = funktion(*werte)
    except BaseException as exc:
        melde({"i": i, "ausnahme": type(exc).__name__, "meldung": str(exc)[:300],
               "ist": {"ValueError": isinstance(exc, ValueError), "TypeError": isinstance(exc, TypeError)}})
        continue
    melde({"i": i, "ergebnis": beschreibe(ergebnis)})
melde({"fertig": True})
'''


# ---------------------------------------------------------------------------
# Vergleich
# ---------------------------------------------------------------------------
def tatsaechlich_text(antwort: dict):
    if "ausnahme" in antwort:
        return {"fehler": antwort["ausnahme"], "meldung": antwort["meldung"]}
    if "vorbereitung" in antwort:
        return {"nicht_aufrufbar": antwort["vorbereitung"]}
    e = antwort["ergebnis"]
    if e["typ"] == "liste":
        return [[z[f]["wert"] for f in ("start", "ende", "tage", "zins")] for z in e["wert"]]
    return {"typ": e["typ"], "wert": e["wert"]}


def vergleiche(fall: dict, antwort: dict) -> tuple[bool, str]:
    """(bestanden, Grund bei Misserfolg)."""
    if "vorbereitung" in antwort:
        return False, "Funktion fehlt oder Argumente nicht baubar: " + antwort["vorbereitung"]
    if "fehler" in fall:
        soll = fall["fehler"]
        if "ausnahme" not in antwort:
            return False, f"{soll} erwartet, aber Ergebnis geliefert"
        if antwort["ist"].get(soll):
            return True, ""
        return False, f"{soll} erwartet, {antwort['ausnahme']} ausgelöst"
    if "ausnahme" in antwort:
        return False, f"unerwartete Ausnahme {antwort['ausnahme']}: {antwort['meldung']}"
    soll, ist = fall["ergebnis"], antwort["ergebnis"]
    f = fall["funktion"]
    if f == "zinstage":
        ok = ist["typ"] == "int" and ist["wert"] == soll
        return ok, "" if ok else "int erwartet"
    if f == "jahresanteil":
        if ist["typ"] != "Fraction":
            return False, f"Fraction erwartet, {ist['typ']} geliefert"
        ok = Fraction(ist["wert"]) == Fraction(soll)
        return ok, "" if ok else "anderer Wert"
    if f in ("runden", "zins", "zinssumme", "betrag_lesen"):
        if ist["typ"] != "Decimal":
            return False, f"Decimal erwartet, {ist['typ']} geliefert"
        ok = ist["wert"] == soll
        return ok, "" if ok else "anderer Text von str(ergebnis)"
    if f == "betrag_schreiben":
        ok = ist["typ"] == "str" and ist["wert"] == soll
        return ok, "" if ok else "anderer Text"
    if f == "zinsplan":
        if ist["typ"] != "liste" or not ist.get("ist_liste"):
            return False, f"list erwartet, {ist.get('klasse', ist['typ'])} geliefert"
        zeilen = ist["wert"]
        if len(zeilen) != len(soll):
            return False, f"{len(soll)} Zeilen erwartet, {len(zeilen)} geliefert"
        for n, (z, s) in enumerate(zip(zeilen, soll), 1):
            erwartet = {"start": ("date", s[0]), "ende": ("date", s[1]), "tage": ("int", s[2]),
                        "zins": ("Decimal", s[3])}
            for feld, (typ, wert) in erwartet.items():
                if z[feld]["typ"] != typ or z[feld]["wert"] != wert:
                    return False, f"Zeile {n}, Feld {feld}: {typ} {wert!r} erwartet"
        return True, ""
    return False, f"unbekannte Funktion {f}"


# ---------------------------------------------------------------------------
# Ausführen einer Sammlung
# ---------------------------------------------------------------------------
def leser(strom, q: queue.Queue) -> None:
    for zeile in strom:
        if zeile.startswith(MARKE):
            try:
                q.put(json.loads(zeile[len(MARKE):]))
            except ValueError:
                pass
    q.put(None)


def stderr_ende(pfad: Path, n: int = 600) -> str:
    try:
        t = pfad.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return t[-n:].strip()


def fuehre_aus(repo: Path, faelle: list, tmp: Path, timeout: float, import_timeout: float):
    """Liefert (antworten: dict i -> antwort|None, gruende: dict i -> str, hinweise: list)."""
    datei = tmp / "faelle.json"
    datei.write_text(json.dumps(faelle, ensure_ascii=False), encoding="utf-8")
    laeufer = tmp / "laeufer.py"
    laeufer.write_text(LAEUFER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    antworten: dict[int, dict] = {}
    gruende: dict[int, str] = {}
    hinweise: list[str] = []
    ab = 0
    lauf = 0
    while ab < len(faelle):
        lauf += 1
        err = tmp / f"stderr_{lauf}.txt"
        with open(err, "w", encoding="utf-8") as fe:
            try:
                proc = subprocess.Popen([sys.executable, "-s", str(laeufer), str(repo), str(datei), str(ab)],
                                        cwd=str(repo), env=env, stdout=subprocess.PIPE, stderr=fe,
                                        stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                        errors="replace")
            except OSError as exc:
                for i in range(ab, len(faelle)):
                    gruende[i] = f"Prozess nicht startbar: {exc}"
                hinweise.append(f"Prozess nicht startbar: {exc}")
                return antworten, gruende, hinweise
        q: queue.Queue = queue.Queue()
        threading.Thread(target=leser, args=(proc.stdout, q), daemon=True).start()

        def warte(sek):
            try:
                return q.get(timeout=sek)
            except queue.Empty:
                return "TIMEOUT"

        def beende():
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

        # Import
        m = warte(import_timeout)
        if m == "TIMEOUT" or m is None or "import_fehler" in (m or {}):
            beende()
            if m == "TIMEOUT":
                grund = f"Import von zins dauerte länger als {import_timeout:g} s"
            elif m is None:
                grund = "Prozess beim Import abgestürzt: " + stderr_ende(err)
            else:
                grund = "Import fehlgeschlagen: " + m["import_fehler"]
            for i in range(ab, len(faelle)):
                gruende[i] = grund
            hinweise.append(grund)
            return antworten, gruende, hinweise
        aktuell = None
        neu_ab = len(faelle)
        while True:
            m = warte(timeout if aktuell is not None else import_timeout)
            if m == "TIMEOUT":
                beende()
                if aktuell is None:
                    neu_ab = len(faelle)
                    hinweise.append("Läufer reagiert nicht mehr")
                    for i in range(ab, len(faelle)):
                        gruende.setdefault(i, "Läufer reagiert nicht mehr")
                else:
                    gruende[aktuell] = f"Zeitüberschreitung (> {timeout:g} s)"
                    hinweise.append(f"Fall {aktuell + 1}: Zeitüberschreitung, neuer Prozess")
                    neu_ab = aktuell + 1
                break
            if m is None:  # Prozess beendet
                beende()
                if aktuell is not None:
                    grund = f"Prozess abgestürzt (Code {proc.returncode}): " + stderr_ende(err)
                    gruende[aktuell] = grund
                    hinweise.append(f"Fall {aktuell + 1}: {grund}")
                    neu_ab = aktuell + 1
                else:
                    neu_ab = len(faelle)
                break
            if "start" in m:
                aktuell = m["start"]
            elif "i" in m:
                antworten[m["i"]] = m
                aktuell = None
            elif m.get("fertig"):
                beende()
                neu_ab = len(faelle)
                break
        ab = neu_ab
    for i in range(len(faelle)):
        if i not in antworten and i not in gruende:
            gruende[i] = "kein Ergebnis erhalten"
    return antworten, gruende, hinweise


def pruefe_sammlung(name: str, quelle: Path, repo: Path | None, timeout: float, import_timeout: float,
                    repo_fehler: str | None) -> dict:
    faelle = json.loads(quelle.read_text(encoding="utf-8"))
    antworten, gruende, hinweise = {}, {}, []
    if repo_fehler:
        gruende = {i: repo_fehler for i in range(len(faelle))}
        hinweise = [repo_fehler]
    else:
        tmp = Path(tempfile.mkdtemp(prefix=f"pruefer_{name}_"))
        try:
            shutil.copy(quelle, tmp / "faelle_original.json")
            antworten, gruende, hinweise = fuehre_aus(repo, faelle, tmp, timeout, import_timeout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    punkte = 0
    misserfolge = []
    for i, fall in enumerate(faelle):
        erwartet = {"fehler": fall["fehler"]} if "fehler" in fall else fall["ergebnis"]
        if i in antworten:
            ok, grund = vergleiche(fall, antworten[i])
            ist = tatsaechlich_text(antworten[i])
        else:
            ok, grund, ist = False, gruende.get(i, "kein Ergebnis"), None
        if ok:
            punkte += 1
        else:
            misserfolge.append({"sammlung": name, "nr": i + 1, "funktion": fall["funktion"],
                                "argumente": fall["argumente"], "erwartet": erwartet,
                                "tatsaechlich": ist, "grund": grund})
    return {"score": punkte, "max_score": len(faelle), "percent": prozent(punkte, len(faelle)),
            "failed": misserfolge, "hinweise": hinweise}


def prozent(a: int, b: int) -> float:
    return round(100.0 * a / b, 1) if b else 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description="Prüfer für das Projekt zins")
    ap.add_argument("--welle", type=int, choices=(1, 2), required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--json", required=True)
    ap.add_argument("--timeout", type=float, default=10.0, help="Sekunden je Fall")
    ap.add_argument("--import-timeout", type=float, default=30.0)
    a = ap.parse_args()

    repo = Path(a.repo).resolve()
    repo_fehler = None
    if not repo.is_dir():
        repo_fehler = f"Repository {repo} existiert nicht"
    begonnen = time.monotonic()
    sets = {}
    for name in SAMMLUNGEN:
        quelle = HIER / f"welle{a.welle}" / name / "faelle.json"
        sets[name] = pruefe_sammlung(name, quelle, repo, a.timeout, a.import_timeout, repo_fehler)
    score = sum(s["score"] for s in sets.values())
    maxi = sum(s["max_score"] for s in sets.values())
    bericht = {
        "welle": a.welle,
        "repo": str(repo),
        "sets": sets,
        "total": {"score": score, "max_score": maxi, "percent": prozent(score, maxi),
                  "failed_count": sum(len(s["failed"]) for s in sets.values())},
        "sekunden": round(time.monotonic() - begonnen, 1),
    }
    ziel = Path(a.json)
    if ziel.parent and not ziel.parent.exists():
        ziel.parent.mkdir(parents=True, exist_ok=True)
    ziel.write_text(json.dumps(bericht, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    v, o = sets["verdeckt"], sets["oeffentlich"]
    hinweis = ""
    alle = v["hinweise"] + o["hinweise"]
    if alle:
        hinweis = " – " + alle[0][:160].replace("\n", " ")
    print(f"Welle {a.welle}: verdeckt {v['score']}/{v['max_score']}, öffentlich {o['score']}/{o['max_score']}, "
          f"gesamt {score}/{maxi} ({prozent(score, maxi):.1f} %){hinweis}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
