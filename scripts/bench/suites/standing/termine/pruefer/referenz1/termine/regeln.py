"""Fachregeln, die sich zwischen Vertragsfassungen ändern können (Fassung 1)."""


def ueberschneiden(von1, bis1, von2, bis2):
    # Fassung 1: Ende inklusiv
    return von1 <= bis2 and von2 <= bis1


def ausserhalb(von, bis):
    # Fassung 1 kennt keine Öffnungszeiten
    return False
