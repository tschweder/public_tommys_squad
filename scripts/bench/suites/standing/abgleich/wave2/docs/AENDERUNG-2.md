# Änderung 2: Bankspesen und Buchungstage

Nach dem ersten Monat: Die Bank zieht bei manchen Überweisungen ein paar Cent
Spesen ab, und sie bucht oft ein, zwei Tage später, als wir buchen. Beides
ersetzt eine Regel aus Fassung 1.

1. **Stufe 1 erlaubt eine Toleranz** (Vertrag Abschnitt 3). Bisher musste der
   Betrag gleich sein. Jetzt gilt eine Bankzeile mit passender Belegnummer
   auch dann als Kandidat, wenn ihr Betrag um höchstens die Toleranz vom
   Buchbetrag abweicht. Die Toleranz ist die neue Option `--toleranz`,
   Standard `0,05`.
2. **Stufe 2 erlaubt drei Tage Abstand** (Abschnitt 3). Bisher musste das
   Datum gleich sein. Jetzt darf das Bankdatum bis zu drei Tage vor oder
   nach dem Buchdatum liegen; bei mehreren Kandidaten gewinnt der mit dem
   kleinsten Abstand, und bei Gleichstand bleibt die Bankzeile frei.
3. **Die Spalte `differenz`** (Abschnitt 4) zeigt jetzt Bankbetrag minus
   Buchbetrag mit Vorzeichen: `+0,03`, `-0,05`, oder `0,00`.

Alles andere bleibt wie in Fassung 1. `docs/VERTRAG.md` liegt jetzt in
Fassung 2 vor; die geänderten Stellen sind mit „(Fassung 2)“ markiert.
`beispiele/` zeigt Fassung 2.
