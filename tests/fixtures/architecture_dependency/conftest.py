"""Not a project's conftest: it keeps the outer suite from collecting the tree.

``squad/`` is evidence from the bmd-bruecke comparison run of 2026-12-13
(``vm/grade/armB-w2``, the squad's result after the second wave), trimmed to
each module's docstring and import block so the line of every import is the
line the run produced. One import is moved: ``pruefen/pruefung.py`` held its
``from bmdbruecke.regeln import finde_partner`` at line 217, inside a function,
and the trimmed file keeps it inside a function. Two test files keep their
import blocks too; they show that a test importing the code it tests is not
an architecture dependency.

``squad/docs/architecture/workspace.dsl`` is the seed's Architecture Model,
byte for byte (sha256 ``d64af7af…``). ``snapshot.json`` is the normalised graph
the run's 25 valid Architecture Snapshots recorded for that same DSL, read from
the test deployment's ``architecture_snapshots``: the model as the Scheduler
held it, so no test needs the structurizr service.
"""

collect_ignore_glob = ["squad/*", "squad/**"]
