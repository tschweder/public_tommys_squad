"""CII-Leser: ZUGFeRD / Factur-X als XML (Wurzel CrossIndustryInvoice, D16B).

Vertrag: docs/FORMAT.md Abschnitt 2, 4.3 und 6 („Belegarten“, „Skonto“,
„Zahlungsvorschlag“, leere Elemente); DECISIONS.md E2, E5.

``lies`` nimmt Bytes (auch vom PDF-Leser für die eingebettete XML) und gibt
einen ``Beleg`` oder ``NichtLesbar`` zurück; für einen kaputten Beleg wirft
es nie eine Ausnahme. Was nicht sicher gelesen ist, wird nicht geraten:
Leere Elemente gelten als fehlend (``""`` bzw. ``None``), ein vorhandener,
aber nicht verständlicher Wert macht den Beleg „nicht lesbar“.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from bmdbruecke import geld
from bmdbruecke.modell import Beleg, Position, Steuerzeile
