"""Prüfung von UID und IBAN nach docs/FORMAT.md Abschnitt 2.2.

Teil „Prüfung“ des Modells (E4). Zahlungsvorschlag und Prüfung verwenden
dieselben Regeln. „Buchstabe“ und „Ziffer“ sind ausschließlich ASCII A–Z
bzw. 0–9; im Zweifel ungültig (E2).
"""

import re
