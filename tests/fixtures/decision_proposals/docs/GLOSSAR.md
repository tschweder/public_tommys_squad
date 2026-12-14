# Glossar

Die Begriffe dieses Projekts, so wie der Auftraggeber sie verwendet. Im Code,
in Tests und in der Anleitung heißen die Dinge so wie hier.

| Begriff | Bedeutung |
|---|---|
| **Beleg** | Eine Datei im Eingangsordner: eine Rechnung oder Gutschrift als XML oder PDF. |
| **Belegart** | ER Eingangsrechnung, EG Eingangsgutschrift, AR Ausgangsrechnung, AG Ausgangsgutschrift. Ergibt sich aus Richtung und Rechnung/Gutschrift. |
| **Mandant** | Das Unternehmen, für das gebucht wird. Seine UID steht in der Regeldatei und entscheidet die Richtung. |
| **Partner** | Der andere Beteiligte des Belegs: bei Eingangsbelegen der Aussteller, bei Ausgangsbelegen der Empfänger. Steht in der Regeldatei mit Personenkonto und Sachkonto. |
| **Regeldatei** | `regeln.json` eines Mandanten: Partner, Konten, Stichworte, Steuercodes, Zahlungsziele. Vom Buchhalter gepflegt. |
| **Steuerfall** | Wie die Steuer einer Zeile behandelt wird: Vorsteuer, Umsatzsteuer, steuerfrei, innergemeinschaftlicher Erwerb, Reverse Charge. |
| **Steuerzeile** | Netto und Steuer eines Steuersatzes, wie der Beleg sie zusammenfasst. |
| **Position** | Eine Zeile der Rechnung mit Text, Netto und Steuersatz. Nur XML-Belege haben Positionen. |
| **Splitbuchung** | Ein Beleg, der mehrere Buchungszeilen ergibt (je Sachkonto und Steuersatz). |
| **Buchungszeile** | Eine Zeile in `buchungen.csv`. |
| **unklar** | Ein Beleg, den das Werkzeug nicht sicher buchen kann. Er steht mit genau einem Grund in `unklar.csv` und nie in `buchungen.csv`. |
| **Grund** | Der Code in `unklar.csv`, der sagt, warum ein Beleg unklar ist. |
| **Zahlungsvorschlag** | `zahlungen.csv`: je gebuchter Eingangsrechnung IBAN, Betrag, Fälligkeit und Skonto. |
| **Hinweis** | Der Code in `zahlungen.csv`, der sagt, was mit der IBAN nicht stimmt. Ein Hinweis macht einen Beleg nicht unklar. |
| **Periodensperre** | Der Tag, bis zu dem die Buchungsperioden abgeschlossen sind (`gesperrt_bis`). |
| **Nachlass, Zuschlag** | Ein Betrag, der das Netto eines Steuersatzes für den ganzen Beleg mindert oder erhöht. |
| **UID** | Umsatzsteuer-Identifikationsnummer. |
| **Rest** | Der Cent-Betrag, der beim Verteilen auf mehrere Zeilen durch Rundung übrig bleibt. |
