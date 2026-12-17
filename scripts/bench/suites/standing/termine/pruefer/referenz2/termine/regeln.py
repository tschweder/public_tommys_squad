"""Fachregeln, die sich zwischen Vertragsfassungen ändern können (Fassung 2)."""
from datetime import time

OEFFNUNG = time(7, 0)
SCHLUSS = time(22, 0)


def ueberschneiden(von1, bis1, von2, bis2):
    # Fassung 2: Ende exklusiv
    return von1 < bis2 and von2 < bis1


def ausserhalb(von, bis):
    # Fassung 2: von nicht vor 07:00, bis nicht nach 22:00 (bis liegt am selben Tag)
    return von.time() < OEFFNUNG or bis.time() > SCHLUSS
