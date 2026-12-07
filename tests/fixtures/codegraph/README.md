# codegraph fixture

A hand-built tree with **known** elements and relationships, so the Code-Graph
Snapshot's counts, sizes and sha256 can be pinned exactly and forever instead
of per-commit. It holds one file of each shape the extraction reads — Python
with a class, a function and a cross-file call, a JavaScript pair with one
relative import — and one file it must ignore (`README.md`).

`tests/test_codegraph_snapshot.py` asserts the document's element and
relationship counts, its uncompressed and gzip byte counts and its sha256. A
change to any of those numbers is a change to what the extraction produces,
which is a decision for the human and never an edit to that test.
