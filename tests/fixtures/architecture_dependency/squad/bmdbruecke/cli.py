"""Teil „Kommandozeile“: liest die Argumente, ruft die Teile in fester Folge auf.

Vertrag: docs/FORMAT.md Abschnitt 1; DECISIONS.md E2, E4, E6.

Folge: Regeln laden -> Dateien des Ordners sortiert lesen -> prüfen ->
kontieren -> Zahlungsvorschlag -> Ausgabe. Exit-Code 0, wenn der Lauf
durchlief (auch bei unklaren Belegen); 2 bei unbrauchbarem Aufruf oder
unbrauchbarer Regeldatei. Geschrieben wird erst, wenn alles berechnet ist.
"""

import argparse
import os
import re
import sys

from bmdbruecke import geld
from bmdbruecke.ausgabe import buchungen_csv, unklar_csv, zahlungen_csv
from bmdbruecke.ausgabe.csvdateien import KOPF_BUCHUNGEN
from bmdbruecke.kontierung import kontieren
from bmdbruecke.lesen import erkennen
from bmdbruecke.modell import Beleg
from bmdbruecke.pruefen.pruefung import pruefe_lauf
from bmdbruecke.regeln import Regelfehler, lade_regeln
from bmdbruecke.zahlung import zahlungsvorschlag
