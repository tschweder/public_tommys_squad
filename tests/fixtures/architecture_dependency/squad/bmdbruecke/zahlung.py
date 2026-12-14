"""Teil „Zahlungsvorschlag“: die Zeilen von zahlungen.csv.

Vertrag: docs/FORMAT.md Abschnitt 5a und 6 („Zahlungsvorschlag“); DECISIONS.md
E1, E2, E5. Ein Hinweis macht einen Beleg nicht unklar (docs/GLOSSAR.md).

``zahlungsvorschlag(belege, ergebnisse, regeln)`` gibt die Zeilen bereits
sortiert zurück: nach ``faellig`` (Datum), ``partner``, ``extbelegnr``,
``dokument``, jeweils nach Unicode-Codepunkten. Beträge sind ``Decimal``,
Daten ``date``, leere Felder ``""`` oder ``None``.

Entscheidung: Nennt der Beleg eine gültige IBAN und die Regeldatei eine
ungültige, gilt die des Belegs und der Hinweis ist leer (die maßgebliche IBAN
ist gültig).
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from bmdbruecke import geld
from bmdbruecke.modell import Beleg
from bmdbruecke.pruefen.kennungen import iban_gueltig, iban_normalisieren
