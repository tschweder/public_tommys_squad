"""Gemeinsames Datenmodell: Beleg, Position, Steuerzeile, Partner, Buchungszeile.

Dieses Modul kennt keinen anderen Teil von bmdbruecke. Beträge sind Decimal.
Namen wie in docs/GLOSSAR.md.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional
