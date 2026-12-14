"""Teil „Regeln“: liest und prüft die Regeldatei, findet den Partner zum Beleg.

Vertrag: docs/FORMAT.md Abschnitt 3 und 6 („Richtung und Partner“, „Ausgabe“:
belegnr_start). Schlüssel, die mit '_' beginnen, sind Kommentare und werden
beim Laden überall ignoriert. Dieser Teil kennt nur das Modell (E4).
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from bmdbruecke.modell import Partner
