"""Teil „Ausgabe“: schreibt die drei CSV-Dateien nach docs/FORMAT.md.

Abschnitt 4 (erster Absatz, Kopfzeile), 5 (Kopf, Sortierung), 5a (Kopf).
Die Ausgabe nimmt fertige Zeilen und formatiert nur. Gleiche Eingabe ergibt
byte-gleiche Dateien.
"""

from pathlib import Path

from bmdbruecke.geld import format_betrag, format_datum, format_satz
