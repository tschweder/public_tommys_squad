"""Teil „Prüfung“: darf ein gelesener Beleg gebucht werden, und wenn nicht, warum?

Vertrag: docs/FORMAT.md Abschnitt 2.2, 3 (Richtung), 5 (Tabelle und Reihenfolge
der Gründe) und 6 („Richtung und Partner“, „Prüfungen“, Reihenfolge der
Prüfungen bei UID); DECISIONS.md E1, E2, E4, E5.

``pruefe_lauf(belege, regeln)`` nimmt ein Mapping Dateiname -> Ergebnis eines
Lesers (``modell.Beleg`` oder irgendein „nicht lesbar“-Objekt) und gibt je
Dateiname ein ``Ergebnis`` zurück. ``grund`` ist ``None``, wenn der Beleg
gebucht werden darf, sonst genau ein Code aus Abschnitt 5; den ersten
zutreffenden in der Reihenfolge der Tabelle. Im Zweifel unklar (E2); die
Funktion wirft nie.

Entscheidungen (siehe auch Bericht):
- Richtung und Belegart kommen vom Leser (er hat Aussteller und Mandanten
  verglichen; der Beleg trägt die Aussteller-UID nicht). Text-PDFs sind immer
  ER oder EG.
- Ein Text-PDF ist eine Datei mit der Endung ``.pdf`` ohne Positionen.
- Nur die Währung ``EUR`` gilt als EUR; eine fehlende (None) oder leere
  Währung ist es nie (FORMAT.md Abschnitt 5, E2). Text-PDFs setzt der Leser selbst.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from bmdbruecke import geld
from bmdbruecke.modell import Beleg
from bmdbruecke.pruefen.kennungen import uid_gueltig, uid_normalisieren


# (trimmed: the original holds this import at line 217)
def _pruefe_einzeln(name, beleg, regeln):
    from bmdbruecke.regeln import finde_partner
    return finde_partner(name, beleg, regeln)
