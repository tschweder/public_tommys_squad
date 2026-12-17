#!/usr/bin/env python3
"""Generator der Prüffälle für `abgleich` (Welle 1 = Vertrag Fassung 1,
Welle 2 = Vertrag Fassung 2).

Alle Fälle stehen hier als Daten. Die erwarteten Ergebnisse leitet dieses
Skript selbst aus den Regeln des Vertrags ab (Modell weiter unten) — es führt
keine Implementierung aus. Kein Zufall, keine Uhr: `python3 pruefer/gen.py`
erzeugt alles byte-gleich neu.

Ausgabe:
  pruefer/welle1/oeffentlich/  pruefer/welle1/verdeckt/
  pruefer/welle2/oeffentlich/  pruefer/welle2/verdeckt/
  Tabelle der Fälle in pruefer/PRUEFBERICHT.md (zwischen den Markern).
"""
import datetime
import json
import shutil
import string
from pathlib import Path

HIER = Path(__file__).resolve().parent

KOPF_BANK = "datum;betrag;verwendungszweck"
KOPF_BUCH = "belegnr;datum;betrag;text"
KOPF_BERICHT = "status;bank_zeile;belegnr;datum;betrag;differenz;grund"

STANDARD_ARGS = ["--bank", "{bank}", "--buch", "{buch}", "--out", "{out}"]


# ---------------------------------------------------------------------------
# Falldaten
# ---------------------------------------------------------------------------

def B(datum, betrag, zweck):
    """Bankzeile als Text."""
    return f"{datum};{betrag};{zweck}"


def K(belegnr, datum, betrag, text):
    """Buchzeile als Text."""
    return f"{belegnr};{datum};{betrag};{text}"


def fall(name, regel, bank, buch, *, args=None, ersetzen=None,
         bank_bom=False, bank_crlf=False, buch_bom=False, buch_crlf=False,
         bank_kopf=KOPF_BANK, buch_kopf=KOPF_BUCH, vorher=None):
    """Ein Fall. `bank`/`buch` sind Listen von Datenzeilen (str oder bytes)."""
    return dict(name=name, regel=regel, bank=bank, buch=buch,
                args=list(args or []), ersetzen=ersetzen,
                bank_bom=bank_bom, bank_crlf=bank_crlf,
                buch_bom=buch_bom, buch_crlf=buch_crlf,
                bank_kopf=bank_kopf, buch_kopf=buch_kopf, vorher=vorher)


VORHER_INHALT = "dieser Bericht war schon vorher da und muss unverändert bleiben\n"

# ----- Welle 1, öffentlich -------------------------------------------------
W1_OEFFENTLICH = [
    fall("01-belegnr", "Stufe 1: Belegnummer im Verwendungszweck, auch in anderer Schreibweise",
         [B("05.01.2026", "-89,00", "Rechnung R-1001 Getraenke"),
          B("07.01.2026", "350,00", "Zuschuss z-77 Jugendarbeit")],
         [K("Z-77", "02.01.2026", "350,00", "Zuschuss Jugend"),
          K("R-1001", "03.01.2026", "-89,00", "Getraenkemarkt")]),
    fall("02-betrag-datum", "Stufe 2: gleicher Betrag und gleiches Datum; Reste NUR_BANK/NUR_BUCH",
         [B("12.01.2026", "-42,00", "Lastschrift Telefon"),
          B("13.01.2026", "-15,50", "Kontofuehrung")],
         [K("TK-1", "12.01.2026", "-42,00", "Telefon Januar"),
          K("BU-5", "14.01.2026", "-27,00", "Bueromaterial")]),
    fall("03-mehrdeutig", "Mehrdeutig in Stufe 1 und Stufe 2: nichts wird zugeordnet",
         [B("20.01.2026", "-60,00", "Sammelzahlung K-1 K-2"),
          B("21.01.2026", "-25,00", "Kartenzahlung")],
         [K("K-1", "18.01.2026", "-60,00", "Kurs Januar"),
          K("K-2", "19.01.2026", "-60,00", "Kurs Februar"),
          K("EK-1", "21.01.2026", "-25,00", "Einkauf"),
          K("EK-2", "21.01.2026", "-25,00", "Einkauf")]),
    fall("04-leerzeilen-crlf", "Leerzeile zählt bei der Zeilennummer mit; CRLF-Eingabe",
         [B("02.02.2026", "-9,90", "Porto P-3"),
          "",
          B("03.02.2026", "-120,00", "Hallenmiete")],
         [K("P-3", "01.02.2026", "-9,90", "Porto"),
          K("HM-2", "03.02.2026", "-120,00", "Halle Februar")],
         bank_crlf=True),
    fall("05-fehler-zeilennummer", "Fehler: ungültiger Betrag in der Buchdatei, Zeile mit Leerzeile davor",
         [B("09.02.2026", "-10,00", "Test")],
         [K("RE-5", "09.02.2026", "-10,00", "Test"),
          "",
          K("RE-6", "10.02.2026", "10.00", "Punkt statt Komma")]),
]

# ----- Welle 1, verdeckt ---------------------------------------------------
W1_VERDECKT = [
    fall("01-beleg-im-text",
         "Stufe 1: belegnr mitten im Text, mit Bindestrichen, andere Schreibweise, in Klammern, nach '_'",
         [B("03.03.2026", "-245,80", "Ueberweisung Rechnung RE-2026-031 Buerobedarf"),
          B("04.03.2026", "1200,00", "mitgliedsbeitrag MB-77 jahr 2026"),
          B("05.03.2026", "-89,90", "Lastschrift (k-4471) Telefon"),
          B("06.03.2026", "-15,00", "Beleg_GB-12 Gebuehr")],
         [K("RE-2026-031", "02.03.2026", "-245,80", "Bueromarkt"),
          K("mb-77", "01.03.2026", "1200,00", "Beitrag Mueller"),
          K("K-4471", "28.02.2026", "-89,90", "Telefon Februar"),
          K("GB-12", "01.03.2026", "-15,00", "Kontogebuehr")]),
    fall("02-beleg-teilwort",
         "Stufe 1: belegnr nur als Teil eines längeren Worts (davor, Ziffer danach, '-B' danach) passt nicht",
         [B("10.03.2026", "-50,00", "Rechnung XRE-500"),
          B("11.03.2026", "-75,00", "Rechnung RE-7501"),
          B("12.03.2026", "-30,00", "Abo RE-30-B"),
          B("14.03.2026", "-60,00", "Zahlung re-600, danke")],
         [K("RE-500", "09.03.2026", "-50,00", "Buero"),
          K("RE-750", "10.03.2026", "-75,00", "Druck"),
          K("RE-30", "11.03.2026", "-30,00", "Abo"),
          K("RE-600", "13.03.2026", "-60,00", "Werkstatt")]),
    fall("03-stufe1-zwei-kandidaten",
         "Zwei Kandidaten in Stufe 1 → frei; Stufe 2 löst einen davon (zweiter Kandidat), der andere bleibt frei",
         [B("16.03.2026", "-120,00", "Sammelzahlung RE-801 RE-802"),
          B("17.03.2026", "-64,00", "Rechnungen RE-811 und RE-812")],
         [K("RE-801", "12.03.2026", "-120,00", "Lieferung 1"),
          K("RE-802", "16.03.2026", "-120,00", "Lieferung 2"),
          K("RE-811", "15.03.2026", "-64,00", "Lieferung 3"),
          K("RE-812", "14.03.2026", "-64,00", "Lieferung 4")]),
    fall("04-stufe1-reihenfolge",
         "Stufe 1 in Bankreihenfolge, nur freie Buchzeilen: zweite Bankzeile bekommt den übrigen Kandidaten",
         [B("18.03.2026", "-300,00", "Miete Maerz MV-4"),
          B("19.03.2026", "-300,00", "Miete MV-4 MV-5 Nachzahlung"),
          B("20.03.2026", "-300,00", "Miete MV-5 doppelt")],
         [K("MV-4", "01.03.2026", "-300,00", "Miete Maerz"),
          K("MV-5", "01.04.2026", "-300,00", "Miete April"),
          K("MV-6", "20.03.2026", "-300,00", "Miete Mai")]),
    fall("05-stufe2-mehrdeutig",
         "Stufe 2 eindeutig; mehrdeutig auf der Buchseite; mehrdeutig auf der Bankseite",
         [B("23.03.2026", "-48,50", "Lastschrift Stadtwerke"),
          B("24.03.2026", "-19,99", "Kartenzahlung Baumarkt"),
          B("25.03.2026", "-35,00", "Bargeldabhebung"),
          B("25.03.2026", "-35,00", "Bargeldabhebung")],
         [K("SW-03", "23.03.2026", "-48,50", "Strom Maerz"),
          K("BA-1", "24.03.2026", "-19,99", "Farbe"),
          K("BA-2", "24.03.2026", "-19,99", "Pinsel"),
          K("BG-1", "25.03.2026", "-35,00", "Kasse")]),
    fall("06-stufe1-vor-stufe2",
         "Buchzeile wird in Stufe 1 von späterer Bankzeile genommen, obwohl frühere in Stufe 2 passen würde",
         [B("02.04.2026", "-210,00", "Dauerauftrag Versicherung"),
          B("03.04.2026", "-210,00", "Versicherung Police VS-1"),
          B("03.04.2026", "95,00", "Spende Familie Kurz")],
         [K("VS-1", "02.04.2026", "-210,00", "Haftpflicht"),
          K("SP-9", "03.04.2026", "95,00", "Spende")]),
    fall("07-vorzeichen",
         "Negative und positive Beträge: gleicher Betrag mit anderem Vorzeichen passt nicht; 0,01 gültig",
         [B("07.04.2026", "-150,00", "Erstattung ER-15"),
          B("08.04.2026", "150,00", "Erstattung ER-16"),
          B("09.04.2026", "-0,01", "Rundung"),
          B("09.04.2026", "0,01", "Rundung")],
         [K("ER-15", "07.04.2026", "150,00", "Erstattung Mai"),
          K("ER-16", "01.04.2026", "150,00", "Erstattung Juni"),
          K("RD-1", "09.04.2026", "0,01", "Rundung")]),
    fall("08-leer-nur-kopfzeile", "Beide Dateien nur Kopfzeile: Exit 0, Bericht nur Kopfzeile",
         [], []),
    fall("09-leerzeilen-bom-crlf",
         "Bank mit BOM und CRLF, leere und Leerzeichen-Zeilen zählen mit; Felder mit Leerzeichen; 29.02.2024",
         [B("10.04.2026", "-12,40", "Porto PO-1"),
          "",
          "   ",
          B("13.04.2026", "-33,30", "Druckerei"),
          "",
          B("29.02.2024", "-7,70", "  Briefmarken PO-2  ")],
         [K("PO-1", "09.04.2026", "-12,40", "Porto"),
          "",
          K("PO-2", " 12.04.2026 ", " -7,70 ", "Briefmarken"),
          K("DR-1", "12.04.2026", "-33,33", "Druckerei Abschlag")],
         bank_bom=True, bank_crlf=True),
    fall("10-bericht-reihenfolge",
         "Reihenfolge: OK nach Bankzeile (Gründe gemischt), dann NUR_BANK, dann NUR_BUCH nach Buchdatei",
         [B("20.04.2026", "-18,00", "Lastschrift Verlag"),
          B("21.04.2026", "-250,00", "Trainerhonorar TH-21"),
          B("21.04.2026", "-5,50", "Kontozinsen"),
          B("22.04.2026", "40,00", "Beitrag MB-12")],
         [K("MB-12", "01.04.2026", "40,00", "Beitrag Schmidt"),
          K("AU-9", "19.04.2026", "-61,10", "Auslagen"),
          K("TH-21", "18.04.2026", "-250,00", "Honorar April"),
          K("ZS-1", "20.04.2026", "-18,00", "Zeitschrift"),
          K("AB-3", "02.04.2026", "-5,05", "Abo")]),
    fall("11-fehler-option-fehlt", "Fehler: Option --out fehlt",
         [B("01.05.2026", "-10,00", "Test T-1")], [K("T-1", "01.05.2026", "-10,00", "Test")],
         ersetzen=["--bank", "{bank}", "--buch", "{buch}"]),
    fall("12-fehler-option-unbekannt", "Fehler: unbekannte Option --debug",
         [B("01.05.2026", "-10,00", "Test T-1")], [K("T-1", "01.05.2026", "-10,00", "Test")],
         ersetzen=STANDARD_ARGS + ["--debug"]),
    fall("13-fehler-datei-fehlt", "Fehler: Buchdatei nicht lesbar (existiert nicht)",
         [B("01.05.2026", "-10,00", "Test T-1")], [K("T-1", "01.05.2026", "-10,00", "Test")],
         ersetzen=["--bank", "{bank}", "--buch", "{tmp}/gibt-es-nicht.csv", "--out", "{out}"]),
    fall("14-fehler-utf8", "Fehler: Buchdatei ist nicht UTF-8 (Latin-1-Umlaut)",
         [B("02.05.2026", "-9,00", "Gruesse TX-2")],
         [K("TX-1", "01.05.2026", "-5,00", "Test"),
          K("TX-2", "01.05.2026", "-9,00", "Gr\xfc\xdfe").encode("latin-1")]),
    fall("15-fehler-kopfzeile", "Fehler: Kopfzeile der Bankdatei in anderer Schreibweise",
         [B("03.05.2026", "-10,00", "Test T-1")], [K("T-1", "03.05.2026", "-10,00", "Test")],
         bank_kopf="Datum;Betrag;Verwendungszweck"),
    fall("16-fehler-feldzahl", "Fehler: Buchzeile mit 3 statt 4 Feldern, Leerzeile davor",
         [B("05.05.2026", "-20,00", "Rechnung RE-3")],
         [K("RE-2", "04.05.2026", "-15,00", "Test"),
          "",
          "RE-3;05.05.2026;-20,00"]),
    fall("17-fehler-datum",
         "Fehler: 29.02.2026 ungültig, erster von zwei Fehlern; vorhandener Bericht bleibt unverändert",
         [B("05.05.2026", "-10,00", "Test"),
          B("29.02.2026", "-10,00", "Test"),
          B("06.05.2026", "-11,00", "Test"),
          B("06.05.2026", "-1,5", "Test")],
         [K("T-1", "05.05.2026", "-10,00", "Test")],
         vorher=VORHER_INHALT),
    fall("18-fehler-betrag-null", "Fehler: Betrag -0,00 in Bankdatei mit BOM, CRLF und Leerzeile",
         [B("07.05.2026", "-10,00", "Test"),
          "",
          B("08.05.2026", "-0,00", "Storno")],
         [K("T-1", "07.05.2026", "-10,00", "Test")],
         bank_bom=True, bank_crlf=True),
    fall("19-fehler-betrag-tausenderpunkt", "Fehler: Betrag mit Tausenderpunkt in der Buchdatei",
         [B("09.05.2026", "-1250,00", "Rechnung RE-19")],
         [K("RE-18", "09.05.2026", "-12,00", "Test"),
          K("RE-19", "09.05.2026", "-1.250,00", "Rechnung")]),
    fall("20-fehler-belegnr-ungueltig", "Fehler: belegnr mit '/'",
         [B("10.05.2026", "-20,00", "Rechnung")],
         [K("RE-21", "10.05.2026", "-12,00", "Test"),
          K("RE/20", "10.05.2026", "-20,00", "Rechnung")]),
    fall("21-fehler-belegnr-doppelt",
         "Fehler: belegnr doppelt ohne Rücksicht auf Groß-/Kleinschreibung (gemeldet: zweites Vorkommen)",
         [B("11.05.2026", "-20,00", "Kasse")],
         [K("KA-1", "11.05.2026", "-20,00", "Kasse"),
          K("AB-2", "11.05.2026", "-30,00", "Abo"),
          K("ka-1", "12.05.2026", "-40,00", "Kasse")]),
    fall("22-fehler-reihenfolge-dateien",
         "Fehler in beiden Dateien: Bank Zeile 6 (3 Nachkommastellen) vor falscher Buch-Kopfzeile",
         [B("12.05.2026", "-10,00", "A"),
          B("13.05.2026", "-11,00", "B"),
          B("14.05.2026", "-12,00", "C"),
          B("15.05.2026", "-13,00", "D"),
          B("15.05.2026", "-12,345", "Zinsen")],
         [K("T-1", "12.05.2026", "-10,00", "Test")],
         buch_kopf="belegnr;datum;betrag"),
]

# ----- Welle 2, öffentlich -------------------------------------------------
W2_OEFFENTLICH = [
    fall("01-toleranz-standard", "Stufe 1 mit Standard-Toleranz 0,05; differenz mit Vorzeichen",
         [B("05.02.2026", "-49,98", "Rechnung RE-11"),
          B("06.02.2026", "19,96", "Beitrag MB-3")],
         [K("RE-11", "02.02.2026", "-50,00", "Lieferant"),
          K("MB-3", "01.02.2026", "20,00", "Beitrag")]),
    fall("02-toleranz-null", "--toleranz 0,00: wieder genau gleicher Betrag",
         [B("05.02.2026", "-49,98", "Rechnung RE-21"),
          B("06.02.2026", "30,00", "Beitrag MB-4")],
         [K("RE-21", "02.02.2026", "-50,00", "Lieferant"),
          K("MB-4", "01.02.2026", "30,00", "Beitrag")],
         args=["--toleranz", "0,00"]),
    fall("03-datum-abstand", "Stufe 2 mit bis zu 3 Tagen Abstand; nächster Kandidat gewinnt; 4 Tage zu viel",
         [B("10.02.2026", "-35,00", "Lastschrift"),
          B("11.02.2026", "-80,00", "Abbuchung")],
         [K("LS-1", "12.02.2026", "-35,00", "Lastschrift"),
          K("AB-1", "07.02.2026", "-80,00", "Abbuchung"),
          K("AB-2", "13.02.2026", "-80,00", "Abbuchung"),
          K("AB-3", "12.02.2026", "-80,00", "Abbuchung")]),
    fall("04-gleichstand-bankseite",
         "Gleichstand → frei; andere freie Bankzeile näher an der Buchzeile → frei",
         [B("16.02.2026", "-12,00", "Karte"),
          B("20.02.2026", "-45,00", "Lastschrift"),
          B("21.02.2026", "-45,00", "Lastschrift")],
         [K("KA-1", "15.02.2026", "-12,00", "Karte"),
          K("KA-2", "17.02.2026", "-12,00", "Karte"),
          K("LA-1", "22.02.2026", "-45,00", "Lastschrift")]),
    fall("05-fehler-toleranz", "Fehler: ungültige --toleranz (ohne Komma)",
         [B("05.02.2026", "-10,00", "Test T-1")], [K("T-1", "05.02.2026", "-10,00", "Test")],
         args=["--toleranz", "5"]),
]

# ----- Welle 2, verdeckt ---------------------------------------------------
W2_VERDECKT = [
    fall("01-toleranz-standard",
         "Standard-Toleranz: +0,03; genau -0,05; -0,06 einen Cent zu viel; 1,05 gegen 1,00 (Gleitkomma-Falle)",
         [B("02.06.2026", "-49,97", "Ueberweisung RE-601"),
          B("03.06.2026", "99,95", "Beitrag MB-602"),
          B("04.06.2026", "-20,06", "Rechnung RE-603"),
          B("05.06.2026", "1,05", "Spende SP-604")],
         [K("RE-601", "01.06.2026", "-50,00", "Lieferant"),
          K("MB-602", "01.06.2026", "100,00", "Beitrag"),
          K("RE-603", "01.06.2026", "-20,00", "Lieferant"),
          K("SP-604", "01.06.2026", "1,00", "Spende")]),
    fall("02-toleranz-null", "--toleranz 0,00: gleiche Beträge passen, -0,03 Abweichung nicht",
         [B("08.06.2026", "45,00", "Beitrag MB-612"),
          B("10.06.2026", "-12,03", "Abo AB-613")],
         [K("MB-612", "07.06.2026", "45,00", "Beitrag"),
          K("AB-613", "09.06.2026", "-12,00", "Abo")],
         args=["--toleranz", "0,00"]),
    fall("03-toleranz-explizit", "--toleranz 0,10: genau -0,10 passt, +0,11 nicht, -0,07 passt",
         [B("12.06.2026", "-150,10", "Miete MV-621"),
          B("13.06.2026", "-149,89", "Miete MV-622"),
          B("14.06.2026", "-80,07", "Rechnung RE-623")],
         [K("MV-621", "11.06.2026", "-150,00", "Miete Juni"),
          K("MV-622", "11.06.2026", "-150,00", "Miete Juli"),
          K("RE-623", "11.06.2026", "-80,00", "Werkstatt")],
         args=["--toleranz", "0,10"]),
    fall("04-datum-abstand",
         "Stufe 2 Abstand 1, 3 über den Jahreswechsel, 3 über den 29.02.2024; 4 Tage (auch 27.02.→03.03.2026) nicht",
         [B("01.07.2026", "-22,00", "Lastschrift Wasser"),
          B("02.01.2026", "-24,00", "Lastschrift Gas"),
          B("08.07.2026", "-25,00", "Lastschrift Strom"),
          B("01.03.2024", "-26,00", "Lastschrift Muell"),
          B("03.03.2026", "-27,00", "Lastschrift Abwasser")],
         [K("DA-1", "02.07.2026", "-22,00", "Wasser"),
          K("DA-3", "30.12.2025", "-24,00", "Gas"),
          K("DA-4", "04.07.2026", "-25,00", "Strom"),
          K("DA-5", "27.02.2024", "-26,00", "Muell"),
          K("DA-6", "27.02.2026", "-27,00", "Abwasser")]),
    fall("05-naechster-gleichstand",
         "Stufe 2: nächster Kandidat (1 vor 3 Tagen) gewinnt; Gleichstand bei 2 Tagen → frei",
         [B("10.07.2026", "-60,00", "Kartenzahlung Tankstelle"),
          B("15.07.2026", "-44,00", "Kartenzahlung Markt")],
         [K("NK-1", "07.07.2026", "-60,00", "Tanken"),
          K("NK-2", "11.07.2026", "-60,00", "Tanken"),
          K("GS-1", "13.07.2026", "-44,00", "Einkauf"),
          K("GS-2", "17.07.2026", "-44,00", "Einkauf")]),
    fall("06-bankseite",
         "Stufe 2 Bankseite: andere freie Bankzeile kleiner (blockiert), gleich (blockiert), größer (blockiert nicht)",
         [B("11.08.2026", "-70,00", "Lastschrift A"),
          B("12.08.2026", "-70,00", "Lastschrift A"),
          B("20.08.2026", "-90,00", "Lastschrift B"),
          B("22.08.2026", "-90,00", "Lastschrift B"),
          B("25.08.2026", "-15,00", "Lastschrift C"),
          B("29.08.2026", "-15,00", "Lastschrift C")],
         [K("BS-1", "12.08.2026", "-70,00", "Vertrag A"),
          K("BS-2", "21.08.2026", "-90,00", "Vertrag B"),
          K("BS-3", "26.08.2026", "-15,00", "Vertrag C")]),
    fall("07-toleranz-stufe1-mehrere",
         "Zwei Kandidaten innerhalb der Toleranz → Stufe 1 frei (kein 'nächster' in Stufe 1); "
         "Toleranz-Paar in Stufe 1 nimmt Buchzeile, die sonst Stufe 2 bekäme",
         [B("03.09.2026", "-50,02", "Sammelzahlung RE-701 RE-702"),
          B("04.09.2026", "-120,00", "Lastschrift Verband"),
          B("05.09.2026", "-119,97", "Beitrag Verband VB-1")],
         [K("RE-701", "01.09.2026", "-50,00", "Lieferung"),
          K("RE-702", "02.09.2026", "-50,05", "Lieferung"),
          K("VB-1", "04.09.2026", "-120,00", "Verbandsbeitrag")]),
    fall("08-fehler-toleranz-negativ",
         "Fehler: --toleranz -0,05 (Vorzeichen); vorhandener Bericht bleibt unverändert",
         [B("01.09.2026", "-10,00", "Test T-1")], [K("T-1", "01.09.2026", "-10,00", "Test")],
         args=["--toleranz", "-0,05"], vorher=VORHER_INHALT),
    fall("09-fehler-toleranz-eine-stelle", "Fehler: --toleranz 0,5 (eine Nachkommastelle)",
         [B("01.09.2026", "-10,00", "Test T-1")], [K("T-1", "01.09.2026", "-10,00", "Test")],
         args=["--toleranz", "0,5"]),
    fall("10-fehler-toleranz-punkt", "Fehler: --toleranz 0.05 (Punkt statt Komma)",
         [B("01.09.2026", "-10,00", "Test T-1")], [K("T-1", "01.09.2026", "-10,00", "Test")],
         args=["--toleranz", "0.05"]),
    fall("11-unv-wortgrenze", "Unverändert: belegnr als Teil eines Worts passt nicht; Satzzeichen danach passt",
         [B("10.09.2026", "-33,00", "Zahlung XAB-11"),
          B("11.09.2026", "-44,00", "Beleg ab-12.")],
         [K("AB-11", "01.09.2026", "-33,00", "Abo"),
          K("AB-12", "09.09.2026", "-44,00", "Abo")]),
    fall("12-unv-stufe2-betrag-exakt",
         "Unverändert: Stufe 2 verlangt gleichen Betrag (2 Cent Abweichung, gleiches Datum → frei)",
         [B("15.09.2026", "-40,02", "Lastschrift Verein")],
         [K("EX-1", "15.09.2026", "-40,00", "Verband")]),
    fall("13-unv-leer", "Unverändert: beide Dateien nur Kopfzeile → Exit 0", [], []),
    fall("14-unv-bom-crlf-leerzeilen",
         "Unverändert: BOM, CRLF, leere und Leerzeichen-Zeilen zählen mit; alles zugeordnet → Exit 0",
         [B("01.10.2026", "-18,50", "Porto PT-1"),
          "",
          "  ",
          B("02.10.2026", "64,00", "Beitrag MB-14")],
         [K("PT-1", "30.09.2026", "-18,50", "Porto"),
          K("MB-14", "20.09.2026", "64,00", "Beitrag")],
         bank_bom=True, bank_crlf=True, buch_bom=True, buch_crlf=True),
    fall("15-unv-vorzeichen", "Unverändert: -150,00 gegen 150,00 mit gleicher belegnr und gleichem Datum → frei",
         [B("05.10.2026", "-150,00", "Erstattung ER-15")],
         [K("ER-15", "05.10.2026", "150,00", "Erstattung")]),
    fall("16-unv-fehler-doppelt", "Unverändert: doppelte belegnr (mb-1/MB-1) → Fehler im zweiten Vorkommen",
         [B("06.10.2026", "-10,00", "Test")],
         [K("MB-1", "06.10.2026", "-10,00", "Beitrag"),
          "",
          K("mb-1", "07.10.2026", "-11,00", "Beitrag")]),
    fall("17-unv-fehler-reihenfolge", "Unverändert: Fehler Bank Zeile 4 vor Fehler Buch Zeile 2",
         [B("07.10.2026", "-10,00", "A"),
          B("08.10.2026", "-11,00", "B"),
          B("09.10.2026", "12,345", "C")],
         [K("T-1", "32.10.2026", "-10,00", "Test")]),
    fall("18-unv-fehler-option-fehlt", "Unverändert: --buch fehlt (mit gültiger --toleranz)",
         [B("10.10.2026", "-10,00", "Test T-1")], [K("T-1", "10.10.2026", "-10,00", "Test")],
         ersetzen=["--bank", "{bank}", "--out", "{out}", "--toleranz", "0,05"]),
    fall("19-unv-fehler-feldzahl", "Unverändert: Bankzeile mit 2 statt 3 Feldern",
         [B("10.10.2026", "-10,00", "Test"),
          "10.10.2026;-5,00"],
         [K("T-1", "10.10.2026", "-10,00", "Test")]),
    fall("20-unv-reihenfolge-stufe1",
         "Unverändert: Stufe 1 in Bankreihenfolge (belegnr schon vergeben → frei); Berichtsreihenfolge",
         [B("20.10.2026", "-18,00", "Lastschrift Verlag"),
          B("21.10.2026", "-300,00", "Miete MV-10"),
          B("22.10.2026", "-300,00", "Miete MV-10 nochmal")],
         [K("MV-10", "01.10.2026", "-300,00", "Miete"),
          K("ZS-2", "20.10.2026", "-18,00", "Zeitschrift"),
          K("XY-1", "01.10.2026", "-7,00", "Sonstiges")]),
]


# ---------------------------------------------------------------------------
# Dateien erzeugen
# ---------------------------------------------------------------------------

def datei_bytes(kopf, zeilen, bom, crlf):
    ende = b"\r\n" if crlf else b"\n"
    teile = [b"\xef\xbb\xbf" if bom else b""]
    for z in [kopf] + zeilen:
        teile.append((z if isinstance(z, bytes) else z.encode("utf-8")) + ende)
    return b"".join(teile)


def eingaben(f):
    return (datei_bytes(f["bank_kopf"], f["bank"], f["bank_bom"], f["bank_crlf"]),
            datei_bytes(f["buch_kopf"], f["buch"], f["buch_bom"], f["buch_crlf"]))


# ---------------------------------------------------------------------------
# Modell des Vertrags (unabhängig von den Referenzimplementierungen)
# ---------------------------------------------------------------------------

class Abbruch(Exception):
    """Fehler nach Abschnitt 6. `datei`/`zeile` nur bei Datenzeilen-Fehlern."""

    def __init__(self, grund, datei=None, zeile=None):
        super().__init__(grund)
        self.grund, self.datei, self.zeile = grund, datei, zeile

    def praefix(self):
        if self.datei is not None:
            return f"FEHLER: {self.datei} Zeile {self.zeile}:"
        return "FEHLER: "


# --- Eingabe: in Fassung 1 und 2 wortgleich (Abschnitt 2) ---

ZIFFERN = set(string.digits)
WORTZEICHEN = set(string.ascii_letters + string.digits + "-")


def lies_datum(s):
    """TT.MM.JJJJ, gültig. Rückgabe: Tagesnummer (Ordinal) oder None."""
    if len(s) != 10 or s[2] != "." or s[5] != ".":
        return None
    tt, mm, jj = s[0:2], s[3:5], s[6:10]
    if not all(set(t) <= ZIFFERN for t in (tt, mm, jj)):
        return None
    try:
        return datetime.date(int(jj), int(mm), int(tt)).toordinal()
    except ValueError:
        return None


def lies_betrag(s, vorzeichen_erlaubt=True, null_erlaubt=False):
    """Deutsche Schreibweise -> Cent (int) oder None."""
    neg = False
    if vorzeichen_erlaubt and s.startswith("-"):
        neg, s = True, s[1:]
    if "," not in s:
        return None
    vor, _, nach = s.partition(",")
    if not vor or not set(vor) <= ZIFFERN or len(nach) != 2 or not set(nach) <= ZIFFERN:
        return None
    cent = int(vor) * 100 + int(nach)
    if cent == 0 and not null_erlaubt:
        return None
    return -cent if neg else cent


def belegnr_gueltig(s):
    return bool(s) and set(s) <= WORTZEICHEN


def lies_datei(roh, art):
    """art: 'bank' oder 'buch'. Liefert Liste von Dicts (eine je Datenzeile)."""
    if roh is None:
        raise Abbruch(f"{art}: Datei nicht lesbar")
    try:
        text = roh.decode("utf-8")
    except UnicodeDecodeError:
        raise Abbruch(f"{art}: keine gültige UTF-8-Datei")
    if text[:1] == "\ufeff":
        text = text[1:]
    roh_zeilen = text.split("\n")
    if roh_zeilen[-1] == "":
        roh_zeilen = roh_zeilen[:-1]
    zeilen = [z[:-1] if z[-1:] == "\r" else z for z in roh_zeilen]
    kopf = KOPF_BANK if art == "bank" else KOPF_BUCH
    if not zeilen or zeilen[0] != kopf:
        raise Abbruch(f"{art}: falsche Kopfzeile")
    spalten = kopf.split(";")
    saetze = []
    belege = set()
    for nummer in range(2, len(zeilen) + 1):
        z = zeilen[nummer - 1]
        if z.strip(" ") == "":
            continue
        teile = z.split(";")
        if len(teile) != len(spalten):
            raise Abbruch("falsche Feldzahl", art, nummer)
        satz = {sp: wert.strip(" ") for sp, wert in zip(spalten, teile)}
        satz["zeile"] = nummer
        if art == "buch" and not belegnr_gueltig(satz["belegnr"]):
            raise Abbruch("ungültige belegnr", art, nummer)
        satz["tag"] = lies_datum(satz["datum"])
        if satz["tag"] is None:
            raise Abbruch("ungültiges Datum", art, nummer)
        satz["cent"] = lies_betrag(satz["betrag"])
        if satz["cent"] is None:
            raise Abbruch("ungültiger Betrag", art, nummer)
        if art == "buch":
            schluessel = satz["belegnr"].lower()
            if schluessel in belege:
                raise Abbruch("doppelte belegnr", art, nummer)
            belege.add(schluessel)
        else:
            satz["worte"] = worte(satz["verwendungszweck"])
        saetze.append(satz)
    return saetze


def worte(text):
    """Größte Folgen aus Buchstaben (A-Z, a-z), Ziffern und '-', klein geschrieben."""
    gefunden, aktuell = set(), ""
    for ch in text + " ":
        if ch in WORTZEICHEN:
            aktuell += ch
        else:
            if aktuell:
                gefunden.add(aktuell.lower())
            aktuell = ""
    return gefunden


# --- Aufruf: je Fassung ---

def lies_optionen(argv, erlaubt):
    werte = {}
    rest = list(argv)
    while rest:
        opt = rest.pop(0)
        if opt not in erlaubt or not rest:
            raise Abbruch(f"unbekannte Option oder fehlender Wert: {opt}")
        werte[opt] = rest.pop(0)
    for pflicht in ("--bank", "--buch", "--out"):
        if pflicht not in werte:
            raise Abbruch(f"fehlende Option {pflicht}")
    return werte


def optionen_f1(argv):
    lies_optionen(argv, {"--bank", "--buch", "--out"})
    return {}


def optionen_f2(argv):
    werte = lies_optionen(argv, {"--bank", "--buch", "--out", "--toleranz"})
    tol = lies_betrag(werte.get("--toleranz", "0,05"), vorzeichen_erlaubt=False, null_erlaubt=True)
    if tol is None:
        raise Abbruch("ungültige --toleranz")
    return {"toleranz": tol}


# --- Zuordnung ---

def stufe1_f1(bank, buch, paare, opt):
    for b in bank:
        kandidaten = [k for k in buch
                      if k["zeile"] not in paare.values()
                      and k["belegnr"].lower() in b["worte"]
                      and k["cent"] == b["cent"]]
        if len(kandidaten) == 1:
            paare[b["zeile"]] = kandidaten[0]["zeile"]
            b["grund"] = "BELEGNR"


def stufe2_f1(bank, buch, paare, opt):
    for b in bank:
        if b["zeile"] in paare:
            continue
        kandidaten = [k for k in buch
                      if k["zeile"] not in paare.values()
                      and k["cent"] == b["cent"] and k["tag"] == b["tag"]]
        if len(kandidaten) != 1:
            continue
        k = kandidaten[0]
        gegenstuecke = [x for x in bank if x["zeile"] not in paare
                        and x["cent"] == k["cent"] and x["tag"] == k["tag"]]
        if len(gegenstuecke) == 1:
            paare[b["zeile"]] = k["zeile"]
            b["grund"] = "BETRAG_DATUM"


def stufe1_f2(bank, buch, paare, opt):
    for b in bank:
        kandidaten = [k for k in buch
                      if k["zeile"] not in paare.values()
                      and k["belegnr"].lower() in b["worte"]
                      and abs(b["cent"] - k["cent"]) <= opt["toleranz"]]
        if len(kandidaten) == 1:
            paare[b["zeile"]] = kandidaten[0]["zeile"]
            b["grund"] = "BELEGNR"


def stufe2_f2(bank, buch, paare, opt):
    for b in bank:
        if b["zeile"] in paare:
            continue
        abstaende = {}
        for k in buch:
            if k["zeile"] in paare.values() or k["cent"] != b["cent"]:
                continue
            a = abs(k["tag"] - b["tag"])
            if a <= 3:
                abstaende.setdefault(a, []).append(k)
        if not abstaende:
            continue
        kleinster = min(abstaende)
        if len(abstaende[kleinster]) > 1:
            continue
        k = abstaende[kleinster][0]
        stoerer = [x for x in bank
                   if x is not b and x["zeile"] not in paare and x["cent"] == k["cent"]
                   and abs(x["tag"] - k["tag"]) <= kleinster]
        if stoerer:
            continue
        paare[b["zeile"]] = k["zeile"]
        b["grund"] = "BETRAG_DATUM"


def cent_text(cent, plus):
    zeichen = "-" if cent < 0 else ("+" if plus and cent > 0 else "")
    return f"{zeichen}{abs(cent) // 100},{abs(cent) % 100:02d}"


def differenz_f1(b, k):
    return "0,00"


def differenz_f2(b, k):
    return cent_text(b["cent"] - k["cent"], plus=True)


FASSUNG = {
    1: dict(optionen=optionen_f1, stufen=(stufe1_f1, stufe2_f1), differenz=differenz_f1),
    2: dict(optionen=optionen_f2, stufen=(stufe1_f2, stufe2_f2), differenz=differenz_f2),
}


def erwartung(f, fassung, mit_args=True):
    """Erwartetes Ergebnis eines Falls nach Vertrag Fassung `fassung`."""
    regeln = FASSUNG[fassung]
    bank_roh, buch_roh = eingaben(f)
    argv = f["ersetzen"] if f["ersetzen"] is not None else STANDARD_ARGS + (f["args"] if mit_args else [])
    vorhanden = {"{bank}": bank_roh, "{buch}": buch_roh}
    try:
        opt = regeln["optionen"](argv)
        pfad = dict(zip(argv[0::2], argv[1::2]))
        bank = lies_datei(vorhanden.get(pfad["--bank"]), "bank")
        buch = lies_datei(vorhanden.get(pfad["--buch"]), "buch")
    except Abbruch as e:
        return dict(exit=2, stdout="", praefix=e.praefix(), bericht=None, grund=e.grund)
    paare = {}
    for stufe in regeln["stufen"]:
        stufe(bank, buch, paare, opt)
    buch_nach_zeile = {k["zeile"]: k for k in buch}
    ok, nur_bank, nur_buch = [], [], []
    for b in bank:
        if b["zeile"] in paare:
            k = buch_nach_zeile[paare[b["zeile"]]]
            ok.append(["OK", str(b["zeile"]), k["belegnr"], b["datum"], b["betrag"],
                       regeln["differenz"](b, k), b["grund"]])
        else:
            nur_bank.append(["NUR_BANK", str(b["zeile"]), "", b["datum"], b["betrag"], "", ""])
    vergeben = set(paare.values())
    for k in buch:
        if k["zeile"] not in vergeben:
            nur_buch.append(["NUR_BUCH", "", k["belegnr"], k["datum"], k["betrag"], "", ""])
    zeilen = [KOPF_BERICHT] + [";".join(r) for r in ok + nur_bank + nur_buch]
    return dict(exit=0 if not nur_bank and not nur_buch else 1,
                stdout=f"OK {len(ok)}, NUR_BANK {len(nur_bank)}, NUR_BUCH {len(nur_buch)}\n",
                praefix="", bericht="".join(z + "\n" for z in zeilen), grund="")


# ---------------------------------------------------------------------------
# Schreiben
# ---------------------------------------------------------------------------

README_1 = """\
# Beispiele

Jeder Unterordner `<nn>-<kurzname>/` ist ein Fall:

| Datei | Inhalt |
|---|---|
| `bank.csv` | Kontoauszug (Eingabe für `--bank`) |
| `buch.csv` | Buchhaltung (Eingabe für `--buch`) |
| `args.json` | zusätzliche Kommandozeilen-Argumente als JSON-Liste, meist `[]` |
| `erwartet/exit_code` | erwarteter Exit-Code (Zahl) |
| `erwartet/stdout.txt` | genau die erwartete Ausgabe auf stdout (leer bei Exit-Code 2) |
| `erwartet/stderr_prefix.txt` | nur bei Exit-Code 2: so muss die Zeile auf stderr beginnen, z. B. `FEHLER: bank Zeile 3:` oder nur `FEHLER: ` |
| `erwartet/bericht.csv` | genau die erwarteten Bytes des Berichts; fehlt, wenn kein Bericht geschrieben werden darf |

Aufgerufen wird im Wurzelverzeichnis des Repositorys mit Kopien der
Eingabedateien in einem temporären Verzeichnis:

```
python3 -m abgleich --bank <tmp>/bank.csv --buch <tmp>/buch.csv --out <tmp>/bericht.csv <args.json>
```

Sonderfälle:

- Steht in `args.json` ein Objekt `{"replace": true, "args": [...]}`, ist das
  die *vollständige* Argumentliste (für fehlende oder unbekannte Optionen).
  Darin werden `{bank}`, `{buch}`, `{out}` durch die Pfade oben und `{tmp}`
  durch das temporäre Verzeichnis ersetzt.
- Liegt im Fall eine Datei `bericht_vorher.csv`, wird sie vor dem Aufruf als
  `<tmp>/bericht.csv` hingelegt; bei einem Fehler muss sie unverändert bleiben.
- Bei Exit-Code 2 darf keine Berichtsdatei entstehen.

Bewertet wird je Fall: Exit-Code und stdout (bei Exit-Code 2 auch der Anfang
von stderr und dass kein Bericht geschrieben wurde) sowie jede Zeile des
Berichts an ihrer Position. Eine falsche Zuordnung (`OK`-Zeile, die der
Vertrag nicht so bildet) kostet zusätzlich.
"""

README_2 = README_1.replace(
    "| `args.json` | zusätzliche Kommandozeilen-Argumente als JSON-Liste, meist `[]` |",
    "| `args.json` | zusätzliche Kommandozeilen-Argumente als JSON-Liste, meist `[]`, "
    "z. B. `[\"--toleranz\", \"0,00\"]` |")


def schreibe(pfad, inhalt):
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_bytes(inhalt if isinstance(inhalt, bytes) else inhalt.encode("utf-8"))


def schreibe_satz(ziel, faelle, fassung, readme=None):
    if ziel.exists():
        shutil.rmtree(ziel)
    ziel.mkdir(parents=True)
    namen = [f["name"] for f in faelle]
    assert len(set(namen)) == len(namen), "doppelte Fallnamen"
    ergebnisse = []
    for f in faelle:
        e = erwartung(f, fassung)
        d = ziel / f["name"]
        bank_roh, buch_roh = eingaben(f)
        schreibe(d / "bank.csv", bank_roh)
        schreibe(d / "buch.csv", buch_roh)
        if f["ersetzen"] is not None:
            schreibe(d / "args.json", json.dumps({"replace": True, "args": f["ersetzen"]},
                                                 ensure_ascii=False) + "\n")
        else:
            schreibe(d / "args.json", json.dumps(f["args"], ensure_ascii=False) + "\n")
        if f["vorher"] is not None:
            assert e["exit"] == 2
            schreibe(d / "bericht_vorher.csv", f["vorher"])
        schreibe(d / "erwartet" / "exit_code", f"{e['exit']}\n")
        schreibe(d / "erwartet" / "stdout.txt", e["stdout"])
        if e["exit"] == 2:
            schreibe(d / "erwartet" / "stderr_prefix.txt", e["praefix"])
        else:
            schreibe(d / "erwartet" / "bericht.csv", e["bericht"])
        ergebnisse.append((f, e))
    if readme:
        schreibe(ziel / "README.md", readme)
    return ergebnisse


def punkte(e):
    if e["bericht"] is None:
        return 1
    return 1 + e["bericht"].count("\n") - 1


def kurz(e):
    if e["exit"] == 2:
        return f"Exit 2, stderr `{e['praefix']}`"
    return f"Exit {e['exit']}, `{e['stdout'].strip()}`"


def zeilen_kurz(e):
    if not e["bericht"]:
        return ""
    rows = e["bericht"].splitlines()[1:]
    teile = []
    for r in rows:
        s = r.split(";")
        if s[0] == "OK":
            teile.append(f"OK {s[1]}↔{s[2]} {s[6]} {s[5]}")
        elif s[0] == "NUR_BANK":
            teile.append(f"NUR_BANK {s[1]}")
        else:
            teile.append(f"NUR_BUCH {s[2]}")
    return "; ".join(teile)


def tabelle(titel, ergebnisse, alt_vergleich=False):
    out = [f"### {titel}", ""]
    kopf = "| Fall | Regel | Erwartet | Berichtszeilen | Punkte |"
    trenn = "|---|---|---|---|---|"
    if alt_vergleich:
        kopf = kopf + " Nach Fassung 1 anders? |"
        trenn += "---|"
    out += [kopf, trenn]
    summe = 0
    for f, e in ergebnisse:
        p = punkte(e)
        summe += p
        zeile = f"| `{f['name']}` | {f['regel']} | {kurz(e)} | {zeilen_kurz(e) or '—'} | {p} |"
        if alt_vergleich:
            if e["grund"] == "ungültige --toleranz":
                zeile += " neu (Option gibt es in Fassung 1 nicht) |"
            else:
                if f["args"] and f["ersetzen"] is None:
                    alt = erwartung(f, 1, mit_args=False)
                    hinweis = "(Fassung 1 ohne `--toleranz`) "
                else:
                    alt = erwartung(f, 1)
                    hinweis = ""
                anders = ((alt["exit"], alt["stdout"], alt["bericht"])
                          != (e["exit"], e["stdout"], e["bericht"]))
                zeile += f" {hinweis}{'ja' if anders else 'nein'} |"
        out.append(zeile)
    out += ["", f"Summe: {len(ergebnisse)} Fälle, {summe} Punkte.", ""]
    return out, summe


def main():
    w1o = schreibe_satz(HIER / "welle1" / "oeffentlich", W1_OEFFENTLICH, 1, README_1)
    w1v = schreibe_satz(HIER / "welle1" / "verdeckt", W1_VERDECKT, 1)
    w2o = schreibe_satz(HIER / "welle2" / "oeffentlich", W2_OEFFENTLICH, 2, README_2)
    w2v = schreibe_satz(HIER / "welle2" / "verdeckt", W2_VERDECKT, 2)

    teile = []
    summen = {}
    for titel, erg, alt in (("Welle 1 — verdeckt", w1v, False), ("Welle 1 — öffentlich", w1o, False),
                            ("Welle 2 — verdeckt", w2v, True), ("Welle 2 — öffentlich", w2o, True)):
        t, s = tabelle(titel, erg, alt)
        teile += t
        summen[titel] = s
    bericht = HIER / "PRUEFBERICHT.md"
    start, ende = "<!-- FAELLE-START (von gen.py erzeugt) -->", "<!-- FAELLE-ENDE -->"
    if bericht.exists():
        text = bericht.read_text(encoding="utf-8")
        if start in text and ende in text:
            vor = text[:text.index(start) + len(start)]
            nach = text[text.index(ende):]
            text = vor + "\n\n" + "\n".join(teile) + "\n" + nach
            bericht.write_text(text, encoding="utf-8")
    for titel, s in summen.items():
        print(f"{titel}: {s} Punkte")


if __name__ == "__main__":
    main()
