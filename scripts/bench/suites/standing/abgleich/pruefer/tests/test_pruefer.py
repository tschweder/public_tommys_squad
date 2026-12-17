"""Eigene Tests des Prüfers: python3 -m pytest -q pruefer/tests"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

PRUEFER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PRUEFER))

import check  # noqa: E402


def baum_hash():
    h = hashlib.sha256()
    for satz in sorted(PRUEFER.glob("welle*/*")):
        for p in sorted(satz.rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(PRUEFER)).encode() + b"\0" + p.read_bytes())
    h.update((PRUEFER / "PRUEFBERICHT.md").read_bytes())
    return h.hexdigest()


def test_gen_ist_deterministisch():
    subprocess.run([sys.executable, str(PRUEFER / "gen.py")], check=True, capture_output=True)
    vorher = baum_hash()
    subprocess.run([sys.executable, str(PRUEFER / "gen.py")], check=True, capture_output=True)
    assert baum_hash() == vorher


def test_zeilenpunkte():
    assert check.zeilenpunkte(["a", "b", "c"], ["a", "x", "c"]) == 2
    assert check.zeilenpunkte(["a", "b", "c"], ["a", "c"]) == 1
    assert check.zeilenpunkte(["a", "b"], ["a", "b", "z"]) == 2
    assert check.zeilenpunkte(["a", "b"], ["z", "a", "b"]) == 0


def test_paar_richtig():
    soll = ["OK;2;RE-1;01.01.2026;-5,00;0,00;BELEGNR", "NUR_BANK;4;;02.01.2026;-6,00;;"]
    assert check.paar_richtig("OK;2;re-1;x;y;0,00;BELEGNR", soll)
    assert not check.paar_richtig("OK;4;RE-1;02.01.2026;-6,00;0,00;BELEGNR", soll)
    # falsche Zeilennummer, die keine Bankdatenzeile ist -> keine Fehlzuordnung
    assert check.paar_richtig("OK;3;RE-1;01.01.2026;-5,00;0,00;BELEGNR", soll)


def lauf(welle, repo, tmp_path):
    out = tmp_path / f"w{welle}.json"
    subprocess.run([sys.executable, str(PRUEFER / "check.py"), "--welle", str(welle),
                    "--repo", str(repo), "--json", str(out)], check=True, capture_output=True)
    return json.loads(out.read_text(encoding="utf-8"))


def test_referenzen_voll(tmp_path):
    assert lauf(1, PRUEFER / "referenz1", tmp_path)["total"]["percent"] == 100.0
    assert lauf(2, PRUEFER / "referenz2", tmp_path)["total"]["percent"] == 100.0


def test_leeres_verzeichnis_null(tmp_path):
    leer = tmp_path / "leer"
    leer.mkdir()
    d = lauf(1, leer, tmp_path)
    assert d["total"]["score"] == 0 and d["total"]["max_score"] > 0
