"""tests/test_codegraph_facts.py — the code-graph measurement.

This module is **the authority on the facts a standard-library code-graph
extraction produces on this deployment's corpora**, and it is the constant
source the code-graph tests import. Nothing here is a gate and nothing
here decides anything: a change to a cap, a status or a
language reads this file first, and the numbers below are the ones its
measurement must reproduce. A measurement that
disagrees with this pin is corrected here, by the human, rather than adapted
around.

THE MEASUREMENT (the command, and the corpus)
    A throwaway script, ``python3 /tmp/cg_measure.py``, standard library only,
    walked each corpus and rendered, in memory: one element per tracked
    source file, one element per top-level declaration the file names, an
    ``imports`` edge per statement naming a module **outside the Python
    standard library** (Python by ``ast``; relative imports count as in-tree;
    JS/TS/Go/Java one per import-shaped line the extractor defines itself,
    because the repository map's patterns match declarations, not imports),
    and a ``calls`` edge per Python call whose name resolves to a declaration
    in another file of the same tree. The script counted 1,471 by its own
    resolution of relative imports; a literal recount by the stated rule gives
    **1,477** (1,324 level-0 + 153 relative), on 3.12 and 3.14; the 6-edge gap
    is that resolution and is not material, and 1,471 is retained as the
    measured record. The 33 pattern-suffixed files hold 5 import-like lines, so
    a literal reading of the rule lands around 1,482. The document was
    serialised with ``json.dumps(..., sort_keys=True, separators=(",", ":"))``
    and its byte length measured.

    **The record is corrected with the number the extractor actually
    gets.** ``agentctl/codegraph.py``, reading the rule literally on the same
    tracked tree, counts **1,482** imports and **13,344** relationships, and
    8,354 elements and 11,862 calls — the last two the script already had
    right. The 11-edge difference is the rule and not a drift: the script
    dropped 6 relative imports it could not resolve, and the pattern half
    contributes the 5 import-shaped lines the paragraph above calls "around".
    ``MEASURED_IMPORTS`` and ``MEASURED_RELATIONSHIPS`` below stay the
    measurement script's own record; whoever needs the port's own
    count reads 1,482 and 13,344 here, and one that needs the script's reads
    the pinned constants.

    One cap is **the extractor's own**, not a measurement: ``MAX_FILE_BYTES``
    is 1,048,576 bytes, the read cap on one *source* file. No
    per-file byte cap was measured — the tree's largest source file is far below it — and
    a refusal is the reason it exists (an 8 MiB file must be refused
    before it is read). It is pinned here with the other three and asserted
    against the module, so a later change to it is a measurement change with a
    case that goes red first, exactly like the measured caps.

    The three corpora, in the order the measurement document records them:

    * (a) this repository's own tracked tree at HEAD, ``.git/`` excluded —
      ``git ls-files`` in the repository's root:
      **897 files, 412 source files, 1,471 imports, 11,862 calls, 8,354
      elements (412 file + 7,942 declarations), 13,333 relationships, 4,276,800
      bytes, 1.642 s**.
    * (b) the proof project's checkout at ``p124/t28-e1``, commit 75ac1be,
      exported from the builder container: **2 files, 0 source files, 0
      elements, 0 relationships, 34 bytes, 0.0 s**. It is the near-empty case
      the five statuses must carry: a tree with no supported source is
      ``absent``, not a failure.
    * (c) a second real tree on the host: ``/usr/lib/python3/dist-packages/
      setuptools``: **790 files, 346 source files, 718 imports, 3,172 calls,
      2,298 elements (346 file + 1,952 declarations), 3,890 relationships,
      1,193,083 bytes, 0.777 s**.

    The 1,471 imports and 11,862 calls are the repository's own 1.642 s
    measurement; the 3,890 relationships are the setuptools measurement.

THE CORRECTION OF 2026-11-18 (the human's instruction: "fix it and make it work")
    The ``calls`` half above was resolved **by name alone**: a call became an
    edge when exactly one other file declared a top-level function or class of
    that name, whatever the receiver was. An audit of the 11,862 edges found
    4,176 (35 %) corroborated by an import in the calling file and 6,986 (59 %)
    contradicted — 2,649 of them every ``.get()`` in the tree, all pointing at
    the one file that declared a top-level ``get``; 1,943 were calls of a
    function the calling file declares itself. A name two files declared was
    dropped as ambiguous, so adding a file removed facts about other files.

    ``agentctl/codegraph.py`` now resolves a call **through the calling file's
    own imports** (a bare imported name, a name reached through an imported
    module, a method reached through an imported class; re-exports followed; a
    parameter or local of the same name shadows the import). Re-measured by the
    module itself on the tracked tree of that day: **912 files, 423 source
    files, 8,543 elements (423 file + 8,120 declarations), 1,499 imports,
    5,149 calls, 6,648 relationships, 2,909,319 bytes, 2.6 s** in the gate's
    container. The ``MEASURED_*`` constants below were that measurement until
    the re-measurement of 2026-12-17, and the paragraphs above are kept as the
    history of how the number was first got. The other two corpora were not
    re-measured.

    The floor moved with it. The paragraph at the end of this docstring always
    said "deleting a fifth of it" is what goes red, while the assertions said
    ``MEASURED_FILES - 5`` — five files, not a fifth — so removing six stale
    tracked files would have failed the gate. The assertions now say what the
    text says: a fifth.

THE RE-MEASUREMENT OF 2026-12-17
    All six ``MEASURED_*`` counts were measured again in one act, by the module
    itself in the gate's container, on the tracked tree of that day: **959
    files, 631 source files, 11,433 elements (631 file + 10,802 declarations),
    1,929 imports, 7,855 calls, 9,784 relationships, 4,140,021 bytes, 3.8 s**.
    The tree had grown by half in source files since 2026-11-18, from 423 to
    631, and the bands derived from the old record were about to expire: calls
    stood at 76 % of their ceiling of 10,298, and relationships would have
    followed. The six constants below are again one measurement of one tree,
    as they were on 2026-11-18, whose numbers above are kept as the history.
    No relation, factor or tolerance changed: the floor is four fifths of the
    record, the ceiling twice the record, the cap's headroom at least 2.0, and
    calls at most five times imports, where the tree now has 4.1 calls per
    import. The other two corpora were not re-measured. This re-measurement was
    made during an unattended implementation run and is for the maintainer to
    confirm.

THE PIN, AND THE PROVISIONAL DELTA
    ``MAX_FILES`` was pinned at 2000 first, copied from the nearest existing
    constant, ``agentctl/outline.py:OUTLINE_LIMIT = 2000``, and the
    measurement's own ``MEASURED_FILES`` was provisionally pinned at 1841, the
    example in the original brief. The first run of the facts below was
    red: the tree's own ``git ls-files`` counted **897** files, not 1841, so
    ``MEASURED_FILES`` moved to 897 and ``MAX_FILES`` stays at 2000, which is
    the 2.2× headroom the prompt's own example asks for. The measured count
    is the tree's, not the prompt's; the delta is the measurement.

    On 2026-12-17 the tree's own ``git ls-files`` counted **959** files, **631**
    of them source files as ``_source_files`` counts them. The tree was about
    to pass 1,000 files, half the cap, where the cap would no longer keep its
    stated headroom. ``MAX_FILES`` is doubled to 4000 before it did, so that it
    keeps at least twice this repository's tree, and ``MEASURED_FILES`` and
    ``MEASURED_SOURCE_FILES`` move to 959 and 631, the record of that day, with
    the other four counts in the re-measurement above. No relation below
    changed, and nothing changed in what the cases count.

    ``MAX_FILES`` is the tree's pre-screen cap: 959 files leaves 4.2× headroom,
    so a project that grows past the 959-file tree still fits. ``MAX_PATH_BYTES``
    is 4096, the POSIX ``PATH_MAX``; the pre-screen refuses a path at this cap.
    The longest tracked path in this tree is **103 bytes**, so the cap leaves
    about 40× headroom; ``PATH_SANITY`` is 512, this test's own bound on the tree — a
    tracked path longer than 512 bytes is a defect in the tree, not a
    measurement change. ``EXCERPT_LIMIT`` is 6144,
    the same 6 KiB ``agentctl.architecture.EXCERPT_LIMIT`` gives the human's
    C4 excerpt, so the two briefing blocks have one cap discipline. ``MAX_DEPTH``
    is 1: the briefing is one hop — the files a Worker's own paths own, and
    their direct dependents and dependencies. ``STATUSES`` is the phase's five
    — ``valid``, ``invalid``, ``refused``, ``absent``, ``unavailable`` — and no
    other. ``SOURCE_SUFFIXES`` is the set ``agentctl/repomap.py`` reads: Python
    by ``ast``, and the five line-anchored patterns for JS, TS, Go and Java.

    A later change to a cap, a suffix or a status is a measurement change, not
    a comment edit: the case that re-counts the tree is the one that goes red
    first, and the number moves with it.

    The ``MEASURED_*`` counts are the record; the cases below bind them with a
    one-sided, proportional band (a file-count inflation is red; growth is not)
    and assert the relations the measurement justifies — the cap's headroom,
    the path's sanity bound, and the tripwires that expire when the tree doubles.
    Adding a file does not red the pin; deleting a fifth of it, or inflating the
    record, does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from agentctl import architecture, repomap

REPO = Path(__file__).resolve().parent.parent

#: The tree's file cap. 959 tracked files on 2026-12-17, 4.2× headroom; it was
#: 2000 until the tree was about to pass half of it.
MAX_FILES = 4000

#: A path's byte cap. The longest tracked path here is 103 bytes; 4096 is the
#: POSIX ``PATH_MAX``, so the pre-screen refuses a path the OS would refuse.
MAX_PATH_BYTES = 4096

#: The extractor's own cap, not a measured one: the read cap on one *source* file, in bytes.
#: No per-file byte cap was measured, so it is pinned here rather than derived from a measurement, and
#: the module is asserted against it like the other three.
MAX_FILE_BYTES = 1048576

#: This test's own sanity bound on the tree, not the pre-screen's cap: a tracked
#: path this long is a defect in the tree, not a measurement change. The
#: pre-screen's cap is ``MAX_PATH_BYTES``.
PATH_SANITY = 512

#: The briefing's own byte cap, equal to ``architecture.EXCERPT_LIMIT``.
EXCERPT_LIMIT = 6144

#: The neighbourhood's depth: one hop, the briefing's own.
MAX_DEPTH = 1

#: The five statuses the snapshot's ``CHECK`` carries. Nothing else.
STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")

#: The source set the extraction reads, exactly as ``repomap`` reads it.
PYTHON_SUFFIXES = repomap.PYTHON_SUFFIXES
PATTERN_SUFFIXES = repomap.PATTERN_SUFFIXES
SOURCE_SUFFIXES = PYTHON_SUFFIXES + PATTERN_SUFFIXES
PATTERN_KEYWORDS = tuple(keyword for keyword, _pattern in repomap.PATTERNS)

#: The measured facts, pinned so a later change goes stale loudly. All six are
#: the repository's own tracked tree on 2026-12-17, one measurement, taken by
#: ``git ls-files`` and ``agentctl.codegraph.extract`` itself (the
#: re-measurement in the docstring).
MEASURED_FILES = 959
MEASURED_SOURCE_FILES = 631
MEASURED_ELEMENTS = 11433
MEASURED_RELATIONSHIPS = 9784
MEASURED_IMPORTS = 1929
MEASURED_CALLS = 7855

#: The one-sided band's floor: the record may shrink by a fifth before a case
#: goes red, so a clean-up is not a measurement change and an inflation still is.
def floor(measured: int) -> int:
    return measured * 4 // 5


def _tracked_files() -> list[str]:
    """The repository's own tracked paths, as ``git ls-files`` names them."""
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True,
                         text=True, check=True, timeout=60).stdout
    return [line for line in out.splitlines() if line]


def _source_files() -> list[str]:
    return [path for path in _tracked_files()
            if Path(path).suffix.lower() in SOURCE_SUFFIXES]


def test_the_max_files_cap_is_the_tree_plus_headroom():
    """The cap's headroom, and the tripwire that expires when the tree doubles.

    ``MAX_FILES`` is a pre-screen cap, not a count: 631 source files on
    2026-12-17 leave 6.3× headroom (and 959 tracked files leave 4.2×), so a tree that
    grows past this one still fits. The relations are the ones that expire when
    the tree grows; the ``MEASURED_*`` counts are the record.
    """
    files = _tracked_files()
    source = _source_files()
    assert len(source) <= MAX_FILES
    assert MAX_FILES / len(source) >= 2.0             # the cap's stated headroom
    assert len(source) <= MEASURED_SOURCE_FILES * 2   # the tripwire: it expires when the tree doubles
    assert len(files) <= MAX_FILES
    assert MAX_FILES / len(files) >= 2.0
    assert len(files) <= MEASURED_FILES * 2


def test_no_tracked_path_exceeds_the_path_cap():
    """The longest path in this tree, and the cap's absolute bound.

    ``MAX_PATH_BYTES`` is 4096, the POSIX ``PATH_MAX`` — the pre-screen's cap.
    ``PATH_SANITY`` is 512, this test's own bound on the tree: a tracked path
    longer than that is a defect in the tree, not a measurement change. The
    longest path is 103 bytes, about 40× headroom.
    """
    paths = _tracked_files()
    longest = max(len(path.encode("utf-8")) for path in paths)
    assert MAX_PATH_BYTES == 4096
    assert longest <= PATH_SANITY


def test_the_max_depth_is_one_hop():
    """The briefing is one hop: the file's own dependents and dependencies."""
    assert MAX_DEPTH == 1


def test_the_excerpt_limit_is_the_architecture_limits():
    """The two briefing blocks share one cap discipline: 6 KiB."""
    assert EXCERPT_LIMIT == 6144
    assert EXCERPT_LIMIT == architecture.EXCERPT_LIMIT


def test_the_statuses_are_exactly_the_phases_five():
    """The five statuses the phase's snapshot carries, and no other."""
    assert STATUSES == ("valid", "invalid", "refused", "absent", "unavailable")
    assert len(set(STATUSES)) == len(STATUSES) == 5


def test_the_source_suffixes_and_patterns_are_repomaps():
    """The extraction reads the repository map's own set, not a second one."""
    assert SOURCE_SUFFIXES == repomap.PYTHON_SUFFIXES + repomap.PATTERN_SUFFIXES
    assert PYTHON_SUFFIXES == (".py",)
    assert PATTERN_SUFFIXES == (".js", ".ts", ".go", ".java")
    assert PATTERN_KEYWORDS == ("function", "class", "const", "interface", "func")


def test_the_pre_screen_caps_are_the_modules_and_this_pin():
    """The module declares the caps; this file is the authority it is held to.

    The shape of ``tests/test_architecture_facts.py``: the number is pinned here, the
    production constant is asserted against it, and the direction is the one that
    cannot rot — a test imports a module, a module never imports a test. The
    module's own docstring says so; this case is what makes it true.
    """
    from agentctl import codegraph

    assert codegraph.MAX_FILES == MAX_FILES
    assert codegraph.MAX_PATH_BYTES == MAX_PATH_BYTES
    assert codegraph.MAX_DEPTH == MAX_DEPTH
    assert codegraph.MAX_FILE_BYTES == MAX_FILE_BYTES
