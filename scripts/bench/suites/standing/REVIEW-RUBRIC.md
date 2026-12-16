# Reviewer-Rubrik (festgelegt am 2026-12-09, vor dem ersten bezahlten Lauf)

Ein Reviewer-Durchgang pro Task: eine eigene `claude -p --bare`-Sitzung
(claude-opus-5-5, Effort high, **keine Tools**), die die Task-Beschreibung und
alle Ergebnis-Diffs dieser Task bekommt (beide Arme, alle Wiederholungen), in
zufälliger Reihenfolge, nur mit Kennungen `R1…Rn`. Die Zuordnung Kennung → Arm
liegt in `review-key.json`, die der Reviewer nie sieht. Gezeigt wird nur der
Diff gegen den Seed (`git diff`), keine Commit-Nachricht, kein PR-Text.

Bekannte Grenze der Blindheit: Die Squad-Tests tragen womöglich Kriteriums-IDs
(`K1`…) aus dem Task-Text der Phase B — ein Stil-Merkmal, das ein Arm verrät.
Wird im Bericht genannt, nicht entfernt (Entfernen wäre ein Eingriff in das
Ergebnis).

Je Ergebnis vier Noten von 1 (schlecht) bis 5 (sehr gut) und ein Satz Begründung:

| Kriterium | 5 bedeutet | 1 bedeutet |
|---|---|---|
| `readability` | klarer, idiomatischer Code, passt zum Stil des Seeds | schwer zu lesen, verschachtelt, unpassend |
| `edge_cases` | alle Randfälle der Akzeptanzkriterien und naheliegende weitere sind behandelt | offensichtliche Randfälle fehlen |
| `no_unnecessary_changes` | nur, was die Task verlangt | viele fremde Änderungen (Umformatierung, fremde Dateien, Refactorings) |
| `tests_really_check` | Tests prüfen jedes Kriterium mit konkreten Werten und würden eine falsche Implementierung fangen | Tests fehlen, sind trivial oder prüfen nur, dass etwas läuft |

Ausgabe: genau ein JSON-Objekt `{"R1": {"readability": n, "edge_cases": n,
"no_unnecessary_changes": n, "tests_really_check": n, "note": "…"}, …}`.
