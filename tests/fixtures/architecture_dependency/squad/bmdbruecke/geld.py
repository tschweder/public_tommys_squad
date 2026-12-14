"""Teil „Geld“: die eine Stelle für Beträge, Rundung, Rest und Formate.

Vertrag: docs/FORMAT.md Abschnitt 4, 4.2, 4.3 und 6 („Skonto“, „Ausgabe“);
DECISIONS.md E5. Beträge sind ``Decimal``, nie ``float``.
"""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
