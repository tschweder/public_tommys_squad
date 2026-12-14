"""Teil „Kontierung“: macht aus geprüften Belegen Buchungszeilen.

Vertrag: docs/FORMAT.md Abschnitt 4 (Feldtabelle), 4.1, 4.2, 4.3 und 6
(„Ausgabe“, „Richtung und Partner“, „Skonto“). Rechnen, Runden, Verteilen und
Formate kommen aus ``geld``; Steuercodes nur aus der Regeldatei.

``kontieren(belege, regeln)`` erwartet gebuchte Belege mit gesetzter
``belegart`` und ``partner`` und gibt alle Buchungszeilen in Dateireihenfolge
zurück.
"""

from datetime import timedelta
from decimal import Decimal

from bmdbruecke import geld
from bmdbruecke.modell import Buchungszeile
