# Änderung 2: anders runden, Februar wie 30 Tage

Nach der ersten Jahresabrechnung habe ich zwei Dinge mit meiner Bank und
meinem Steuerberater abgestimmt. Beide ersetzen eine Regel aus Fassung 1.

1. **Im Zinsplan wird nur am Ende gerundet** (Vertrag Abschnitt 5). Bisher
   wurde jede Periode für sich gerundet; die Summe der Zeilen wich dadurch um
   ein paar Cent vom Zins für den ganzen Zeitraum ab. Ab jetzt ist der Zins
   einer Zeile die Differenz der gerundeten kumulierten Zinsen, sodass die
   Summe der Zeilen immer gleich dem gerundeten Gesamtzins ist.
2. **`30/360` behandelt das Monatsende des Februars wie den 30.**
   (Abschnitt 2.1). Meine Bank rechnet so; vom 28.02.2025 bis 31.03.2025 sind
   es jetzt 30 Tage statt 32.

Alles andere bleibt wie in Fassung 1. `docs/VERTRAG.md` liegt jetzt in
Fassung 2 vor; die geänderten Stellen sind dort mit „(Fassung 2)“ markiert.
`beispiele/faelle.json` zeigt Fassung 2.
