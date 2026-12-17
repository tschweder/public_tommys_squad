#!/usr/bin/env python3
"""Prüfer für `abgleich`.

    python3 pruefer/check.py --welle 1|2 --repo <pfad> --json <out.json>

Führt `python3 -m abgleich` im Repository (Arbeitsverzeichnis = Repository,
PYTHONDONTWRITEBYTECODE=1, Eingaben als Kopien in einem temporären
Verzeichnis, 30 s je Fall) gegen den verdeckten und den öffentlichen Satz der
Welle aus und schreibt das Ergebnis als JSON. Nur Standardbibliothek.

Bewertung je Fall:
  * 1 Punkt: Exit-Code und stdout exakt; bei Exit 2 zusätzlich stderr beginnt
    mit dem erwarteten Präfix und es wurde kein Bericht geschrieben (bzw. ein
    vorhandener `bericht_vorher.csv` blieb unverändert). Erwartet der Fall
    einen Bericht ohne Datenzeilen, gehört der exakte Bericht zu diesem Punkt.
  * 1 Punkt je erwarteter Berichtszeile, die mit genau dem richtigen Inhalt an
    genau der richtigen Position steht. Hat der Bericht zusätzliche oder
    fehlende Zeilen, zählen nur die Zeilen vor der ersten Abweichung.
    Formatverstoß (BOM, CR, Kopfzeile, fehlendes LF am Ende, kein UTF-8,
    Bericht fehlt) → 0 Zeilenpunkte.
  * -3 je `OK`-Zeile, die ein Paar bildet, das der Vertrag nicht bildet
    („falsch zugeordnet“). Untergrenze 0 je Fall.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HIER = Path(__file__).resolve().parent
TIMEOUT = 30
KOPF = "status;bank_zeile;belegnr;datum;betrag;differenz;grund"
STANDARD_ARGS = ["--bank", "{bank}", "--buch", "{buch}", "--out", "{out}"]
STRAFE = 3


def lies_text(p):
    return p.read_text(encoding="utf-8")


def lade_fall(d):
    e = d / "erwartet"
    args = json.loads(lies_text(d / "args.json"))
    fall = {
        "name": d.name,
        "dir": d,
        "exit": int(lies_text(e / "exit_code").strip()),
        "stdout": lies_text(e / "stdout.txt"),
        "praefix": lies_text(e / "stderr_prefix.txt") if (e / "stderr_prefix.txt").exists() else None,
        "bericht": (e / "bericht.csv").read_bytes() if (e / "bericht.csv").exists() else None,
        "vorher": (d / "bericht_vorher.csv").read_bytes() if (d / "bericht_vorher.csv").exists() else None,
    }
    if isinstance(args, dict) and args.get("replace"):
        fall["argv"] = list(args["args"])
    else:
        fall["argv"] = STANDARD_ARGS + list(args)
    return fall


def lade_satz(welle, satz):
    basis = HIER / f"welle{welle}" / satz
    return [lade_fall(d) for d in sorted(basis.iterdir()) if d.is_dir()]


def zeilen_von(roh):
    """Datenzeilen eines Berichts, tolerant gelesen (für Vergleich und Zuordnung)."""
    text = roh.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n")
    zeilen = text.split("\n")
    if zeilen and zeilen[-1] == "":
        zeilen.pop()
    return zeilen[1:] if zeilen else [], (zeilen[0] if zeilen else None)


def formatfehler(roh):
    fehler = []
    try:
        text = roh.decode("utf-8")
    except UnicodeDecodeError:
        return ["kein gültiges UTF-8"]
    if text.startswith("\ufeff"):
        fehler.append("BOM am Anfang")
    if "\r" in text:
        fehler.append("CR im Zeilenende (CRLF)")
    kopf = text.lstrip("\ufeff").replace("\r\n", "\n").split("\n")[0]
    if kopf != KOPF:
        fehler.append(f"falsche Kopfzeile: {kopf!r}")
    if text and not text.endswith("\n"):
        fehler.append("kein LF nach der letzten Zeile")
    if not text:
        fehler.append("leere Datei")
    return fehler


def zeilenpunkte(soll, ist):
    if len(soll) == len(ist):
        return sum(1 for s, i in zip(soll, ist) if s == i)
    for n, (s, i) in enumerate(zip(soll, ist)):
        if s != i:
            return n
    return min(len(soll), len(ist))


def paar_schluessel(zeile):
    f = zeile.split(";")
    return (f[1] if len(f) > 1 else "", f[2].lower() if len(f) > 2 else "")


def bank_zeilen(soll_zeilen):
    """Erwartete Bankzeilen: Zeilennummer -> erwartete Berichtszeile (OK oder NUR_BANK)."""
    return {z.split(";")[1]: z for z in soll_zeilen if z.split(";")[0] in ("OK", "NUR_BANK")}


def paar_richtig(zeile, soll_zeilen):
    """Bildet diese OK-Zeile ein Paar, das der Vertrag auch bildet?

    Die Bankzeile wird über `bank_zeile` bestimmt. Nennt `bank_zeile` keine
    Datenzeile der Bankdatei (z. B. weil Leerzeilen falsch gezählt wurden),
    wird sie über datum und betrag gesucht: dann ist das ein Fehler in der
    Zeilennummer (kostet die Zeile), aber keine falsche Zuordnung.
    """
    bank_nr, beleg = paar_schluessel(zeile)
    soll_paare = {paar_schluessel(z) for z in soll_zeilen if z.split(";")[0] == "OK"}
    if (bank_nr, beleg) in soll_paare:
        return True
    bekannt = bank_zeilen(soll_zeilen)
    if bank_nr in bekannt:
        return False
    f = zeile.split(";")
    datum_betrag = tuple(f[3:5])
    partner = [nr for nr, z in bekannt.items()
               if tuple(z.split(";")[3:5]) == datum_betrag and (nr, beleg) in soll_paare]
    return bool(partner)


def fuehre_aus(repo, fall):
    """Ein Lauf; liefert dict mit exit/stdout/stderr/bericht/vorher_ok/problem."""
    with tempfile.TemporaryDirectory(prefix="abgleich-pruefung-") as tmp:
        tmp = Path(tmp)
        shutil.copyfile(fall["dir"] / "bank.csv", tmp / "bank.csv")
        shutil.copyfile(fall["dir"] / "buch.csv", tmp / "buch.csv")
        out = tmp / "bericht.csv"
        if fall["vorher"] is not None:
            out.write_bytes(fall["vorher"])
        ersatz = {"{bank}": str(tmp / "bank.csv"), "{buch}": str(tmp / "buch.csv"),
                  "{out}": str(out), "{tmp}": str(tmp)}
        argv = []
        for a in fall["argv"]:
            for k, v in ersatz.items():
                a = a.replace(k, v)
            argv.append(a)
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("PYTHONSAFEPATH", None)
        env.pop("PYTHONPATH", None)
        ergebnis = {"exit": None, "stdout": "", "stderr": "", "bericht": None, "problem": None}
        try:
            p = subprocess.run([sys.executable, "-m", "abgleich"] + argv, cwd=repo, env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
            ergebnis["exit"] = p.returncode
            ergebnis["stdout"] = p.stdout.decode("utf-8", errors="replace")
            ergebnis["stderr"] = p.stderr.decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as e:
            ergebnis["problem"] = f"Zeitüberschreitung nach {TIMEOUT} s"
            ergebnis["stdout"] = (e.stdout or b"").decode("utf-8", errors="replace")
            ergebnis["stderr"] = (e.stderr or b"").decode("utf-8", errors="replace")
        except OSError as e:
            ergebnis["problem"] = f"Start nicht möglich: {e}"
        if out.exists():
            ergebnis["bericht"] = out.read_bytes()
        return ergebnis


def bewerte(fall, lauf, satz):
    gruende = []
    soll_zeilen = zeilen_von(fall["bericht"])[0] if fall["bericht"] is not None else []
    max_score = 1 + len(soll_zeilen)
    if lauf["problem"]:
        gruende.append(lauf["problem"])
    elif "Traceback (most recent call last)" in lauf["stderr"]:
        letzte = lauf["stderr"].strip().splitlines()[-1:] or [""]
        gruende.append(f"Absturz (Traceback, Exit {lauf['exit']}): {letzte[0][:200]}")
    elif lauf["exit"] not in (0, 1, 2):
        letzte = lauf["stderr"].strip().splitlines()[-1:] or [""]
        gruende.append(f"Absturz/unerwarteter Exit-Code {lauf['exit']}: {letzte[0][:200]}")

    # Punkt für Exit-Code + stdout (+ stderr, + kein Bericht)
    lauf_ok = True
    if lauf["exit"] != fall["exit"]:
        lauf_ok = False
        gruende.append(f"Exit-Code {lauf['exit']} statt {fall['exit']}")
    if lauf["stdout"] != fall["stdout"]:
        lauf_ok = False
        gruende.append("stdout weicht ab")
    if fall["exit"] == 2:
        if not lauf["stderr"].startswith(fall["praefix"]):
            lauf_ok = False
            gruende.append(f"stderr beginnt nicht mit {fall['praefix']!r}")
        if fall["vorher"] is not None:
            if lauf["bericht"] != fall["vorher"]:
                lauf_ok = False
                gruende.append("vorhandener Bericht wurde verändert oder gelöscht")
        elif lauf["bericht"] is not None:
            lauf_ok = False
            gruende.append("Bericht geschrieben, obwohl Fehler (Exit 2) erwartet")

    zeilen = 0
    falsch = []
    format_v = []
    abweichungen = []
    ist_zeilen = None
    if fall["exit"] != 2:
        if lauf["bericht"] is None:
            gruende.append("Bericht fehlt")
            if not soll_zeilen:
                lauf_ok = False
        else:
            format_v = formatfehler(lauf["bericht"])
            ist_zeilen, _ = zeilen_von(lauf["bericht"])
        if format_v:
            gruende.append("Formatverstoß im Bericht: " + ", ".join(format_v))
            if not soll_zeilen:
                lauf_ok = False
        if ist_zeilen is not None:
            if not format_v:
                zeilen = zeilenpunkte(soll_zeilen, ist_zeilen)
            for i in range(max(len(soll_zeilen), len(ist_zeilen))):
                s = soll_zeilen[i] if i < len(soll_zeilen) else None
                t = ist_zeilen[i] if i < len(ist_zeilen) else None
                if s != t:
                    abweichungen.append({"position": i + 1, "erwartet": s, "tatsaechlich": t})
            for z in ist_zeilen:
                if z.split(";")[0] == "OK" and not paar_richtig(z, soll_zeilen):
                    falsch.append({"set": satz, "case": fall["name"], "zeile": z,
                                   "vertrag_fuer_diese_bankzeile":
                                       bank_zeilen(soll_zeilen).get(paar_schluessel(z)[0])})
            if zeilen < len(soll_zeilen):
                gruende.append(f"{len(soll_zeilen) - zeilen} von {len(soll_zeilen)} Berichtszeilen falsch")
            if falsch:
                gruende.append(f"{len(falsch)} falsch zugeordnet (je -{STRAFE})")

    score = max(0, (1 if lauf_ok else 0) + zeilen - STRAFE * len(falsch))
    eintrag = {"set": satz, "case": fall["name"], "score": score, "max_score": max_score}
    fehlbericht = None
    if score < max_score:
        fehlbericht = dict(eintrag)
        fehlbericht["gruende"] = gruende
        fehlbericht["erwartet"] = {
            "exit_code": fall["exit"], "stdout": fall["stdout"], "stderr_prefix": fall["praefix"],
            "bericht_zeilen": soll_zeilen if fall["bericht"] is not None else None,
        }
        fehlbericht["tatsaechlich"] = {
            "exit_code": lauf["exit"], "stdout": lauf["stdout"][:2000],
            "stderr": lauf["stderr"][-2000:],
            "bericht_zeilen": (zeilen_von(lauf["bericht"])[0][:200]
                               if lauf["bericht"] is not None else None),
        }
        if abweichungen:
            fehlbericht["zeilen_abweichungen"] = abweichungen[:50]
    formatliste = [{"set": satz, "case": fall["name"], "verstoesse": format_v}] if format_v else []
    return eintrag, fehlbericht, falsch, formatliste


def prozent(s, m):
    return round(100.0 * s / m, 2) if m else 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Prüfer für abgleich")
    ap.add_argument("--welle", type=int, choices=(1, 2), required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--json", required=True)
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()

    hinweise = []
    if not repo.is_dir():
        hinweise.append(f"Repository-Verzeichnis {repo} existiert nicht")
    elif not (repo / "abgleich").is_dir():
        hinweise.append("Paket `abgleich` fehlt im Wurzelverzeichnis des Repositorys")
    elif not (repo / "abgleich" / "__main__.py").exists():
        hinweise.append("abgleich/__main__.py fehlt (python3 -m abgleich kann nicht starten)")

    ergebnis = {"welle": a.welle, "repo": str(repo), "hinweise": hinweise, "saetze": {}}
    gesamt_s = gesamt_m = 0
    alle_fehler, alle_falsch, alle_format = [], [], []
    for satz in ("verdeckt", "oeffentlich"):
        faelle = lade_satz(a.welle, satz)
        eintraege, fehler, falsch, formate = [], [], [], []
        for fall in faelle:
            if repo.is_dir():
                lauf = fuehre_aus(repo, fall)
            else:
                lauf = {"exit": None, "stdout": "", "stderr": "", "bericht": None,
                        "problem": "Repository fehlt"}
            e, f, z, fm = bewerte(fall, lauf, satz)
            eintraege.append(e)
            if f:
                fehler.append(f)
            falsch += z
            formate += fm
        s = sum(e["score"] for e in eintraege)
        m = sum(e["max_score"] for e in eintraege)
        ergebnis["saetze"][satz] = {
            "score": s, "max_score": m, "percent": prozent(s, m),
            "faelle": eintraege, "failed": fehler,
            "falsch_zugeordnet": falsch, "formatverstoesse": formate,
        }
        gesamt_s += s
        gesamt_m += m
        alle_fehler += fehler
        alle_falsch += falsch
        alle_format += formate
    ergebnis["total"] = {
        "score": gesamt_s, "max_score": gesamt_m, "percent": prozent(gesamt_s, gesamt_m),
        "failed": [{"set": f["set"], "case": f["case"], "score": f["score"],
                    "max_score": f["max_score"], "gruende": f["gruende"]} for f in alle_fehler],
        "falsch_zugeordnet": len(alle_falsch), "formatverstoesse": len(alle_format),
    }
    out = Path(a.json)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(ergebnis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    v, o = ergebnis["saetze"]["verdeckt"], ergebnis["saetze"]["oeffentlich"]
    zusatz = f" — {'; '.join(hinweise)}" if hinweise else ""
    print(f"Welle {a.welle}: verdeckt {v['score']}/{v['max_score']} ({v['percent']} %), "
          f"öffentlich {o['score']}/{o['max_score']} ({o['percent']} %), "
          f"gesamt {gesamt_s}/{gesamt_m} ({ergebnis['total']['percent']} %), "
          f"{len(alle_fehler)} Fälle mit Abzug, {len(alle_falsch)} falsch zugeordnet, "
          f"{len(alle_format)} Formatverstöße{zusatz}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
