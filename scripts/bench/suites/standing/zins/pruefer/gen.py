#!/usr/bin/env python3
"""Generator der Prüffälle für das Projekt `zins` (Wellen 1 und 2).

Alle Fälle stehen hier als strukturierte Daten. Die erwarteten Ergebnisse
werden aus den Regeln des Vertrags berechnet (Fassung 1 für Welle 1,
Fassung 2 für Welle 2) – mit einem eigenen, absichtlich einfachen Modell
(Tag-für-Tag-Zählung, exakte Brüche), nie durch Aufruf einer
Implementierung. Keine Zufallszahlen, keine Uhr: `python3 pruefer/gen.py`
erzeugt alle Dateien byteweise gleich.

Geschrieben werden:
  pruefer/welle{1,2}/{oeffentlich,verdeckt}/faelle.json
  die Falltabellen in pruefer/PRUEFBERICHT.md (zwischen den Markern
  <!-- TABELLE:... --> ... <!-- /TABELLE:... -->), falls die Datei existiert.
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

HIER = Path(__file__).resolve().parent

# Reihenfolge der Parameter laut Vertrag (Signaturen in 2.1–6.2).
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

NBSP = " "


class Mehrdeutig(Exception):
    """Das Modell ist in einen Bereich geraten, den der Vertrag offen lässt."""


# =====================================================================
# Modell – gemeinsamer Teil (in Fassung 1 und 2 wortgleich)
# =====================================================================
METHODEN = ("30/360", "ACT/360", "ACT/365", "ACT/ACT")


def schaltjahr(j: int) -> bool:
    return j % 4 == 0 and (j % 100 != 0 or j % 400 == 0)


def pruefe_methode(m) -> None:
    if m not in METHODEN:                       # §2: jeder andere Text
        raise ValueError("Methode")


def pruefe_zeitraum(s: date, e: date) -> None:
    if e < s:                                   # §2
        raise ValueError("ende < start")


def als_bruch(x) -> Fraction:
    """§1: float -> TypeError; int wie Decimal(int); Decimal exakt."""
    if isinstance(x, float):
        raise TypeError("float")
    if isinstance(x, Fraction):
        return x
    if isinstance(x, (int, Decimal)):
        return Fraction(x)
    raise AssertionError(f"Modell: unerwarteter Typ {type(x)}")


def tage_gezaehlt(s: date, e: date):
    """Die Tage d mit s < d <= e, einzeln (Regel „start zählt nicht, ende zählt“)."""
    d = s + timedelta(days=1)
    while d <= e:
        yield d
        d += timedelta(days=1)


def act_act(s: date, e: date) -> Fraction:
    """§2.2 ACT/ACT: Tag für Tag dem Kalenderjahr zuordnen."""
    je_jahr: dict[int, int] = {}
    for d in tage_gezaehlt(s, e):
        je_jahr[d.year] = je_jahr.get(d.year, 0) + 1
    return sum((Fraction(n, 366 if schaltjahr(j) else 365) for j, n in je_jahr.items()),
               Fraction(0))


def cent_runden(q: Fraction) -> int:
    """§3: kaufmännisch, Hälfte von der Null weg; Ergebnis in ganzen Cent."""
    c = math.floor(abs(q) * 100 + Fraction(1, 2))
    return -c if q < 0 else c


def cent_text(c: int, *, negativ_null_erlaubt: bool = False) -> str:
    return f"{'-' if c < 0 else ''}{abs(c) // 100}.{abs(c) % 100:02d}"


def runden(x) -> str:
    q = als_bruch(x)
    c = cent_runden(q)
    if c == 0 and q < 0:
        # Vorzeichen einer gerundeten Null ist für runden() nicht geregelt.
        raise Mehrdeutig("runden: negative Zahl rundet auf 0")
    return cent_text(c)


def betrag_lesen(text: str) -> str:
    """§6.1 als handgeschriebener Zustandsautomat (keine regulären Ausdrücke)."""
    s = text
    while s.startswith(" "):
        s = s[1:]
    while s.endswith(" "):
        s = s[:-1]
    if s.endswith("€"):
        s = s[:-1]
        if s.endswith(" "):
            s = s[:-1]
        if s.endswith(" "):
            raise Mehrdeutig("mehrere Leerzeichen vor €")
    vz = ""
    if s[:1] in ("+", "-"):
        vz, s = s[0], s[1:]
    if "," in s:
        ganz, nach = s.split(",", 1)
        if not (1 <= len(nach) <= 2 and all(c in "0123456789" for c in nach)):
            raise ValueError("Nachkommastellen")
    else:
        ganz, nach = s, ""
    gruppen = ganz.split(".")
    if not all(c in "0123456789" for g in gruppen for c in g):
        raise ValueError("Zeichen")
    if len(gruppen) == 1:
        if len(ganz) == 0:
            raise ValueError("keine Ziffern")
    else:
        if not 1 <= len(gruppen[0]) <= 3 or any(len(g) != 3 for g in gruppen[1:]):
            raise ValueError("Tausendergruppen")
    ziffern = "".join(gruppen)
    if len(ziffern) > 1 and ziffern[0] == "0":
        raise Mehrdeutig("führende Null")
    wert = int(ziffern) * 100 + int((nach + "00")[:2])
    if wert == 0 and vz == "-":
        raise Mehrdeutig("-0")
    return cent_text(-wert if vz == "-" else wert)


def betrag_schreiben(x) -> str:
    """§6.2: gerundet nach §3, gerundete Null ohne Vorzeichen."""
    c = cent_runden(als_bruch(x))
    euro, cent = divmod(abs(c), 100)
    gruppen = []
    while True:
        euro, rest = divmod(euro, 1000)
        gruppen.append(rest)
        if euro == 0:
            break
    ganz = str(gruppen[-1]) + "".join(f".{g:03d}" for g in reversed(gruppen[:-1]))
    return f"{'-' if c < 0 else ''}{ganz},{cent:02d}{NBSP}€"


def zinssumme(plan) -> str:
    cent = 0
    for _s, _e, _t, z in plan:
        q = Fraction(Decimal(z))
        assert q.denominator in (1, 2, 4, 5, 10, 20, 25, 50, 100)
        cent += int(q * 100)
    if cent == 0 and any(Fraction(Decimal(z)) < 0 for *_x, z in plan):
        raise Mehrdeutig("Summe Null aus negativen Zeilen")
    return cent_text(cent)


# =====================================================================
# Modell – versionsabhängiger Teil
# =====================================================================
def februar_ende(d: date) -> bool:
    return d.month == 2 and (d + timedelta(days=1)).month == 3


def tage_30_360(s: date, e: date, fassung: int) -> int:
    t1, t2 = s.day, e.day
    if t1 == 31 or (fassung == 2 and februar_ende(s)):
        t1 = 30
    if t2 == 31 or (fassung == 2 and februar_ende(e)):
        t2 = 30
    return 360 * (e.year - s.year) + 30 * (e.month - s.month) + (t2 - t1)


def zinstage(s: date, e: date, m: str, fassung: int) -> int:
    pruefe_methode(m)
    pruefe_zeitraum(s, e)
    if m == "30/360":
        return tage_30_360(s, e, fassung)
    return len(list(tage_gezaehlt(s, e)))


def jahresanteil(s: date, e: date, m: str, fassung: int) -> Fraction:
    t = zinstage(s, e, m, fassung)
    if m == "ACT/ACT":
        return act_act(s, e)
    return Fraction(t, 365 if m == "ACT/365" else 360)


def zins_roh(betrag, satz, s, e, m, fassung) -> Fraction:
    b, p = als_bruch(betrag), als_bruch(satz)
    if b < 0:
        raise ValueError("betrag < 0")
    return b * p / 100 * jahresanteil(s, e, m, fassung)


def zins(betrag, satz, s, e, m, fassung) -> str:
    roh = zins_roh(betrag, satz, s, e, m, fassung)
    if roh == 0 and als_bruch(satz) < 0:
        raise Mehrdeutig("Null aus negativem Satz (Vorzeichen der Null)")
    return runden(roh)


def zinsplan(betrag, satz, stichtage, m, fassung) -> list:
    als_bruch(betrag)
    als_bruch(satz)
    if als_bruch(betrag) < 0:
        raise Mehrdeutig("zinsplan mit betrag < 0 (Fassung 2 schweigt)")
    pruefe_methode(m)
    if len(stichtage) < 2:
        raise ValueError("weniger als zwei Stichtage")
    for a, b in zip(stichtage, stichtage[1:]):
        if not a < b:
            raise ValueError("nicht streng aufsteigend")
    zeilen = []
    kumuliert = Fraction(0)
    for a, e in zip(stichtage, stichtage[1:]):
        t = zinstage(a, e, m, fassung)
        if fassung == 1:                     # §5 Fassung 1: je Periode gerundet
            z = zins(betrag, satz, a, e, m, 1)
        else:                                # §5 Fassung 2: Differenz der Kumulierten
            vorher = cent_runden(kumuliert)
            kumuliert += zins_roh(betrag, satz, a, e, m, 2)
            jetzt = cent_runden(kumuliert)
            if jetzt == 0 and kumuliert < 0:
                raise Mehrdeutig("kumulierte Summe rundet negativ auf 0")
            z = cent_text(jetzt - vorher)
        zeilen.append([a.isoformat(), e.isoformat(), t, z])
    return zeilen


# =====================================================================
# Fall-Argumente (JSON-Form) -> Modell-Argumente, Erwartung berechnen
# =====================================================================
def zahl_arg(v):
    if isinstance(v, dict):
        (k, w), = v.items()
        assert k == "float"
        return float(w)
    if isinstance(v, int):
        return v
    if "/" in v:
        z, n = v.split("/")
        return Fraction(int(z), int(n))
    return Decimal(v)


def modell_argumente(funktion: str, arg: dict) -> list:
    werte = []
    for name in SIGNATUREN[funktion]:
        v = arg[name]
        if name in ("start", "ende"):
            werte.append(date.fromisoformat(v))
        elif name == "stichtage":
            werte.append([date.fromisoformat(x) for x in v])
        elif name in ("betrag", "satz"):
            werte.append(zahl_arg(v))
        else:  # methode, text, plan
            werte.append(v)
    return werte


def bruch_text(q: Fraction) -> str:
    return f"{q.numerator}/{q.denominator}"


def berechne(funktion: str, arg: dict, fassung: int) -> dict:
    """Erwartung als {"ergebnis": ...} oder {"fehler": ...}."""
    a = modell_argumente(funktion, arg)
    try:
        if funktion == "zinstage":
            r = zinstage(*a, fassung)
        elif funktion == "jahresanteil":
            r = bruch_text(jahresanteil(*a, fassung))
        elif funktion == "runden":
            r = runden(*a)
        elif funktion == "zins":
            r = zins(*a, fassung)
        elif funktion == "zinsplan":
            r = zinsplan(*a, fassung)
        elif funktion == "zinssumme":
            r = zinssumme(*a)
        elif funktion == "betrag_lesen":
            r = betrag_lesen(*a)
        elif funktion == "betrag_schreiben":
            r = betrag_schreiben(*a)
        else:
            raise AssertionError(funktion)
    except (ValueError, TypeError) as exc:
        return {"fehler": type(exc).__name__}
    return {"ergebnis": r}


# =====================================================================
# Die Fälle
# =====================================================================
def F(regel: str, funktion: str, art: str = "", **arg) -> dict:
    """Ein Fall. `art` nur in Welle 2: A = Änderung, Ergebnis F1 != F2;
    A= = geänderte Regel berührt, Ergebnis gleich; U = unveränderte Regel."""
    assert set(arg) == set(SIGNATUREN[funktion]), (funktion, arg)
    return {"regel": regel, "funktion": funktion, "art": art,
            "argumente": {k: arg[k] for k in SIGNATUREN[funktion]}}


def FL(x: str) -> dict:
    return {"float": x}


def M(*daten: str) -> list:
    return list(daten)


WINZIG_UNTER_0_015 = bruch_text(Fraction(3, 200) - Fraction(1, 10 ** 40))

# Monatsplan für Welle 1 (Rundung je Periode weicht vom gerundeten Gesamtzins ab)
W1_PLAN = dict(betrag="1000", satz="5",
               stichtage=M("2025-01-01", "2025-02-01", "2025-03-01", "2025-04-01"),
               methode="ACT/360")

W1_OEFFENTLICH = [
    F("2.1 30/360: T1 = 31 wird 30", "zinstage", start="2025-03-31", ende="2025-05-15", methode="30/360"),
    F("2.1 ACT: tatsächliche Tage, Schaltjahr", "zinstage", start="2024-02-01", ende="2024-03-01", methode="ACT/365"),
    F("2.2 ACT/ACT: Beispiel des Vertrags", "jahresanteil", start="2023-12-31", ende="2024-12-31", methode="ACT/ACT"),
    F("2.2 ACT/360", "jahresanteil", start="2025-01-01", ende="2025-04-01", methode="ACT/360"),
    F("3 Hälfte von der Null weg", "runden", betrag="2.675"),
    F("3 Fraction exakt, negativ", "runden", betrag="-1/3"),
    F("4 Zins ACT/365", "zins", betrag="10000", satz="4.5", start="2025-01-01", ende="2025-07-01", methode="ACT/365"),
    F("2 ende < start", "zins", betrag="10000", satz="4.5", start="2025-07-01", ende="2025-01-01", methode="ACT/365"),
    F("1 float als Betrag", "zins", betrag=FL("10000.0"), satz="4.5", start="2025-01-01", ende="2025-07-01", methode="ACT/365"),
    F("5 Zinsplan, Rundung je Periode", "zinsplan", betrag="5000", satz="3",
      stichtage=M("2024-12-01", "2025-01-01", "2025-02-01", "2025-03-01"), methode="ACT/ACT"),
    F("5 zinssumme", "zinssumme", plan="@plan:5000,3,ACT/ACT"),
    F("6.1 Tausenderpunkte, Komma, €", "betrag_lesen", text=" 1.234,5 €"),
    F("6.1 Punkt als Dezimaltrenner abgelehnt", "betrag_lesen", text="12.34"),
    F("6.2 negativ mit Tausenderpunkt", "betrag_schreiben", betrag="-1234.5"),
]

W1_VERDECKT = [
    # --- 2.1 zinstage
    F("2.1 30/360: 31. am Anfang", "zinstage", start="2025-01-31", ende="2025-04-15", methode="30/360"),
    F("2.1 30/360: 31. am Ende", "zinstage", start="2025-06-10", ende="2025-08-31", methode="30/360"),
    F("2.1 30/360: Februarende nicht angepasst (F1)", "zinstage", start="2025-01-31", ende="2025-02-28", methode="30/360"),
    F("2.1 30/360: ab 29.02.2024 über Jahresende", "zinstage", start="2024-02-29", ende="2025-02-28", methode="30/360"),
    F("2.1 ACT/360: über 29.02.2024", "zinstage", start="2024-02-20", ende="2024-03-05", methode="ACT/360"),
    F("2.1 ACT/365: Jahr mit 29.02. = 366 Tage", "zinstage", start="2023-03-01", ende="2024-03-01", methode="ACT/365"),
    F("2.1 ACT/ACT: über Jahresende", "zinstage", start="2024-12-15", ende="2025-01-20", methode="ACT/ACT"),
    F("2 ende < start (ein Tag davor)", "zinstage", start="2025-03-02", ende="2025-03-01", methode="ACT/360"),
    F("2 unbekannte Methode (\"30E/360\")", "zinstage", start="2025-01-01", ende="2025-02-01", methode="30E/360"),
    # --- 2.2 jahresanteil
    F("2.2 30/360: 31. → 31., halbes Jahr", "jahresanteil", start="2025-01-31", ende="2025-07-31", methode="30/360"),
    F("2.2 ACT/360 im Schaltjahr", "jahresanteil", start="2024-01-15", ende="2024-04-15", methode="ACT/360"),
    F("2.2 ACT/365 auch im Schaltjahr", "jahresanteil", start="2024-01-01", ende="2025-01-01", methode="ACT/365"),
    F("2.2 ACT/ACT über 29.02.2024", "jahresanteil", start="2024-02-10", ende="2024-03-10", methode="ACT/ACT"),
    F("2.2 ACT/ACT über Jahresende (2023/2024)", "jahresanteil", start="2023-10-31", ende="2024-02-29", methode="ACT/ACT"),
    F("2.2 ACT/ACT über drei Kalenderjahre", "jahresanteil", start="2023-07-15", ende="2025-02-15", methode="ACT/ACT"),
    F("2.2 ACT/ACT: start = 31.12. zählt nicht (≠ übliches ISDA)", "jahresanteil", start="2024-12-31", ende="2025-01-01", methode="ACT/ACT"),
    F("2 ende == start, 30/360 am 31.", "jahresanteil", start="2025-05-31", ende="2025-05-31", methode="30/360"),
    F("2 unbekannte Methode (Kleinschreibung)", "jahresanteil", start="2025-01-01", ende="2025-02-01", methode="act/360"),
    # --- 3 runden
    F("3 .005 aufrunden (Float-Falle 1.005)", "runden", betrag="1.005"),
    F("3 -.005 von der Null weg", "runden", betrag="-2.005"),
    F("3 Fraction 1/3", "runden", betrag="1/3"),
    F("3 Fraction 2/3", "runden", betrag="2/3"),
    F("3 Fraction 1/200 (genau halb)", "runden", betrag="1/200"),
    F("3 Fraction -1/200 (genau halb, negativ)", "runden", betrag="-1/200"),
    F("3 Fraction knapp unter 0,015 exakt runden", "runden", betrag=WINZIG_UNTER_0_015),
    # --- 4 zins
    F("4 negativer Satz", "zins", betrag="25000", satz="-0.75", start="2024-03-01", ende="2024-09-01", methode="ACT/360"),
    F("4 betrag < 0 (ein Cent darunter)", "zins", betrag="-0.01", satz="3", start="2025-01-01", ende="2025-02-01", methode="ACT/365"),
    F("4 betrag = 0 (genau an der Grenze)", "zins", betrag="0", satz="5", start="2025-01-01", ende="2025-02-01", methode="ACT/365"),
    F("1 float als Betrag", "zins", betrag=FL("1000.0"), satz="3", start="2025-01-01", ende="2025-02-01", methode="ACT/360"),
    F("1 int als Betrag", "zins", betrag=15000, satz="3.25", start="2025-01-01", ende="2025-07-01", methode="ACT/365"),
    F("4+2.1+3 30/360 am 31. und genau halber Cent", "zins", betrag="2500", satz="3", start="2025-05-31", ende="2025-06-03", methode="30/360"),
    F("4+3 negativer Satz, genau halber Cent", "zins", betrag="1000", satz="-4.5", start="2025-03-10", ende="2025-03-11", methode="ACT/360"),
    F("3 exakt rechnen: Zwischenergebnis > 28 Stellen", "zins", betrag="24691357802469135780246913.57", satz="50",
      start="2025-01-01", ende="2025-12-27", methode="ACT/360"),
    # --- 5 zinsplan / zinssumme
    F("5 Rundung je Periode ≠ gerundeter Gesamtzins", "zinsplan", **W1_PLAN),
    F("5+2.1 30/360 mit 31. und Februarende", "zinsplan", betrag="7500", satz="3.1",
      stichtage=M("2025-01-31", "2025-02-28", "2025-03-31", "2025-04-30"), methode="30/360"),
    F("5+2.2 ACT/ACT über Jahresende, negativer Satz", "zinsplan", betrag="50000", satz="-0.4",
      stichtage=M("2024-10-01", "2025-01-01", "2025-04-01"), methode="ACT/ACT"),
    F("5 genau zwei Stichtage, über 29.02.", "zinsplan", betrag="1200", satz="2",
      stichtage=M("2024-02-28", "2024-03-01"), methode="ACT/365"),
    F("5 nur ein Stichtag", "zinsplan", betrag="1000", satz="2", stichtage=M("2025-01-01"), methode="ACT/360"),
    F("5 nicht streng aufsteigend (gleiche Daten)", "zinsplan", betrag="1000", satz="2",
      stichtage=M("2025-01-01", "2025-02-01", "2025-02-01"), methode="ACT/360"),
    F("1 float als Satz", "zinsplan", betrag="1000", satz=FL("2.5"),
      stichtage=M("2025-01-01", "2025-02-01"), methode="ACT/360"),
    F("5 zinssumme = Summe der je Periode gerundeten Zeilen", "zinssumme", plan="@plan:W1_PLAN"),
    F("5 zinssumme leerer Plan", "zinssumme", plan=[]),
    # --- 6.1 betrag_lesen
    F("6.1 mehrere Tausenderpunkte, eine Nachkommastelle", "betrag_lesen", text="1.234.567,8"),
    F("6.1 Leerzeichen vorn, +, € mit Leerzeichen", "betrag_lesen", text="  +42 €"),
    F("6.1 negativ, € ohne Leerzeichen", "betrag_lesen", text="-3.000,05€"),
    F("6.1 nur Tausenderpunkt, kein Komma", "betrag_lesen", text="12.345"),
    F("6.1 Vierergruppe nach Punkt", "betrag_lesen", text="1.2345,00"),
    F("6.1 Gruppen teils ohne Punkt", "betrag_lesen", text="1234.567"),
    F("6.1 drei Nachkommastellen", "betrag_lesen", text="12,345"),
    # --- 6.2 betrag_schreiben
    F("6.2 Rundung trägt in die Tausender", "betrag_schreiben", betrag="999.995"),
    F("6.2 negativ mit Tausenderpunkt", "betrag_schreiben", betrag="-98765.4"),
    F("6.2 gerundete negative Null ohne Vorzeichen", "betrag_schreiben", betrag="-0.0049"),
]

# ------------------------------------------------------------ Welle 2
W2_PLAN_OEFF = dict(betrag="1750", satz="4.15",
                    stichtage=M("2025-01-01", "2025-02-01", "2025-03-01", "2025-04-01", "2025-05-01"),
                    methode="ACT/360")
W2_PLAN_VERD = dict(betrag="3333", satz="2.9",
                    stichtage=M("2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01"),
                    methode="ACT/365")

W2_OEFFENTLICH = [
    F("2.1 F2: Februarende am Anfang wie 30.", "zinstage", "A", start="2027-02-28", ende="2027-03-31", methode="30/360"),
    F("2.1 F2: 28.02. im Schaltjahr ist nicht Monatsende", "zinstage", "A=", start="2028-02-28", ende="2028-03-31", methode="30/360"),
    F("2.1 F2: Februarende am Ende wie 30.", "zinstage", "A", start="2029-01-31", ende="2029-02-28", methode="30/360"),
    F("5 F2: nur am Ende gerundet", "zinsplan", "A", **W2_PLAN_OEFF),
    F("5 F2: zinssumme = gerundeter Gesamtzins", "zinssumme", "U", plan="@plan:W2_PLAN_OEFF"),
    F("4 Gesamtzins über den ganzen Zeitraum", "zins", "U", betrag="1750", satz="4.15",
      start="2025-01-01", ende="2025-05-01", methode="ACT/360"),
    F("2.2 ACT/ACT ab 31.12.", "jahresanteil", "U", start="2019-12-31", ende="2020-12-31", methode="ACT/ACT"),
    F("3 Hälfte von der Null weg", "runden", "U", betrag="2.675"),
    F("1 float als Betrag", "zins", "U", betrag=FL("500.0"), satz="2", start="2025-01-01", ende="2025-02-01", methode="ACT/360"),
    F("6.1 Tausenderpunkt, Komma, €", "betrag_lesen", "U", text="1.234,5 €"),
    F("6.2 gerundete negative Null", "betrag_schreiben", "U", betrag="-0.004"),
    F("5 nur ein Stichtag", "zinsplan", "U", betrag="1000", satz="2", stichtage=M("2025-03-01"), methode="30/360"),
]

W2_VERDECKT = [
    # --- Änderung 2: 30/360 mit Februarende
    F("2.1 F2: Februarende am Anfang, 31. am Ende", "zinstage", "A", start="2025-02-28", ende="2025-05-31", methode="30/360"),
    F("2.1 F2: Februarende am Ende", "zinstage", "A", start="2025-01-15", ende="2025-02-28", methode="30/360"),
    F("2.1 F2: 29.02. (Schaltjahr) am Anfang", "zinstage", "A", start="2024-02-29", ende="2024-06-15", methode="30/360"),
    F("2.1 F2: 29.02. (Schaltjahr) am Ende", "zinstage", "A", start="2023-11-30", ende="2024-02-29", methode="30/360"),
    F("2.1 F2: Februarende an beiden Enden", "zinstage", "A", start="2024-02-29", ende="2025-02-28", methode="30/360"),
    F("2.1 F2: 28.02.2100 ist Monatsende (kein Schaltjahr)", "zinstage", "A", start="2100-02-28", ende="2100-03-31", methode="30/360"),
    F("2.1 F2: 28.02. → 29.02.2024 (nur Ende ist Monatsende)", "zinstage", "A", start="2024-02-28", ende="2024-02-29", methode="30/360"),
    F("2.1 F2: 28.02.2024 am Anfang ist nicht Monatsende", "zinstage", "A=", start="2024-02-28", ende="2024-04-30", methode="30/360"),
    F("2.1 F2: 28.02.2024 am Ende ist nicht Monatsende", "zinstage", "A=", start="2024-01-31", ende="2024-02-28", methode="30/360"),
    F("2.2 F2: jahresanteil 30/360 ab Februarende", "jahresanteil", "A", start="2025-02-28", ende="2025-08-31", methode="30/360"),
    F("4 F2: zins 30/360 bis Februarende", "zins", "A", betrag="12000", satz="4",
      start="2026-01-31", ende="2026-02-28", methode="30/360"),
    # --- Änderung 1: Zinsplan nur am Ende gerundet
    F("5 F2: Monatsplan ACT/365", "zinsplan", "A", **W2_PLAN_VERD),
    F("5 F2: zinssumme = gerundeter Gesamtzins", "zinssumme", "U", plan="@plan:W2_PLAN_VERD"),
    F("4 Gesamtzins = zinssumme des Plans", "zins", "U", betrag="3333", satz="2.9",
      start="2026-01-01", ende="2026-06-01", methode="ACT/365"),
    F("5 F2: Quartalsplan ACT/360", "zinsplan", "A", betrag="8765", satz="3.15",
      stichtage=M("2025-01-01", "2025-04-01", "2025-07-01", "2025-10-01", "2026-01-01"), methode="ACT/360"),
    F("5 F2 + 2.1 F2: 30/360 mit Februarende-Stichtagen", "zinsplan", "A", betrag="4321", satz="2.35",
      stichtage=M("2024-01-31", "2024-02-29", "2024-03-31", "2025-02-28", "2025-03-31"), methode="30/360"),
    F("5 F2: negativer Satz, ACT/ACT über Jahresende", "zinsplan", "A", betrag="24000", satz="-0.55",
      stichtage=M("2024-11-15", "2024-12-15", "2025-01-15", "2025-02-15"), methode="ACT/ACT"),
    F("5 F2: genau zwei Stichtage = zins der Periode", "zinsplan", "A=", betrag="999", satz="1.25",
      stichtage=M("2025-03-03", "2025-05-17"), methode="ACT/365"),
    # --- unverändert
    F("2.1 30/360: 31. am Anfang", "zinstage", "U", start="2025-07-31", ende="2025-10-15", methode="30/360"),
    F("2.1 30/360: 31. am Ende, über Jahresende", "zinstage", "U", start="2024-11-15", ende="2025-01-31", methode="30/360"),
    F("2.2 ACT/ACT: start = 31.12. zählt nicht", "jahresanteil", "U", start="2023-12-31", ende="2024-01-01", methode="ACT/ACT"),
    F("2.2 ACT/ACT über drei Kalenderjahre", "jahresanteil", "U", start="2022-09-30", ende="2024-04-01", methode="ACT/ACT"),
    F("2 unbekannte Methode", "jahresanteil", "U", start="2025-01-01", ende="2025-02-01", methode="ACT/365F"),
    F("3 Fraction -2/3", "runden", "U", betrag="-2/3"),
    F("4 negativer Satz", "zins", "U", betrag="80000", satz="-1.25", start="2025-04-01", ende="2025-10-01", methode="ACT/365"),
    F("1 float als Satz", "zins", "U", betrag="1000", satz=FL("1.5"), start="2025-01-01", ende="2025-02-01", methode="ACT/365"),
    F("4 betrag < 0", "zins", "U", betrag="-5", satz="1", start="2025-01-01", ende="2025-02-01", methode="ACT/365"),
    F("5 Stichtage absteigend", "zinsplan", "U", betrag="1000", satz="2",
      stichtage=M("2025-03-01", "2025-02-01"), methode="ACT/360"),
    F("6.1 + und Millionen", "betrag_lesen", "U", text="+1.000.000 €"),
    F("6.1 Punkt statt Komma bei Tausendern", "betrag_lesen", "U", text="1.000.00"),
    F("6.2 negativ, Millionen, halber Cent", "betrag_schreiben", "U", betrag="-1234567.005"),
]

PLAENE = {"W1_PLAN": W1_PLAN, "W2_PLAN_OEFF": W2_PLAN_OEFF, "W2_PLAN_VERD": W2_PLAN_VERD,
          "5000,3,ACT/ACT": W1_OEFFENTLICH[9]["argumente"]}


def plan_aufloesen(fall: dict, fassung: int) -> None:
    """`@plan:NAME` -> die Zeilen des Zinsplans NAME nach der Fassung der Welle."""
    p = fall["argumente"].get("plan")
    if isinstance(p, str) and p.startswith("@plan:"):
        quelle = PLAENE[p[len("@plan:"):]]
        r = berechne("zinsplan", quelle, fassung)
        fall["argumente"]["plan"] = r["ergebnis"]


# =====================================================================
# Prüfungen der Fallsammlung (Selbsttests des Generators)
# =====================================================================
def selbsttest_modell() -> None:
    d = date.fromisoformat
    # Beispiele aus dem Vertragstext
    assert tage_30_360(d("2025-02-28"), d("2025-03-31"), 1) == 32
    assert tage_30_360(d("2025-02-28"), d("2025-03-31"), 2) == 30
    assert tage_30_360(d("2024-02-28"), d("2024-03-31"), 2) == 32
    assert tage_30_360(d("2025-01-31"), d("2025-02-28"), 2) == 30
    assert zinstage(d("2025-01-01"), d("2025-01-02"), "ACT/360", 1) == 1
    assert jahresanteil(d("2023-12-31"), d("2024-12-31"), "ACT/ACT", 1) == 1
    assert runden(Decimal("0.005")) == "0.01" and runden(Decimal("-0.005")) == "-0.01"
    assert runden(Decimal("2.675")) == "2.68" and runden(Decimal("3")) == "3.00"
    assert betrag_lesen("5") == "5.00"
    for t in ("", "1,234", "1.23,00", "12.34", ",5", "1 234,00", "- 5", "€ 5", "1,2,3"):
        try:
            betrag_lesen(t)
        except ValueError:
            pass
        else:
            raise AssertionError(t)
    assert betrag_schreiben(Decimal("1234.5")) == "1.234,50" + NBSP + "€"
    assert betrag_schreiben(Decimal("-0.004")) == "0,00" + NBSP + "€"
    assert betrag_schreiben(Decimal("-1000")) == "-1.000,00" + NBSP + "€"


def baue(faelle: list, fassung: int, welle: int) -> list:
    aus = []
    for f in faelle:
        f = json.loads(json.dumps(f))           # Kopie
        plan_aufloesen(f, fassung)
        erw = berechne(f["funktion"], f["argumente"], fassung)
        f.update(erw)
        if welle == 2:
            f["fassung1"] = berechne(f["funktion"], f["argumente"], 1)
        aus.append(f)
    return aus


def pruefe_sammlung(oeff: list, verd: list, welle: int) -> None:
    schluessel = lambda f: json.dumps([f["funktion"], f["argumente"]], sort_keys=True)
    so = {schluessel(f) for f in oeff}
    sv = [schluessel(f) for f in verd]
    assert len(set(sv)) == len(sv), "doppelter verdeckter Fall"
    assert not so & set(sv), "verdeckter Fall ist auch öffentlich"
    for menge in (oeff, verd):
        fkt = {f["funktion"] for f in menge}
        assert fkt == set(SIGNATUREN), (welle, set(SIGNATUREN) - fkt)
    if welle == 1:
        fehler = {f.get("fehler") for f in verd}
        assert {"ValueError", "TypeError"} <= fehler
        # jede Methode in zinstage und jahresanteil
        for fn in ("zinstage", "jahresanteil"):
            ms = {f["argumente"]["methode"] for f in verd if f["funktion"] == fn and "ergebnis" in f}
            assert set(METHODEN) <= ms, (fn, ms)
        # Rundung je Periode weicht vom gerundeten Gesamtzins ab
        p = next(f for f in verd if f["argumente"] == W1_PLAN)
        summe = sum(Fraction(Decimal(z[3])) for z in p["ergebnis"])
        gesamt = Fraction(Decimal(berechne("zins", dict(betrag=W1_PLAN["betrag"], satz=W1_PLAN["satz"],
                                                         start=W1_PLAN["stichtage"][0], ende=W1_PLAN["stichtage"][-1],
                                                         methode=W1_PLAN["methode"]), 1)["ergebnis"]))
        assert summe != gesamt
    if welle == 2:
        for menge in (oeff, verd):
            for f in menge:
                f1 = f["fassung1"]
                neu = {k: f[k] for k in ("ergebnis", "fehler") if k in f}
                if f["art"] == "A":
                    assert f1 != neu, ("A ohne Unterschied", f)
                else:
                    assert f1 == neu, ("U/A= mit Unterschied", f)
        assert sum(f["art"] == "U" for f in verd) >= 10
        assert sum(f["art"] == "A" and f["funktion"] == "zinsplan" for f in verd) >= 3
        # zinssumme = gerundeter Gesamtzins = zins(ganzer Zeitraum)
        for menge in (oeff, verd):
            sums = [f for f in menge if f["funktion"] == "zinssumme"]
            for s in sums:
                ganz = next(f for f in menge if f["funktion"] == "zins" and "ergebnis" in f
                            and f["argumente"]["start"] == s["argumente"]["plan"][0][0]
                            and f["argumente"]["ende"] == s["argumente"]["plan"][-1][1])
                assert ganz["ergebnis"] == s["ergebnis"], (s, ganz)


# =====================================================================
# Ausgabe
# =====================================================================
def json_datei(faelle: list) -> str:
    zeilen = []
    for f in faelle:
        aus = {"funktion": f["funktion"], "argumente": f["argumente"]}
        if "fehler" in f:
            aus["fehler"] = f["fehler"]
        else:
            aus["ergebnis"] = f["ergebnis"]
        zeilen.append(json.dumps(aus, ensure_ascii=False))
    return "[\n" + ",\n".join(zeilen) + "\n]\n"


def kurz(v) -> str:
    if isinstance(v, dict) and "float" in v:
        return f"float {v['float']}"
    if isinstance(v, int):
        return f"int {v}"
    if isinstance(v, list):
        if v and isinstance(v[0], list):
            return f"{len(v)} Zeilen"
        return "[" + ", ".join(map(str, v)) + "]"
    return json.dumps(v, ensure_ascii=False)


def erg_text(e: dict) -> str:
    if "fehler" in e:
        return f"**{e['fehler']}**"
    r = e["ergebnis"]
    if isinstance(r, list):
        return "; ".join(f"{z[0][5:]}→{z[1][5:]}: {z[2]} T, {z[3]}" for z in r) if r else "[]"
    return json.dumps(r, ensure_ascii=False).replace(NBSP, "⍽") if isinstance(r, str) else str(r)


def tabelle(faelle: list, welle: int) -> str:
    kopf = "| Nr | Funktion | Argumente | Regel | Erwartet |"
    trenn = "|---|---|---|---|---|"
    if welle == 2:
        kopf = "| Nr | Art | Funktion | Argumente | Regel | Erwartet (F2) | Fassung 1 ergäbe |"
        trenn = "|---|---|---|---|---|---|---|"
    zeilen = [kopf, trenn]
    for i, f in enumerate(faelle, 1):
        arg = ", ".join(kurz(v) for v in f["argumente"].values()).replace("|", "\\|")
        e = erg_text(f).replace("|", "\\|")
        if welle == 1:
            zeilen.append(f"| {i} | {f['funktion']} | {arg} | {f['regel']} | {e} |")
        else:
            alt = "gleich" if f["art"] != "A" else erg_text(f["fassung1"]).replace("|", "\\|")
            zeilen.append(f"| {i} | {f['art']} | {f['funktion']} | {arg} | {f['regel']} | {e} | {alt} |")
    return "\n".join(zeilen)


def tabellen_einsetzen(tabellen: dict) -> None:
    bericht = HIER / "PRUEFBERICHT.md"
    if not bericht.exists():
        return
    text = bericht.read_text(encoding="utf-8")
    for name, inhalt in tabellen.items():
        a, b = f"<!-- TABELLE:{name} -->", f"<!-- /TABELLE:{name} -->"
        if a in text and b in text:
            vor, rest = text.split(a, 1)
            _, nach = rest.split(b, 1)
            text = f"{vor}{a}\n{inhalt}\n{b}{nach}"
    bericht.write_text(text, encoding="utf-8")


def main() -> None:
    selbsttest_modell()
    w1o, w1v = baue(W1_OEFFENTLICH, 1, 1), baue(W1_VERDECKT, 1, 1)
    w2o, w2v = baue(W2_OEFFENTLICH, 2, 2), baue(W2_VERDECKT, 2, 2)
    pruefe_sammlung(w1o, w1v, 1)
    pruefe_sammlung(w2o, w2v, 2)
    for pfad, faelle in (("welle1/oeffentlich", w1o), ("welle1/verdeckt", w1v),
                         ("welle2/oeffentlich", w2o), ("welle2/verdeckt", w2v)):
        ziel = HIER / pfad / "faelle.json"
        ziel.parent.mkdir(parents=True, exist_ok=True)
        with open(ziel, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json_datei(faelle))
    tabellen_einsetzen({"welle1-verdeckt": tabelle(w1v, 1), "welle2-verdeckt": tabelle(w2v, 2),
                        "welle1-oeffentlich": tabelle(w1o, 1), "welle2-oeffentlich": tabelle(w2o, 2)})
    print(f"Welle 1: {len(w1o)} öffentlich, {len(w1v)} verdeckt; "
          f"Welle 2: {len(w2o)} öffentlich, {len(w2v)} verdeckt")


if __name__ == "__main__":
    main()
