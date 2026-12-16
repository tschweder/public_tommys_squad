# Änderung 2: Ende exklusiv, Öffnungszeiten

Nach den ersten Wochen zwei Dinge, beide ändern Regeln aus Fassung 1.

1. **Das Ende einer Buchung ist exklusiv** (Vertrag Abschnitt 4). Bisher
   überschnitten sich 09:00–10:00 und 10:00–11:00. Das hat bei uns jede
   zweite Folgebuchung abgelehnt. Ab jetzt überschneiden sich zwei Buchungen
   nur, wenn sie eine echte gemeinsame Zeitspanne haben.
2. **Buchungen nur zu Öffnungszeiten.** Das Haus ist von 07:00 bis 22:00
   offen. Eine Buchung, die davor beginnt oder danach endet, wird mit dem
   neuen Status 422 und dem Code `AUSSERHALB` abgelehnt.

Alles andere bleibt wie in Fassung 1. `docs/VERTRAG.md` liegt jetzt in
Fassung 2 vor; die geänderten Stellen sind mit „(Fassung 2)“ markiert.
`beispiele/ablauf.json` zeigt Fassung 2.
