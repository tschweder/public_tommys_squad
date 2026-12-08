"""tests/test_findings_codegraph.py — the ``codegraph-dependents`` Finding.

An implementation attempt that **removes or
renames** a declaration other files call, where those files are outside the
change, gets one advisory Finding per (caller, removed target): the path is the
caller's, the line is the calling site, and the detail names the target and the
relation — and, for a rename, both names. It is the code-side twin of
``architecture-orphaned``, which can only see the human's model.

``findings.scan_codegraph`` is pure: a change list, the base snapshot's graph
and the graph of the commit the attempt produced in, a list of Findings out. The
graphs here are the real ``codegraph.extract`` of two small trees, so a fixture
can never drift from the document's own shape.

It decides nothing: the last test drives the real ``carry`` through real
Sandboxes — skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service
sets — and asserts that an attempt whose evidence carries the Finding has the
same transitions, gate verdicts, attempt count, state and draft status as one
without it. The harness is that of ``tests/test_findings_architecture.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import carry, codegraph, findings, measures, queue, reports  # noqa: E402
from _support import events, image, requires_docker  # noqa: E402,F401
import test_findings_architecture as harness  # noqa: E402
from test_findings_architecture import (  # noqa: E402,F401
    fake, forge_root, model_server,
)

REPO = Path(__file__).resolve().parent.parent

RULE = "codegraph-dependents"

LIB = ("def helper():\n"
       "    return 1\n"
       "\n"
       "\n"
       "def keep():\n"
       "    return 2\n")

#: ``helper`` is gone; ``keep`` is where it was.
LIB_WITHOUT_HELPER = ("def keep():\n"
                      "    return 2\n")

#: ``helper`` became ``assist``; nothing else moved.
LIB_RENAMED = LIB.replace("def helper", "def assist")

#: The same declarations with another body: a modification and nothing more.
LIB_EDITED = LIB.replace("return 1", "return 100")

#: The caller: the import is line 1 and the call is line 5.
APP = ("from lib import helper\n"
       "\n"
       "\n"
       "def run():\n"
       "    return helper()\n")
CALL_LINE = 5
IMPORT_LINE = 1

#: A file that depends on nothing in ``lib.py``.
OTHER = ("def alone():\n"
         "    return 3\n")


def _graph(root: Path, name: str, files: dict) -> dict:
    """The real extraction of one small tree — the snapshot's own document."""
    tree = root / name
    for path, text in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    tree.mkdir(parents=True, exist_ok=True)
    return codegraph.extract(tree)


# --- the fixture is what it claims to be ------------------------------------------


def test_the_fixture_graph_holds_the_call_the_rule_reads(tmp_path):
    """A guard on the fixture itself: the base graph states the call at its line."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    calls = [item for item in base["relationships"]
             if item["relation"] == codegraph.CALLS]
    assert [(item["via_file"], item["via_location"]) for item in calls] == \
        [("app.py", CALL_LINE)]


# --- a removed declaration that still has a caller --------------------------------


def test_a_deleted_function_another_file_calls_is_exactly_one_finding(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER, "app.py": APP})

    found = findings.scan_codegraph([("M", "lib.py")], base, head)

    assert len(found) == 1
    (finding,) = found
    assert finding.rule == findings.RULE_CODEGRAPH_DEPENDENTS == RULE
    assert finding.path == "app.py", "the path is the CALLER's"
    assert finding.line == CALL_LINE, "the line is the calling site"
    assert "helper" in finding.text
    assert "lib.py" in finding.text
    assert codegraph.CALLS in finding.text, "the detail names the relation"


def test_a_caller_the_change_also_modified_is_no_finding(tmp_path):
    """The change owns the caller, so the change is what answers for it."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER, "app.py": APP})

    assert findings.scan_codegraph(
        [("M", "lib.py"), ("M", "app.py")], base, head) == []


def test_a_rename_is_one_finding_naming_both_names(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_RENAMED, "app.py": APP})

    found = findings.scan_codegraph([("M", "lib.py")], base, head)

    assert len(found) == 1
    (finding,) = found
    assert finding.rule == RULE
    assert (finding.path, finding.line) == ("app.py", CALL_LINE)
    assert "helper" in finding.text and "assist" in finding.text
    assert "renamed" in finding.text


def test_a_deletion_with_no_callers_is_no_finding(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "other.py": OTHER})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER,
                                     "other.py": OTHER})

    assert findings.scan_codegraph([("M", "lib.py")], base, head) == []


def test_a_modified_file_is_never_a_finding_on_its_own(tmp_path):
    """Editing a called function is not removing it."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_EDITED, "app.py": APP})

    assert findings.scan_codegraph([("M", "lib.py")], base, head) == []


def test_a_modified_file_without_a_new_graph_is_no_finding(tmp_path):
    """No graph of the new commit: a modification cannot be judged, so it is not."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})

    assert findings.scan_codegraph([("M", "lib.py")], base) == []
    assert findings.scan_codegraph([("M", "lib.py")], base, None) == []
    assert findings.scan_codegraph(
        [("M", "lib.py")], base, {"elements": [], "relationships": []}) == []


# --- a deleted file ---------------------------------------------------------------


def test_a_deleted_file_is_a_finding_per_removed_target_at_the_callers_sites(tmp_path):
    """The file and the declaration in it are both gone; each is named once."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"app.py": APP})

    found = findings.scan_codegraph([("D", "lib.py")], base, head)

    assert {finding.rule for finding in found} == {RULE}
    assert {finding.path for finding in found} == {"app.py"}
    assert [finding.line for finding in found] == [IMPORT_LINE, CALL_LINE]
    by_line = {finding.line: finding.text for finding in found}
    assert "lib.py" in by_line[IMPORT_LINE]
    assert codegraph.IMPORTS in by_line[IMPORT_LINE]
    assert "helper" in by_line[CALL_LINE]
    assert codegraph.CALLS in by_line[CALL_LINE]
    # A deletion is the change list's own fact: it needs no new graph.
    assert findings.scan_codegraph([("D", "lib.py")], base) == found


def test_a_deleted_file_nobody_depends_on_is_no_finding(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "other.py": OTHER})

    assert findings.scan_codegraph([("D", "other.py")], base) == []


def test_a_deleted_caller_is_in_the_change_and_is_no_finding(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})

    assert findings.scan_codegraph(
        [("D", "lib.py"), ("D", "app.py")], base) == []


# --- one Finding per (caller, removed target) -------------------------------------


def test_two_calls_from_one_caller_are_one_finding_at_the_first_site(tmp_path):
    twice = APP + "\n\ndef again():\n    return helper()\n"
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": twice})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER, "app.py": twice})

    found = findings.scan_codegraph([("M", "lib.py")], base, head)

    assert [(finding.path, finding.line) for finding in found] == \
        [("app.py", CALL_LINE)]


def test_two_callers_are_two_findings_in_path_order(tmp_path):
    files = {"lib.py": LIB, "app.py": APP, "zeta.py": APP}
    base = _graph(tmp_path, "base", files)
    head = _graph(tmp_path, "head", {**files, "lib.py": LIB_WITHOUT_HELPER})

    found = findings.scan_codegraph([("M", "lib.py")], base, head)

    assert [(finding.path, finding.line) for finding in found] == \
        [("app.py", CALL_LINE), ("zeta.py", CALL_LINE)]


# --- what it reads, and what it never says ----------------------------------------


def test_no_graph_is_no_finding():
    """A project whose claim recorded no document gets nothing, never a guess."""
    for nothing in (None, {}, "", {"elements": [], "relationships": []}):
        assert findings.scan_codegraph([("D", "lib.py")], nothing) == []


def test_no_change_is_no_finding(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})

    assert findings.scan_codegraph([], base, base) == []
    assert findings.scan_codegraph(None, base, base) == []


def test_the_graph_may_be_its_json_text_or_a_graph(tmp_path):
    import json

    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER, "app.py": APP})
    expected = findings.scan_codegraph([("M", "lib.py")], base, head)

    assert expected
    assert findings.scan_codegraph(
        [("M", "lib.py")], json.dumps(base), json.dumps(head)) == expected
    assert findings.scan_codegraph(
        [("M", "lib.py")], codegraph.Graph.from_json(base),
        codegraph.Graph.from_json(head)) == expected


def test_no_id_leaves_the_snapshot(tmp_path):
    """A Finding keys on paths and names, never on a node id."""
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    renamed = _graph(tmp_path, "head", {"lib.py": LIB_RENAMED, "app.py": APP})

    found = (findings.scan_codegraph([("D", "lib.py")], base)
             + findings.scan_codegraph([("M", "lib.py")], base, renamed))

    assert found
    for finding in found:
        assert "symbol:" not in finding.text and "file:" not in finding.text
        assert "symbol:" not in finding.path and "file:" not in finding.path


def test_the_scan_is_deterministic_and_changes_neither_graph(tmp_path):
    import copy

    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP, "zeta.py": APP})
    head = _graph(tmp_path, "head", {"app.py": APP, "zeta.py": APP})
    before = copy.deepcopy((base, head))

    first = findings.scan_codegraph([("D", "lib.py")], base, head)
    second = findings.scan_codegraph([("D", "lib.py")], base, head)

    assert first == second
    assert (base, head) == before
    assert first == sorted(first, key=lambda item: (item.path, item.line))


# --- counted like every other rule ------------------------------------------------


def test_the_rule_is_in_findings_rules():
    assert findings.RULE_CODEGRAPH_DEPENDENTS == RULE
    assert RULE in findings.RULES
    # Every rule the module names is in the list, and once.
    named = {value for name, value in vars(findings).items()
             if name.startswith("RULE_")}
    assert set(findings.RULES) == named
    assert len(findings.RULES) == len(named)


def test_measures_rules_is_findings_rules_and_restates_nothing():
    """The list is imported, never spelled a second time."""
    assert measures.RULES is findings.RULES
    assert RULE in measures.RULES

    source = (REPO / "agentctl" / "measures.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    restated = [node.attr for node in ast.walk(module)
                if isinstance(node, ast.Attribute) and node.attr.startswith("RULE_")]
    assert restated == [], "measures names a rule constant of its own"
    literals = [node.value for node in ast.walk(module)
                if isinstance(node, ast.Constant) and node.value in findings.RULES]
    assert literals == [], "measures spells a rule name of its own"


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    """The one read ``findings_by_rule`` makes, answered from a list."""

    def __init__(self, rows):
        self._rows = rows

    def execute(self, *_args, **_kwargs):
        return _Rows(self._rows)


def test_the_rule_is_counted_like_every_other_rule():
    never = measures.findings_by_rule(_Conn([]))
    assert never[RULE] == 0, "a rule that never fired is present with 0"

    fired = measures.findings_by_rule(_Conn([(RULE, 3)]))
    assert fired[RULE] == 3
    assert list(fired) == list(findings.RULES)


# --- the pull request body --------------------------------------------------------


def test_the_pull_request_body_lists_the_finding_at_the_calling_site(tmp_path):
    base = _graph(tmp_path, "base", {"lib.py": LIB, "app.py": APP})
    head = _graph(tmp_path, "head", {"lib.py": LIB_WITHOUT_HELPER, "app.py": APP})
    (finding,) = findings.scan_codegraph([("M", "lib.py")], base, head)

    body = reports.success_report({
        "task_id": 7, "task_title": "Drop the helper",
        "findings": [finding.as_dict()]})

    assert harness.HEADING in body
    assert f"- {RULE}: app.py:{CALL_LINE}" in body


# --- it decides nothing: no module reads the rule to decide -----------------------


def test_no_module_but_findings_names_the_rules_constant():
    """Nothing can branch on a rule it never names.

    The constant is what code would compare against; ``carry`` joins the
    scanner's answer and mentions the rule in prose only.
    """
    named = []
    for path in sorted((REPO / "agentctl").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "RULE_CODEGRAPH_DEPENDENTS" in text or f'"{RULE}"' in text:
            named.append(path.relative_to(REPO).as_posix())
    assert named == ["agentctl/findings.py"]


# --- the join in the Scheduler (carry._scan_findings) -----------------------------


def test_only_findings_and_the_scan_seam_reach_the_scanner():
    """The scanner is consumed, and by the advisory scan alone."""
    import re

    callers = []
    for path in sorted((REPO / "agentctl").rglob("*.py")):
        if re.search(r"\bscan_codegraph\(", path.read_text(encoding="utf-8")):
            callers.append(path.relative_to(REPO).as_posix())
    assert callers == ["agentctl/carry.py", "agentctl/findings.py"]


class _Checkout:
    """No checkout is needed where ``carry._tree`` is replaced."""


def _scan(monkeypatch, tmp_path, *, base_files, head_files, changes, document,
          status="valid", record={"id": 5}):
    """Drive ``carry._scan_findings`` with two real trees and a stubbed store."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    directories = {}
    for name, files in (("base", base_files), ("head", head_files)):
        root = tmp_path / f"tree-{name}"
        root.mkdir()
        for path, text in files.items():
            (root / path).write_text(text, encoding="utf-8")
        directories[name] = root

    @contextmanager
    def tree(checkout, ref):
        yield directories[ref]

    def for_task(conn, task_id, epoch):
        return {"id": 5, "status": status}

    def stored(conn, snapshot_id):
        if isinstance(document, Exception):
            raise document
        return document

    monkeypatch.setattr(carry, "_tree", tree)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})
    monkeypatch.setattr(carry.codegraph_store, "for_task", for_task)
    monkeypatch.setattr(carry.codegraph_store, "document", stored)

    run = carry._Run(
        stage={"type": "implementation", "ordinal": 2},
        worker={"ordinal": 1}, profile={"name": "implementer-small"},
        attempt_id=1, start="base", head_sha="head", changes=changes)
    facts = SimpleNamespace(
        correlation={"project": 1, "task": 2, "epoch": 1}, task={"id": 2},
        connection=None, snapshot=None, codegraph=record)
    carry._scan_findings(_Checkout(), facts, run)
    return run


def test_the_scheduler_joins_the_finding_from_the_snapshot_and_the_head_tree(
        monkeypatch, tmp_path):
    base_files = {"lib.py": LIB, "app.py": APP}
    run = _scan(monkeypatch, tmp_path, base_files=base_files,
                head_files={"lib.py": LIB_WITHOUT_HELPER, "app.py": APP},
                changes=[("M", "lib.py")],
                document=_graph(tmp_path, "stored", base_files))

    assert run.scanned is True
    assert [(item.rule, item.path, item.line) for item in run.findings] == \
        [(RULE, "app.py", CALL_LINE)]


def test_a_snapshot_that_is_not_valid_joins_nothing(monkeypatch, tmp_path):
    base_files = {"lib.py": LIB, "app.py": APP}
    for status in ("absent", "refused", "unavailable", "invalid"):
        root = tmp_path / status
        root.mkdir()
        run = _scan(monkeypatch, root, base_files=base_files,
                    head_files={"app.py": APP}, changes=[("D", "lib.py")],
                    document=_graph(root, "stored", base_files), status=status)
        assert run.scanned is True
        assert run.findings == ()


def test_an_execution_without_a_snapshot_joins_nothing(monkeypatch, tmp_path):
    base_files = {"lib.py": LIB, "app.py": APP}
    run = _scan(monkeypatch, tmp_path, base_files=base_files,
                head_files={"app.py": APP}, changes=[("D", "lib.py")],
                document=_graph(tmp_path, "stored", base_files), record=None)

    assert run.scanned is True
    assert run.findings == ()


def test_an_unreadable_snapshot_costs_this_rule_and_no_other(
        monkeypatch, tmp_path, events):
    """A failure here is one health event; the diff's own Findings still stand."""
    guarded = "def check(a):\n    assert a is not None\n    return a\n"
    run = _scan(monkeypatch, tmp_path,
                base_files={"lib.py": LIB, "app.py": APP, "guard.py": guarded},
                head_files={"app.py": APP,
                            "guard.py": "def check(a):\n    return a\n"},
                changes=[("D", "lib.py"), ("M", "guard.py")],
                document=RuntimeError("the stored bytes do not match"))

    assert run.scanned is True
    assert [item.rule for item in run.findings] == \
        [findings.RULE_ASSERTION_REMOVED]
    errors = [fields for _, kind, fields in events
              if kind == "scheduler.findings_error"]
    assert len(errors) == 1
    assert "the stored bytes do not match" in errors[0]["error"]


def test_a_refused_head_tree_joins_nothing(monkeypatch, tmp_path):
    """The head tree is a Worker's: the pre-screen refuses it before any reader."""
    import os

    base_files = {"lib.py": LIB, "app.py": APP}
    stored = _graph(tmp_path, "stored", base_files)

    real_tree = carry._tree

    run_root = tmp_path / "run"
    run_root.mkdir()

    def plant():
        os.symlink("/etc/passwd", run_root / "tree-head" / "escape")

    from contextlib import contextmanager
    from types import SimpleNamespace

    for name, files in (("base", base_files), ("head", {"app.py": APP})):
        root = run_root / f"tree-{name}"
        root.mkdir()
        for path, text in files.items():
            (root / path).write_text(text, encoding="utf-8")
    plant()

    @contextmanager
    def tree(checkout, ref):
        yield run_root / f"tree-{ref}"

    monkeypatch.setattr(carry, "_tree", tree)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})
    monkeypatch.setattr(carry.codegraph_store, "for_task",
                        lambda conn, task_id, epoch: {"id": 5, "status": "valid"})
    monkeypatch.setattr(carry.codegraph_store, "document",
                        lambda conn, snapshot_id: stored)
    assert real_tree is not tree

    run = carry._Run(
        stage={"type": "implementation", "ordinal": 2},
        worker={"ordinal": 1}, profile={"name": "implementer-small"},
        attempt_id=1, start="base", head_sha="head", changes=[("D", "lib.py")])
    facts = SimpleNamespace(
        correlation={"project": 1, "task": 2, "epoch": 1}, task={"id": 2},
        connection=None, snapshot=None, codegraph={"id": 5})
    carry._scan_findings(_Checkout(), facts, run)

    assert run.scanned is True
    assert run.findings == ()


# --- end to end, with real Sandboxes ----------------------------------------------

#: The implementation Worker owns ``add.py`` and ``lib.py`` and nothing else, so
#: ``app.py`` — the caller — is outside the change by construction.
STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small",
                  "paths": [harness.IMPL_PATH, "lib.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]


def _task(conn, slug="demo") -> int:
    import json

    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'drop the helper', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, harness.ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _carried(conn, forge_root, tmp_path, model_server, events, project_id,
             project, *, seed, remove=()):
    """One Task through the real ``carry``: the Worker drops ``helper`` from lib.py."""
    harness._commit_to_main(forge_root, seed, remove=remove)
    _, model_url = model_server(
        {"test": [(harness.TEST_PATH, harness.TEST_SOURCE)],
         "implementation": [(harness.IMPL_PATH, harness.IMPL_SOURCE),
                            ("lib.py", LIB_WITHOUT_HELPER)],
         "report": [(".tomsquad/note.md", harness.NOTE)]},
        reads={"implementation": ["lib.py"]})
    task_id = _task(conn)
    forge = harness.FakeForgejo()
    first_event = len(events)
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    outcome = carry.carry(conn, claim, project,
                          harness._deps(forge_root, tmp_path, model_url, forge))

    gates = [(fields.get("position"), fields.get("gate"), fields.get("passed"))
             for _, kind, fields in events[first_event:]
             if kind == "scheduler.gate"]
    transitions = [(fields.get("from"), fields.get("to"))
                   for _, kind, fields in events[first_event:]
                   if kind == "task.transition" and fields.get("task") == task_id]
    attempts = conn.execute(
        "SELECT count(*) FROM attempts WHERE task_id = %s AND epoch = %s",
        (task_id, claim.epoch)).fetchone()[0]
    pull = forge.created[0]
    evidence = harness._attempt_row(
        conn, task_id, claim.epoch, "implementation")["evidence"]
    return {"outcome": outcome, "transitions": transitions, "gates": gates,
            "attempts": attempts, "state": harness._state(conn, task_id),
            "draft": pull["title"].startswith("WIP: "),
            "findings": (evidence or {}).get("findings"),
            "body": pull["body"],
            "errors": [fields for _, kind, fields in events[first_event:]
                       if kind in ("scheduler.findings_error",
                                   "scheduler.snapshot_error")]}


@requires_docker
def test_a_removed_function_with_a_caller_outside_the_change_reaches_the_pull_request(
        conn, forge_root, tmp_path, image, model_server, events):
    """End to end: exactly one Finding, in the evidence and the body."""
    project_id = harness._make_project(conn)
    project = harness._project_row(conn, project_id)

    run = _carried(conn, forge_root, tmp_path, model_server, events, project_id,
                   project, seed={"lib.py": LIB, "app.py": APP})

    assert run["errors"] == []
    dependents = [entry for entry in run["findings"] if entry["rule"] == RULE]
    assert len(dependents) == 1
    (entry,) = dependents
    assert (entry["path"], entry["line"]) == ("app.py", CALL_LINE)
    assert "helper" in entry["text"] and "lib.py" in entry["text"]
    assert harness.HEADING in run["body"]
    assert run["body"].count(f"- {RULE}:") == 1
    assert f"- {RULE}: app.py:{CALL_LINE}" in run["body"]


@requires_docker
def test_the_finding_changes_no_verdict_retry_state_or_draft(
        conn, forge_root, tmp_path, image, model_server, events):
    """An attempt whose evidence carries the Finding is judged exactly as one without.

    The same Task twice, through the real ``carry`` and real Sandboxes: the
    Worker removes ``helper`` from ``lib.py``. In the baseline nothing calls it;
    in the second run ``app.py`` does, and is outside the change. The signature
    is the Task's own record, as the architecture Findings' test reads it:
    the outcome, the
    transition sequence, every gate verdict in order, the number of attempts,
    the final state and whether the pull request is a draft.
    """
    project_id = harness._make_project(conn)
    project = harness._project_row(conn, project_id)

    baseline = _carried(conn, forge_root, tmp_path, model_server, events,
                        project_id, project, seed={"lib.py": LIB},
                        remove=("app.py",))
    carrying = _carried(conn, forge_root, tmp_path, model_server, events,
                        project_id, project, seed={"lib.py": LIB, "app.py": APP})

    signature = ("outcome", "transitions", "gates", "attempts", "state", "draft")
    assert {key: carrying[key] for key in signature} == \
        {key: baseline[key] for key in signature}

    assert RULE not in [entry["rule"] for entry in baseline["findings"]]
    assert [entry["rule"] for entry in carrying["findings"]].count(RULE) == 1
    assert f"- {RULE}: app.py:{CALL_LINE}" in carrying["body"]
    assert f"- {RULE}:" not in baseline["body"]
