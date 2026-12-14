"""Tests für den PDF-Leser (bmdbruecke/lesen/pdf.py, bmdbruecke/lesen/textpdf.py).

Vertrag: docs/FORMAT.md Abschnitt 2 (Tabelle: ZUGFeRD-PDF, Text-PDF), 2.1
und 6 („Richtung und Partner“, „Belegarten“, „Text-PDF“); DECISIONS.md E1,
E2, E5, E6.

Erwartete Schnittstelle (von diesen Tests festgelegt):

- bmdbruecke.lesen.pdf.lies(daten: bytes, dateiname: str = "", mandant_uid: str = "")
      -> modell.Beleg | cii.NichtLesbar
  Liest eine PDF-Datei (Bytes). Trägt sie eine eingebettete Datei
  ``factur-x.xml``, ``zugferd-invoice.xml`` oder ``xrechnung.xml``, ist das
  Ergebnis genau das von ``bmdbruecke.lesen.cii.lies`` für diese XML (mit
  demselben ``dateiname`` und ``mandant_uid``); der sichtbare Text wird dann
  nicht gelesen. Sonst werden die Seitentexte extrahiert und an
  ``textpdf.lies_text`` gegeben. Eine kaputte Datei oder ein PDF ohne
  Textebene ergibt ``NichtLesbar`` (die Klasse aus bmdbruecke.lesen.cii),
  nie eine Ausnahme.

- bmdbruecke.lesen.textpdf.lies_text(seiten: list[str], dateiname: str = "",
                                     mandant_uid: str = "")
      -> modell.Beleg | cii.NichtLesbar
  Liest den extrahierten Text (eine Zeichenfolge je Seite, in Seitenfolge)
  nach FORMAT.md 2.1 und 6. Ergebnis: belegart ER oder EG (immer eingehend),
  keine Positionen, kein Skonto, Beträge als Decimal, Daten als date.
  Fehlendes ist "" bzw. None (E2), nie geraten.
"""

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pypdf import PdfWriter

from bmdbruecke.lesen.cii import NichtLesbar
from bmdbruecke.lesen.cii import lies as cii_lies
from bmdbruecke.lesen.pdf import lies
from bmdbruecke.lesen.textpdf import lies_text
from bmdbruecke.modell import Beleg, Steuerzeile
