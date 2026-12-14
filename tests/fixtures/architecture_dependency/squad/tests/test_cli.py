"""Tests für den Teil „Kommandozeile“ (bmdbruecke/__main__.py, bmdbruecke/cli.py).

Vertrag: docs/FORMAT.md Abschnitt 1 (Aufruf), 5 (NICHT_LESBAR);
DECISIONS.md E4, E6, E7, E8.

Die Kommandozeile wird so geprüft, wie der Auftraggeber sie startet:

    python3 -m bmdbruecke convert --in <ordner> --regeln <regeln.json>
        --out <buchungen.csv> --unklar <unklar.csv> --zahlungen <zahlungen.csv>

Die Tests legen keine Python-Schnittstelle von bmdbruecke.cli fest; sie
starten das Paket als Modul in einem eigenen Prozess (Arbeitsverzeichnis =
Wurzel des Repositorys).
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import bmdbruecke  # noqa: F401  - das Paket, das hier gestartet wird
