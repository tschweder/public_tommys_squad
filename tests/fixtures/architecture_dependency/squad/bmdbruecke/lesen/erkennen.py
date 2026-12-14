"""Erkennung: aus Dateiinhalt und Namensraum den zuständigen Leser wählen.

Vertrag: docs/FORMAT.md Abschnitt 2 (Tabelle) und 5 (NICHT_LESBAR);
DECISIONS.md E1, E2, E4.

``lies`` gibt einen ``Beleg`` oder ein ``NichtLesbar`` mit ``grund ==
"NICHT_LESBAR"`` zurück und wirft nie. Entschieden wird nach dem Inhalt, nicht
nach der Dateiendung:

- beginnt der Inhalt (nach Leerraum) mit ``%PDF-``: PDF-Leser;
- sonst wird er als XML geprüft: Wurzel ``Invoice`` in den ebInterface-
  Namensräumen 6p1, 5p0, 4p3 geht an den ebInterface-Leser, Wurzel
  ``CrossIndustryInvoice`` (CII-Namensraum) an den CII-Leser;
- alles andere ist nicht lesbar, mit einem Hinweis, der sagt, warum.

Entscheidungen:
- Ein DOCTYPE oder eine Entitätsdeklaration macht die Datei nicht lesbar
  (keine Entitäten-Bomben, keine externen Entitäten).
- Die Wurzel ``CrossIndustryInvoice`` geht nur im CII-Namensraum
  (urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100) an den
  CII-Leser; in anderem Namensraum ist die Datei unbekanntes XML.
- Meldet der zuständige Leser „nicht lesbar“ (``None`` oder ein Ergebnis
  ohne Beleg), wird daraus ein ``NichtLesbar``; der Hinweis des Lesers bleibt,
  wenn er einen hat.
"""

from dataclasses import dataclass
from xml.parsers import expat

from bmdbruecke.lesen import cii, ebinterface, pdf
from bmdbruecke.modell import Beleg
