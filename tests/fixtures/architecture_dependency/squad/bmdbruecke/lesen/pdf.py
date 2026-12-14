"""PDF-Leser: ZUGFeRD-PDF (eingebettete XML) und Text-PDF.

Vertrag: docs/FORMAT.md Abschnitt 2 und 6; DECISIONS.md E2, E6 (pypdf).

Trägt das PDF eine eingebettete Datei ``factur-x.xml``, ``zugferd-invoice.xml``
oder ``xrechnung.xml``, gilt allein deren XML (CII-Leser); der sichtbare Text
wird nicht gelesen. Sonst wird der Text aller Seiten an den Text-Teil
gegeben. Eine kaputte Datei oder ein PDF ohne Textebene ergibt
``NichtLesbar``, nie eine Ausnahme.
"""

import io

from pypdf import PdfReader

from bmdbruecke.lesen import cii, textpdf
from bmdbruecke.lesen.cii import NichtLesbar
