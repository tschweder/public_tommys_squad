"""Text-PDF: liest den extrahierten Text einer Rechnung nach docs/FORMAT.md.

Vertrag: Abschnitt 2 („Text-PDF“), 2.1 und 6 („Richtung und Partner“,
„Belegarten“, „Text-PDF“); DECISIONS.md E1, E2, E5, E6.

``lies_text`` nimmt die Seitentexte (eine Zeichenfolge je Seite, in
Seitenfolge) und gibt einen ``Beleg`` oder ``NichtLesbar`` zurück; es wirft
nie eine Ausnahme. Text-PDFs sind immer Eingangsbelege (ER, bei Gutschrift
EG), haben keine Positionen und kein Skonto. Was nicht sicher gelesen ist,
fehlt (``""`` bzw. ``None``), es wird nicht geraten (E2).
"""

import re
import unicodedata
from decimal import Decimal

from bmdbruecke import geld
from bmdbruecke.lesen.cii import NichtLesbar
from bmdbruecke.modell import Beleg, Steuerzeile
from bmdbruecke.pruefen.kennungen import iban_gueltig, iban_normalisieren
