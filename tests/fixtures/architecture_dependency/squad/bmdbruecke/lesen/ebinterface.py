"""ebInterface-Leser: aus einer ebInterface-Datei 4.3, 5.0 oder 6.1 einen Beleg machen.

Vertrag: docs/FORMAT.md Abschnitt 2 (Tabelle, gelesene Felder), 4.3 und 6
(„Belegarten“, „Skonto“, „Zahlungsvorschlag“, leere Elemente und Ersatz-UID);
DECISIONS.md E2 (im Zweifel unklar, nie geraten).

``lesen`` liefert einen ``Beleg`` oder ``None`` („nicht lesbar“) und wirft nie.
Der Leser bucht und prüft nichts.

Entscheidungen (siehe auch Bericht):
- Ein DOCTYPE im Dokument macht es nicht lesbar (keine Entitäten-Tricks).
- Beträge, Sätze und Prozente müssen reine Dezimalzahlen mit Punkt sein
  (``408,06``, ``15.49 EUR``, ``NaN`` sind nicht lesbar). Ein leerer
  Gesamtbetrag gilt als fehlend (None); ein leerer Betrag, Satz oder
  Steuerbetrag in Steuerzeile, Position oder Nachlass macht den Beleg nicht lesbar.
- Ein nicht lesbares Datum (nicht leer, aber kein Datum) macht den Beleg nicht lesbar.
- Ein DocumentType, der nicht genau Invoice oder CreditMemo lautet, auch
  leer oder anders geschrieben, ist nicht lesbar; fehlt er, ist es eine Rechnung.
- Fehlt das Element Tax oder ist es leer (keine Steuerzeile), ist der Beleg
  nicht lesbar (leeres Element gilt wie fehlendes).
- Ein Nachlass oder Zuschlag ohne Betrag (nur Prozent), mit negativem Betrag
  oder ohne Steuersatz macht den Beleg nicht lesbar.
- Skonto nur, wenn das erste Discount Prozent und Datum nennt, sonst kein Skonto;
  Prozent außerhalb 0..100 oder ein Skontodatum vor dem Rechnungsdatum ist
  nicht lesbar.
"""

import re
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal

from bmdbruecke.modell import Beleg, Position, Steuerzeile
