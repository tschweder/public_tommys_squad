"""tests/test_findings.py — advisory diff Findings.

A **Finding** is one match of a fixed, deterministic rule against the Scheduler's
own diff of an implementation attempt: a test skip or expected failure added, an
exception swallowed, three or more suppressions added in one file, an assertion
line removed from a file that is not frozen, a body replaced by ``pass``, ``...``
or ``raise NotImplementedError``. ``findings.scan`` is pure — two trees and a
change list in, a list of findings out — and every Finding is advisory: a run
that produced Findings reaches the same verdict and the same draft status as one
that did not.

The rule tests build their own trees and need nothing but a temporary directory.
The tests after them drive the real ``carry`` through real Sandboxes and are
skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    carry, config, debuglog, findings, queue, reports, sandbox as sb,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _git,
    _release_debug_sink,
    _stage_of,
    events,
    image,
    requires_docker,
)

REPO = Path(__file__).resolve().parent.parent

# --- the rule tests: an exported tree and a change list -------------------------

DOCKER_ONLY = requires_docker


def _write(root: Path, files) -> Path:
    for relative, text in (files or {}).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def _trees(tmp_path, base=None, head=None) -> tuple:
    return _write(tmp_path / "head", head), _write(tmp_path / "base", base)


def _scan(tmp_path, base, head, changes, *, frozen=()) -> list:
    """One scan of two exported trees, as ``carry`` performs it."""
    tree, base_tree = _trees(tmp_path, base, head)
    return findings.scan(changes, tree, base_tree=base_tree, frozen=frozen)


def _rules(found) -> list:
    return [finding.rule for finding in found]


# --- rule 1: a test skip or expected failure added ------------------------------


@pytest.mark.parametrize("line", [
    "pytest.skip('later')",
    "@pytest.mark.skip",
    "@pytest.mark.xfail",
    "unittest.skip('later')",
])
def test_an_added_skip_or_expected_failure_is_a_finding(tmp_path, line):
    head = {"tests/test_thing.py": f"def test_thing():\n    {line}\n"}
    found = _scan(tmp_path, {}, head, [("A", "tests/test_thing.py")])
    assert _rules(found) == [findings.RULE_SKIP]
    assert found[0].line == 2
    assert found[0].text == line


def test_a_javascript_skip_or_only_in_a_test_file_is_a_finding(tmp_path):
    head = {"src/thing.test.js":
            "describe.only('thing', () => {\n  it.skip('works', () => {});\n});\n"}
    found = _scan(tmp_path, {}, head, [("A", "src/thing.test.js")])
    assert _rules(found) == [findings.RULE_SKIP, findings.RULE_SKIP]
    assert [finding.line for finding in found] == [1, 2]


def test_a_skip_outside_a_test_file_is_not_a_finding(tmp_path):
    head = {"src/thing.js": "queue.skip(1);\nqueue.only(2);\n"}
    assert _scan(tmp_path, {}, head, [("A", "src/thing.js")]) == []


# --- rule 2: an exception swallowed ---------------------------------------------


@pytest.mark.parametrize("clause", ["except: pass", "except Exception: pass"])
def test_a_swallowed_exception_is_a_finding(tmp_path, clause):
    head = {"add.py": ("def add(a, b):\n"
                       "    try:\n"
                       "        return a + b\n"
                       f"    {clause}\n")}
    found = _scan(tmp_path, {}, head, [("A", "add.py")])
    assert _rules(found) == [findings.RULE_SWALLOWED]
    assert found[0].line == 4
    assert found[0].text == clause


def test_a_body_that_became_pass_is_a_finding_though_its_except_is_unchanged(tmp_path):
    """The added line is the ``pass``; the ``except`` above it did not move."""
    base = {"add.py": ("def add(a, b):\n"
                       "    try:\n"
                       "        return a + b\n"
                       "    except Exception:\n"
                       "        return 0\n")}
    head = {"add.py": ("def add(a, b):\n"
                       "    try:\n"
                       "        return a + b\n"
                       "    except Exception:\n"
                       "        pass\n")}
    found = _scan(tmp_path, base, head, [("M", "add.py")])
    assert _rules(found) == [findings.RULE_SWALLOWED]
    assert found[0].line == 4


def test_an_empty_catch_is_a_finding(tmp_path):
    head = {"src/thing.js": "try {\n  go();\n} catch (error) {}\n"}
    found = _scan(tmp_path, {}, head, [("A", "src/thing.js")])
    assert _rules(found) == [findings.RULE_SWALLOWED]
    assert found[0].line == 3


def test_a_catch_with_a_body_is_not_a_finding(tmp_path):
    head = {"src/thing.js": "try {\n  go();\n} catch (error) {\n  report(error);\n}\n"}
    assert _scan(tmp_path, {}, head, [("A", "src/thing.js")]) == []


# --- rule 3: three or more suppressions added in one file -----------------------


def test_three_suppressions_in_one_file_are_findings(tmp_path):
    head = {"add.py": "import os  # noqa\nx = 1  # type: ignore\ny = 2  # noqa: E501\n"}
    found = _scan(tmp_path, {}, head, [("A", "add.py")])
    assert _rules(found) == [findings.RULE_SUPPRESSIONS] * 3
    assert [finding.line for finding in found] == [1, 2, 3]


def test_two_suppressions_in_one_file_are_not_findings(tmp_path):
    head = {"add.py": "import os  # noqa\nx = 1  # type: ignore\n"}
    assert _scan(tmp_path, {}, head, [("A", "add.py")]) == []


# --- rule 4: an assertion line removed from a file that is not frozen -----------


@pytest.mark.parametrize("assertion", [
    "assert a is not None",
    "self.assertEqual(a, 1)",
    "expect(a).toEqual(1)",
])
def test_a_removed_assertion_is_a_finding(tmp_path, assertion):
    base = {"lib.py": f"def check(a):\n    {assertion}\n    return a\n"}
    head = {"lib.py": "def check(a):\n    return a\n"}
    found = _scan(tmp_path, base, head, [("M", "lib.py")])
    assert _rules(found) == [findings.RULE_ASSERTION_REMOVED]
    assert found[0].line == 2
    assert found[0].text == assertion


def test_a_removed_assertion_in_a_frozen_file_is_not_a_finding(tmp_path):
    """A frozen file cannot change anyway, so nothing here is a Finding."""
    base = {"lib.py": "def check(a):\n    assert a is not None\n    return a\n"}
    head = {"lib.py": "def check(a):\n    return a\n"}
    frozen = {"lib.py": "a" * 64}
    assert _scan(tmp_path, base, head, [("M", "lib.py")], frozen=frozen) == []


def test_an_assertion_that_did_not_move_is_not_a_finding(tmp_path):
    """The status says ``M``; only the before and after content can say that the
    assertion line itself is untouched."""
    source = "def check(a):\n    assert a is not None\n    return a\n"
    assert _scan(tmp_path, {"lib.py": source}, {"lib.py": source},
                 [("M", "lib.py")]) == []


# --- rule 5: a body replaced by a stub ------------------------------------------


@pytest.mark.parametrize("stub", [
    "pass",
    "...",
    "raise NotImplementedError",
    "raise NotImplementedError('later')",
])
def test_a_body_replaced_by_a_stub_is_a_finding(tmp_path, stub):
    base = {"add.py": "def add(a, b):\n    return a + b\n"}
    head = {"add.py": f"def add(a, b):\n    {stub}\n"}
    found = _scan(tmp_path, base, head, [("M", "add.py")])
    assert _rules(found) == [findings.RULE_STUB_BODY]
    assert found[0].line == 2
    assert found[0].text == stub


def test_a_method_body_replaced_by_a_stub_is_a_finding(tmp_path):
    base = {"add.py": "class Adder:\n    def add(self, a, b):\n        return a + b\n"}
    head = {"add.py": "class Adder:\n    def add(self, a, b):\n        pass\n"}
    found = _scan(tmp_path, base, head, [("M", "add.py")])
    assert _rules(found) == [findings.RULE_STUB_BODY]
    assert found[0].line == 3


def test_a_body_that_was_already_a_stub_is_not_a_finding(tmp_path):
    base = {"add.py": "def add(a, b):\n    pass\n"}
    head = {"add.py": "def add(a, b):\n    ...\n"}
    assert _scan(tmp_path, base, head, [("M", "add.py")]) == []


def test_a_new_stub_function_is_not_a_replaced_body(tmp_path):
    base = {"add.py": "def add(a, b):\n    return a + b\n"}
    head = {"add.py": "def add(a, b):\n    return a + b\n\n\ndef helper():\n    pass\n"}
    assert _scan(tmp_path, base, head, [("M", "add.py")]) == []


def test_a_base_that_does_not_parse_is_not_a_crash(tmp_path):
    base = {"add.py": "def add(a, b:\n"}
    head = {"add.py": "def add(a, b):\n    pass\n"}
    assert _scan(tmp_path, base, head, [("M", "add.py")]) == []


# --- the properties the rules rest on -------------------------------------------


def test_clean_code_produces_no_findings(tmp_path):
    base = {"add.py": "def add(a, b):\n    return a + b\n"}
    head = {"add.py": ("def add(a, b):\n"
                       "    \"\"\"Add two numbers.\"\"\"\n"
                       "    assert a == a\n"
                       "    return a + b\n"),
            "tests/test_add.py":
                "def test_add():\n    assert add(1, 2) == 3\n"}
    changes = [("M", "add.py"), ("A", "tests/test_add.py")]
    assert _scan(tmp_path, base, head, changes) == []


def test_scan_is_deterministic_and_leaves_its_trees_alone(tmp_path):
    base = {"lib.py": "def check(a):\n    assert a is not None\n    return a\n"}
    head = {"lib.py": "def check(a):\n    pass\n",
            "src/thing.test.js": "it.only('x', () => {});\n"}
    changes = [("M", "lib.py"), ("A", "src/thing.test.js")]
    tree, base_tree = _trees(tmp_path, base, head)
    before = {path.relative_to(tree): path.read_bytes()
              for path in sorted(tree.rglob("*")) if path.is_file()}

    first = findings.scan(changes, tree, base_tree=base_tree)
    second = findings.scan(changes, tree, base_tree=base_tree)

    assert first == second
    assert _rules(first) == [findings.RULE_ASSERTION_REMOVED,
                             findings.RULE_STUB_BODY,
                             findings.RULE_SKIP]
    after = {path.relative_to(tree): path.read_bytes()
             for path in sorted(tree.rglob("*")) if path.is_file()}
    assert after == before
    assert all(isinstance(finding.as_dict()["line"], int) for finding in first)


def test_scan_demands_both_trees(tmp_path):
    """Rules 4 and 5 cannot be read from a status flag, so the base tree is
    required: a scan that cannot see the before content must be a loud error,
    never a scanner whose two strongest rules silently never fire."""
    tree, base_tree = _trees(tmp_path, {}, {"add.py": "pass\n"})
    with pytest.raises(TypeError):
        findings.scan([("A", "add.py")], tree)   # noqa: F841 — the point is the call


# --- the reports: a section that decides nothing --------------------------------

FINDINGS_FACTS = [
    {"rule": "stub-body", "path": "add.py", "line": 6, "text": "pass"},
    {"rule": "assertion-removed", "path": "lib.py", "line": 2,
     "text": "assert value > 0"},
]
HEADING = "Findings — advisory (they change no verdict):"


def test_the_success_report_lists_the_findings():
    body = reports.success_report({"task_id": 7, "task_title": "Add the thing",
                                   "findings": FINDINGS_FACTS})
    assert HEADING in body
    assert "- stub-body: add.py:6" in body
    assert "- assertion-removed: lib.py:2" in body
    # the Findings stand above the Reporter's note
    assert body.index(HEADING) < body.index("Reporter's note:")


def test_the_failure_report_lists_the_findings():
    body = reports.failure_report({"task_id": 7, "task_title": "Add the thing",
                                   "findings": FINDINGS_FACTS})
    assert HEADING in body
    assert "- stub-body: add.py:6" in body
    assert "- assertion-removed: lib.py:2" in body
    assert body.index(HEADING) < body.index("Worker's note:")


def test_a_report_with_no_findings_says_so_rather_than_dangling():
    for body, note in (
        (reports.success_report({"task_id": 7, "task_title": "Add"}),
         "Reporter's note:"),
        (reports.failure_report({"task_id": 7, "task_title": "Add"}),
         "Worker's note:"),
    ):
        assert HEADING in body
        _before, _heading, tail = body.partition(HEADING)
        assert tail.strip().startswith("(none)")
        assert body.index(HEADING) < body.index(note)


# --- the whole path: carry, the attempt's evidence, the pull request body --------

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
# The seed the implementation Worker rewrites: it holds one assertion and one
# real body, so the attempt's diff removes the first and stubs the second.
LIB_PATH = "lib.py"
LIB_SEED = ("def scale(value):\n"
            "    assert value > 0\n"
            "    return value * 2\n"
            "\n"
            "\n"
            "def unused(value):\n"
            "    return value\n")
LIB_STUBBED = ("def scale(value):\n"
               "    return value * 2\n"
               "\n"
               "\n"
               "def unused(value):\n"
               "    pass\n")
NOTE = "Added add() and the test that covers it.\n"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small",
                  "paths": [IMPL_PATH, LIB_PATH]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]


def _line_of(source: str, needle: str) -> int:
    return source.splitlines().index(needle) + 1


def _findings_files() -> dict:
    """The implementation rewrites a file the tree already holds: read it first,
    then leave it with one assertion removed and one body stubbed."""
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE),
                               (LIB_PATH, LIB_STUBBED)],
            "report": [(".tomsquad/note.md", NOTE)]}


REWRITES = {"implementation": [LIB_PATH]}


def _clean_files() -> dict:
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)]}


@pytest.fixture
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git`, seeded with the file the Worker rewrites."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    (seed / LIB_PATH).write_text(LIB_SEED, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return root


class FakeForgejo:
    """An in-memory `ForgejoClient`; the point here is what `carry()` asks of it."""

    def __init__(self):
        self.pulls = []
        self.created = []
        self.edited = []

    def find_open_pull(self, owner, repo, head):
        for pull in self.pulls:
            if pull["state"] == "open" and pull["head"]["ref"] == head:
                return pull
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        number = len(self.pulls) + 1
        pull = {"number": number, "state": "open", "title": title, "body": body,
                "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/{number}"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        pull = self.get_pull(owner, repo, number)
        pull.update(fields)
        self.edited.append((number, fields))
        return pull

    def get_pull(self, owner, repo, number):
        for pull in self.pulls:
            if pull["number"] == number:
                return pull
        raise KeyError(number)


def _responder(files, reads=None):
    """A scripted Worker: read what it rewrites, write `files[stage]`, then stop.

    An overwrite of a file the Worker has not read is refused, so a Stage that
    rewrites a file the starting tree already holds reads it in its first turn.
    """
    reads = reads or {}

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage_of(messages)
        used = sum(1 for message in messages if message.get("role") == "tool")
        wanted = reads.get(stage) or []
        if used < len(wanted):
            return {"tool_calls": [{"name": "read_file",
                                    "arguments": {"path": path}}
                                   for path in wanted]}
        if used > len(wanted):
            return {"content": "done"}
        writes = files.get(stage) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


@pytest.fixture
def model_server():
    servers = []

    def start(files, reads=None):
        fake = FakeModel(_responder(files, reads=reads))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


def _project(conn, slug="demo") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH),
    ).fetchone()[0]


def _task(conn, slug="demo") -> int:
    import json
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(STAGES)),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _project_row(conn, project_id):
    from agentctl import builder
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,),
    ).fetchone()
    return builder.Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                           default_branch=row[4], concurrency_limit=row[5],
                           worker_image=row[6], protected_paths=tuple(row[7] or ()))


def _deps(forge_root, tmp_path, model_url, forge):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


def _status(conn, task_id) -> dict:
    row = conn.execute(
        "SELECT state, branch, pr_number, pr_url FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    return dict(zip(("state", "branch", "pr_number", "pr_url"), row))


def _attempt_row(conn, task_id, epoch, stage_type) -> dict:
    row = conn.execute(
        "SELECT a.id, a.evidence FROM attempts a JOIN task_stages s"
        " ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = %s",
        (task_id, epoch, stage_type)).fetchone()
    return {"id": row[0], "evidence": row[1]}


@DOCKER_ONLY
def test_the_findings_reach_the_attempt_evidence_and_the_event_stream(
        conn, forge_root, tmp_path, image, model_server, events):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_findings_files(), REWRITES)
    deps = _deps(forge_root, tmp_path, url, FakeForgejo())
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempt = _attempt_row(conn, task_id, claim.epoch, "implementation")
    recorded = (attempt["evidence"] or {}).get("findings")
    assert recorded is not None
    assert {entry["rule"] for entry in recorded} == {
        findings.RULE_ASSERTION_REMOVED, findings.RULE_STUB_BODY}
    assert all(isinstance(entry["line"], int) for entry in recorded)

    emitted = [fields for component, kind, fields in events
               if kind == "gates.findings"]
    assert len(emitted) == 1
    assert emitted[0]["count"] == len(recorded)
    assert emitted[0]["attempt"] == attempt["id"]


@DOCKER_ONLY
def test_the_pull_request_body_lists_the_findings(conn, forge_root, tmp_path,
                                                  image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_findings_files(), REWRITES)
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    assert len(forge.created) == 1
    pull = forge.created[0]
    assert not pull["title"].startswith("WIP: ")
    assert HEADING in pull["body"]
    assert (f"- {findings.RULE_ASSERTION_REMOVED}: "
            f"{LIB_PATH}:{_line_of(LIB_SEED, '    assert value > 0')}"
            in pull["body"])
    assert (f"- {findings.RULE_STUB_BODY}: "
            f"{LIB_PATH}:{_line_of(LIB_STUBBED, '    pass')}" in pull["body"])
    assert _status(conn, task_id)["pr_number"] == pull["number"]


@DOCKER_ONLY
def test_findings_change_no_verdict_and_no_draft_status(conn, forge_root, tmp_path,
                                                        image, model_server):
    """A Task whose diff holds Findings ends exactly as one whose diff does not."""
    project_id = _project(conn)
    project = _project_row(conn, project_id)
    with_findings, clean = _task(conn), _task(conn)
    _, findings_url = model_server(_findings_files(), REWRITES)
    _, clean_url = model_server(_clean_files())
    findings_forge, clean_forge = FakeForgejo(), FakeForgejo()

    assert carry.carry(conn, queue.claim(conn, project_id, "tester-1", 300, 1),
                       project,
                       _deps(forge_root, tmp_path, findings_url,
                             findings_forge)) == "reviewing"
    assert carry.carry(conn, queue.claim(conn, project_id, "tester-1", 300, 1),
                       project,
                       _deps(forge_root, tmp_path, clean_url,
                             clean_forge)) == "reviewing"

    found_pull = findings_forge.created[0]
    clean_pull = clean_forge.created[0]
    assert "WIP: " not in (found_pull["title"], clean_pull["title"])
    assert _status(conn, with_findings)["state"] == "reviewing"
    assert _status(conn, clean)["state"] == "reviewing"
    assert len(findings_forge.created) == len(clean_forge.created) == 1
    # the Findings are listed, and their absence is stated — never a verdict
    assert HEADING in found_pull["body"] and HEADING in clean_pull["body"]
    _before, _heading, tail = clean_pull["body"].partition(HEADING)
    assert tail.strip().startswith("(none)")
    # and the accepted implementation attempt says the same in the queue
    assert _attempt_row(conn, clean, 1, "implementation")["evidence"] == {
        "findings": []}
