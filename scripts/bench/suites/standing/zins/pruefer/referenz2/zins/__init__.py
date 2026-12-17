"""zins – Referenzimplementierung des Prüfers, Vertrag Fassung 2.

Geschrieben allein aus docs/welle2/VERTRAG.md. Exakt mit Fraction gerechnet,
Decimal-Ergebnisse werden über Tupel gebaut (unabhängig vom Decimal-Kontext).
"""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import NamedTuple

__all__ = ["Zeile", "zinstage", "jahresanteil", "runden", "zins", "zinsplan",
           "zinssumme", "betrag_lesen", "betrag_schreiben"]

_METHODEN = ("30/360", "ACT/360", "ACT/365", "ACT/ACT")


class Zeile(NamedTuple):
    start: date
    ende: date
    tage: int
    zins: Decimal


# ---------------------------------------------------------------- Eingaben
def _zahl(wert) -> Fraction:
    """Betrag/Satz -> Fraction; float -> TypeError."""
    if isinstance(wert, float):
        raise TypeError("float ist als Betrag oder Satz nicht erlaubt")
    if isinstance(wert, bool):
        raise TypeError("bool ist kein Betrag")
    if isinstance(wert, int):
        return Fraction(wert)
    if isinstance(wert, Decimal):
        if not wert.is_finite():
            raise ValueError("Betrag muss endlich sein")
        return Fraction(wert)
    raise TypeError(f"kein Decimal: {type(wert).__name__}")


def _methode(methode) -> str:
    if not isinstance(methode, str) or methode not in _METHODEN:
        raise ValueError(f"unbekannte Methode: {methode!r}")
    return methode


def _zeitraum(start, ende) -> None:
    if not isinstance(start, date) or not isinstance(ende, date):
        raise TypeError("start und ende müssen datetime.date sein")
    if ende < start:
        raise ValueError("ende liegt vor start")


# ---------------------------------------------------------------- Methoden
def _februar_ende(d: date) -> bool:
    return d.month == 2 and d.day == calendar.monthrange(d.year, 2)[1]


def _tage_30_360(start: date, ende: date) -> int:
    # Fassung 2: 31. und letzter Februartag zählen als 30.
    t1 = 30 if (start.day == 31 or _februar_ende(start)) else start.day
    t2 = 30 if (ende.day == 31 or _februar_ende(ende)) else ende.day
    return 360 * (ende.year - start.year) + 30 * (ende.month - start.month) + (t2 - t1)


def zinstage(start, ende, methode) -> int:
    _methode(methode)
    _zeitraum(start, ende)
    if methode == "30/360":
        return _tage_30_360(start, ende)
    return (ende - start).days


def _act_act(start: date, ende: date) -> Fraction:
    anteil = Fraction(0)
    links = start  # exklusiv
    while links < ende:
        jahr = (links + timedelta(days=1)).year
        rechts = min(ende, date(jahr, 12, 31))  # inklusiv
        anteil += Fraction((rechts - links).days, 366 if calendar.isleap(jahr) else 365)
        links = rechts
    return anteil


def jahresanteil(start, ende, methode) -> Fraction:
    tage = zinstage(start, ende, methode)
    if methode == "ACT/365":
        return Fraction(tage, 365)
    if methode == "ACT/ACT":
        return _act_act(start, ende)
    return Fraction(tage, 360)


# ---------------------------------------------------------------- Runden
def _als_decimal(cent: int) -> Decimal:
    """Ganze Cent -> Decimal mit Exponent -2, ohne Kontext-Rundung."""
    vorzeichen = 1 if cent < 0 else 0
    ziffern = tuple(int(z) for z in str(abs(cent)))
    return Decimal((vorzeichen, ziffern, -2))


def _cent(wert) -> int:
    if isinstance(wert, Fraction):
        q = wert
    else:
        q = _zahl(wert)
    n = abs(q) * 100
    ganz, rest = divmod(n.numerator, n.denominator)
    if 2 * rest >= n.denominator:
        ganz += 1
    return -ganz if q < 0 else ganz


def runden(betrag) -> Decimal:
    return _als_decimal(_cent(betrag))


# ---------------------------------------------------------------- Zins
def _roh(b: Fraction, s: Fraction, start, ende, methode) -> Fraction:
    return b * s / 100 * jahresanteil(start, ende, methode)


def zins(betrag, satz, start, ende, methode) -> Decimal:
    b = _zahl(betrag)
    s = _zahl(satz)
    if b < 0:
        raise ValueError("betrag muss >= 0 sein")
    return runden(_roh(b, s, start, ende, methode))


def _perioden(stichtage) -> list[tuple[date, date]]:
    tage = list(stichtage)
    if len(tage) < 2:
        raise ValueError("mindestens zwei Stichtage")
    for d in tage:
        if not isinstance(d, date):
            raise TypeError("Stichtage müssen datetime.date sein")
    paare = list(zip(tage, tage[1:]))
    for a, e in paare:
        if not a < e:
            raise ValueError("Stichtage nicht streng aufsteigend")
    return paare


def zinsplan(betrag, satz, stichtage, methode) -> list[Zeile]:
    _zahl(betrag)
    _zahl(satz)
    _methode(methode)
    b = _zahl(betrag)
    s = _zahl(satz)
    if b < 0:
        raise ValueError("betrag muss >= 0 sein")
    # Fassung 2: nur am Ende gerundet – Differenz der gerundeten Kumulierten.
    zeilen = []
    kumuliert = Fraction(0)
    vorher = 0  # runden(K(i-1)) in Cent
    for a, e in _perioden(stichtage):
        kumuliert += _roh(b, s, a, e, methode)
        jetzt = _cent(kumuliert)
        zeilen.append(Zeile(a, e, zinstage(a, e, methode), _als_decimal(jetzt - vorher)))
        vorher = jetzt
    return zeilen


def zinssumme(plan) -> Decimal:
    gesamt = 0
    for zeile in plan:
        gesamt += _cent(zeile.zins)
    return _als_decimal(gesamt)


# ---------------------------------------------------------------- Text
_BETRAG = re.compile(
    r"(?P<vz>[+-]?)(?P<ganz>[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)(?:,(?P<nach>[0-9]{1,2}))?")


def betrag_lesen(text) -> Decimal:
    if not isinstance(text, str):
        raise TypeError("text muss str sein")
    s = text.strip(" ")
    if s.endswith("€"):
        s = s[:-1]
        if s.endswith(" "):
            s = s[:-1]
    m = _BETRAG.fullmatch(s)
    if m is None:
        raise ValueError(f"kein Betrag: {text!r}")
    ganz = m["ganz"].replace(".", "")
    nach = (m["nach"] or "").ljust(2, "0")
    return Decimal(f"{m['vz']}{ganz}.{nach}")


def betrag_schreiben(betrag) -> str:
    cent = _cent(betrag)
    euro, rest = divmod(abs(cent), 100)
    text = f"{euro:,}".replace(",", ".") + f",{rest:02d}"
    if cent < 0:
        text = "-" + text
    return text + "\u00a0€"
