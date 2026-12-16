"""Referenz Fassung 2: Kontoauszug gegen Buchhaltung abgleichen."""
import datetime
import re
import sys

KOPF_BANK = "datum;betrag;verwendungszweck"
KOPF_BUCH = "belegnr;datum;betrag;text"

DATUM_RE = re.compile(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})")
BETRAG_RE = re.compile(r"-?[0-9]+,[0-9]{2}")
TOLERANZ_RE = re.compile(r"[0-9]+,[0-9]{2}")
MAX_ABSTAND = 3
BELEG_RE = re.compile(r"[A-Za-z0-9-]+")
WORT_RE = re.compile(r"[A-Za-z0-9-]+")


class Fehler(Exception):
    pass


class Zeile:
    def __init__(self, nr, felder):
        self.nr = nr
        self.felder = felder
        self.partner = None


def optionen(argv):
    erlaubt = ("--bank", "--buch", "--out", "--toleranz")
    werte = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a not in erlaubt:
            raise Fehler(f"unbekannte Option {a!r}")
        if a in werte:
            raise Fehler(f"Option {a} doppelt")
        if i + 1 >= len(argv):
            raise Fehler(f"Option {a} ohne Wert")
        werte[a] = argv[i + 1]
        i += 2
    for a in erlaubt[:3]:
        if a not in werte:
            raise Fehler(f"fehlende Option {a}")
    tol = werte.get("--toleranz", "0,05")
    if not TOLERANZ_RE.fullmatch(tol):
        raise Fehler(f"ungültige --toleranz {tol!r}")
    return werte["--bank"], werte["--buch"], werte["--out"], int(tol.replace(",", ""))


def datum_pruefen(s):
    m = DATUM_RE.fullmatch(s)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def betrag_pruefen(s):
    if not BETRAG_RE.fullmatch(s):
        return None
    cent = int(s.replace(",", ""))
    if cent == 0:
        return None
    return cent


def lesen(pfad, name, kopf):
    try:
        with open(pfad, "rb") as f:
            roh = f.read()
    except OSError as e:
        raise Fehler(f"{name}: Datei nicht lesbar ({e.strerror})")
    try:
        text = roh.decode("utf-8")
    except UnicodeDecodeError:
        raise Fehler(f"{name}: keine gültige UTF-8-Datei")
    if text.startswith("\ufeff"):
        text = text[1:]
    zeilen = text.split("\n")
    if zeilen and zeilen[-1] == "":
        zeilen.pop()
    zeilen = [z[:-1] if z.endswith("\r") else z for z in zeilen]
    if not zeilen or zeilen[0] != kopf:
        raise Fehler(f"{name}: falsche Kopfzeile")
    n = kopf.count(";") + 1
    daten = []
    for nr, z in enumerate(zeilen[1:], start=2):
        if z.strip(" ") == "":
            continue
        felder = z.split(";")
        if len(felder) != n:
            raise Fehler(f"{name} Zeile {nr}: falsche Feldzahl ({len(felder)} statt {n})")
        daten.append(Zeile(nr, [f.strip(" ") for f in felder]))
    return daten


def bank_lesen(pfad):
    zeilen = lesen(pfad, "bank", KOPF_BANK)
    for z in zeilen:
        d, b, vz = z.felder
        z.datum_text, z.betrag_text, z.vz = d, b, vz
        z.datum = datum_pruefen(d)
        if z.datum is None:
            raise Fehler(f"bank Zeile {z.nr}: ungültiges Datum {d!r}")
        z.cent = betrag_pruefen(b)
        if z.cent is None:
            raise Fehler(f"bank Zeile {z.nr}: ungültiger Betrag {b!r}")
        z.worte = {w.lower() for w in WORT_RE.findall(vz)}
    return zeilen


def buch_lesen(pfad):
    zeilen = lesen(pfad, "buch", KOPF_BUCH)
    gesehen = set()
    for z in zeilen:
        nr_, d, b, t = z.felder
        if not BELEG_RE.fullmatch(nr_):
            raise Fehler(f"buch Zeile {z.nr}: ungültige belegnr {nr_!r}")
        z.datum_text, z.betrag_text, z.beleg = d, b, nr_
        z.datum = datum_pruefen(d)
        if z.datum is None:
            raise Fehler(f"buch Zeile {z.nr}: ungültiges Datum {d!r}")
        z.cent = betrag_pruefen(b)
        if z.cent is None:
            raise Fehler(f"buch Zeile {z.nr}: ungültiger Betrag {b!r}")
        if nr_.lower() in gesehen:
            raise Fehler(f"buch Zeile {z.nr}: doppelte belegnr {nr_!r}")
        gesehen.add(nr_.lower())
    return zeilen


def abstand(a, b):
    return abs((a.datum - b.datum).days)


def paar(bank, buch, grund):
    bank.partner = buch
    buch.partner = bank
    bank.grund = grund


def zuordnen(bank, buch, tol):
    for b in bank:
        kand = [k for k in buch
                if k.partner is None and k.beleg.lower() in b.worte
                and abs(b.cent - k.cent) <= tol]
        if len(kand) == 1:
            paar(b, kand[0], "BELEGNR")
    for b in bank:
        if b.partner is not None:
            continue
        kand = [(abstand(b, k), k) for k in buch
                if k.partner is None and k.cent == b.cent and abstand(b, k) <= MAX_ABSTAND]
        if not kand:
            continue
        kleinster = min(a for a, _ in kand)
        beste = [k for a, k in kand if a == kleinster]
        if len(beste) != 1:
            continue
        k = beste[0]
        andere = [x for x in bank
                  if x is not b and x.partner is None and x.cent == b.cent
                  and abstand(x, k) <= kleinster]
        if not andere:
            paar(b, k, "BETRAG_DATUM")


def differenz(cent):
    if cent == 0:
        return "0,00"
    v = "+" if cent > 0 else "-"
    return f"{v}{abs(cent) // 100},{abs(cent) % 100:02d}"


def bericht(bank, buch):
    ok = [f"OK;{b.nr};{b.partner.beleg};{b.datum_text};{b.betrag_text};{differenz(b.cent - b.partner.cent)};{b.grund}"
          for b in bank if b.partner is not None]
    nb = [f"NUR_BANK;{b.nr};;{b.datum_text};{b.betrag_text};;"
          for b in bank if b.partner is None]
    nk = [f"NUR_BUCH;;{k.beleg};{k.datum_text};{k.betrag_text};;"
          for k in buch if k.partner is None]
    return ok, nb, nk


def main(argv):
    try:
        bank_pfad, buch_pfad, out, tol = optionen(argv)
        bank = bank_lesen(bank_pfad)
        buch = buch_lesen(buch_pfad)
    except Fehler as e:
        print(f"FEHLER: {e}", file=sys.stderr)
        return 2
    zuordnen(bank, buch, tol)
    ok, nb, nk = bericht(bank, buch)
    zeilen = ["status;bank_zeile;belegnr;datum;betrag;differenz;grund"] + ok + nb + nk
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(z + "\n" for z in zeilen))
    print(f"OK {len(ok)}, NUR_BANK {len(nb)}, NUR_BUCH {len(nk)}")
    return 0 if not nb and not nk else 1
