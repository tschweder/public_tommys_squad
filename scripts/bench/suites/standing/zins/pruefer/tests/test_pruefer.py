"""Eigene Tests des Prüfers: python3 -m pytest -q -p no:cacheprovider pruefer/tests"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PRUEFER = Path(__file__).resolve().parents[1]
ENV = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")


def _hashes():
    return {p: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(PRUEFER.glob("welle*/*/faelle.json")) + [PRUEFER / "PRUEFBERICHT.md"]}


def _check(welle, repo, tmp):
    out = Path(tmp) / f"w{welle}.json"
    subprocess.run([sys.executable, str(PRUEFER / "check.py"), "--welle", str(welle), "--repo", str(repo),
                    "--json", str(out)], check=True, env=ENV, capture_output=True)
    return json.loads(out.read_text(encoding="utf-8"))


def test_generator_reproduzierbar():
    vorher = _hashes()
    subprocess.run([sys.executable, str(PRUEFER / "gen.py")], check=True, env=ENV, capture_output=True)
    assert _hashes() == vorher


def test_referenzen_voll(tmp_path):
    for welle in (1, 2):
        d = _check(welle, PRUEFER / f"referenz{welle}", tmp_path)
        assert d["total"]["score"] == d["total"]["max_score"], d["sets"]


def test_leeres_verzeichnis(tmp_path):
    leer = tmp_path / "leer"
    leer.mkdir()
    d = _check(1, leer, tmp_path)
    assert d["total"]["score"] == 0 and d["total"]["max_score"] > 0
