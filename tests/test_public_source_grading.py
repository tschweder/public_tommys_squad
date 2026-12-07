"""tests/test_public_source_grading.py — grading with the fix's own
held-back test.

The pass grades a case with the fix's own
held-back test, run on the pull request's head in the pass's own fresh Sandbox,
recording ``solved``, ``not-solved`` or ``regressed`` beside the system's gate
verdict; the gate's verdict is never the score.

The held-back test is the fix commit's own test file, which the Worker never saw
— the case's base commit predates it. ``grade`` clones the **imported** repository
(never upstream), runs the case's command on a clean export of the base commit
and on a clean export of the pull request's head, writes the fix commit's test
files into both, and reduces the two JUnit reports to one of the three words.
The base run is what makes ``regressed`` mean something: a test that was green
before the patch and fails after it, read as more failing tests than the base run
had (``junit.parse`` counts, never a model's claim about its own work).

The three verdicts are proven twice — against a local fixture repository with the
Sandbox report faked (fast tier), and against a real sealed Sandbox running real
pytest (``requires_docker``). The grader's read-only rule and the "beside, never
as" rule are proven on their own.

The system's verdict comes from the queue's own attempt rows and is recorded
**beside** the grade, never as it: a Task whose gates were green and whose patch
still fails the fix's own test is the software passing its own test and failing
reality, and the two must stay legible as two.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cases, debuglog, public_source, queue, sandbox  # noqa: E402
from _support import _git, events, image, requires_docker  # noqa: E402,F401

#: One case's command: pytest's own JUnit report into the path the gate exports
#: as ``$TOMSQUAD_JUNIT``. It is the manifest's own command, pinned.
COMMAND = ("python3 -m pytest -q -p no:cacheprovider "
           "--junitxml=$TOMSQUAD_JUNIT tests")

#: The plan the Planner files: three Stages.
PLAN_JSON = json.dumps([
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_utils.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["widget.py"]}]},
    {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]},
])

TITLE = "Fix the widget"
BODY = "The Task as the Planner wrote it.\n"


# --- the fixture repository -----------------------------------------------------

WIDGET_BASE = "def answer():\n    return 1\n"
WIDGET_FIXED = "def answer():\n    return 2\n"
SMOKE = ("import widget\n\n\ndef test_smoke():\n"
         "    assert widget.answer() is not None\n")
HELD_BACK = ("import widget\n\n\ndef test_exact():\n"
             "    assert widget.answer() == 2\n")
BROKEN = "def test_broken():\n    assert False\n"


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> None:
    _git("add", "-A", cwd=root)
    _git("-c", "user.email=case@localhost", "-c", "user.name=case",
         "commit", "-m", message, cwd=root)


def _sha(root: Path, ref: str) -> str:
    return _git("rev-parse", ref, cwd=root).stdout.strip()


def _repository(tmp_path, *, head_files: dict, head_deletes: tuple = ()):
    """A repository holding the whole history: base, fix, and the Task's head.

    The base commit predates the held-back test file — it exists only at the fix
    commit — so the base run is red only because ``grade`` writes the fix commit's
    test files in by ref. The head is the Worker's own patch, on ``task/1``, the
    branch a Task's pull request has.
    """
    root = tmp_path / "acme" / "widget.git"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)],
                   capture_output=True, check=True)
    _write(root, "widget.py", WIDGET_BASE)
    _write(root, "tests/test_smoke.py", SMOKE)
    _commit(root, "base")
    base = _sha(root, "HEAD")

    _write(root, "widget.py", WIDGET_FIXED)
    _write(root, "tests/test_exact.py", HELD_BACK)
    _commit(root, "fix")
    fix = _sha(root, "HEAD")

    _git("checkout", "-q", "-b", "task/1", base, cwd=root)
    for name in head_deletes:
        (root / name).unlink()
    for name, text in head_files.items():
        _write(root, name, text)
    _commit(root, "head")
    head = _sha(root, "HEAD")

    # The fixture is reached through the internal Forgejo URL ``grade`` builds:
    # ``<forge_url>/<owner>/<repo>.git`` — never the case's foreign clone_addr.
    return root, base, fix, head


def _manifest(tmp_path, *, base: str, fix: str) -> dict:
    raw = {
        "slug": "acme-widget",
        # `repo` is the import pair; the clone address is upstream, and a
        # different pair.
        "repo": "acme/widget",
        "clone_addr": "https://example.invalid/upstream/acme-widget.git",
        "base_commit": base,
        "fix_commit": fix,
        "test_paths": ["tests/test_exact.py"],
        "test_command": COMMAND,
        "issue": "config/cases/acme-widget/issue.md",
        "profiles": {"test": "testwriter", "implementation": "implementer-small",
                     "report": "reporter"},
        "overlay": "docker/worker/overlays/acme.Dockerfile",
    }
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return cases.load_case(path)


# --- the fake forge and the dependency bundle ------------------------------------


class _Forge:
    """The one Forgejo read the grader is allowed: the pull request's own state."""

    def __init__(self, head_sha: str):
        self.head_sha = head_sha
        self.calls: list = []

    def get_pull(self, owner, repo, number):
        self.calls.append((owner, repo, number))
        return {"number": number, "state": "open",
                "head": {"ref": "task/1", "sha": self.head_sha}}


@dataclass
class _Deps:
    forge: object
    forge_url: str
    git_user: str = ""
    git_token: str = ""
    root: Path = field(default_factory=lambda: Path("."))


def _seed_project(conn, case: dict, *, slug: str = "acme-widget") -> None:
    owner, _, repo = case["repo"].partition("/")
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)",
                 (slug, owner, repo))
    conn.commit()


def _task_id(conn, case: dict) -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, %s, %s, %s, %s::jsonb, 0, %s)",
        ("acme-widget", TITLE, BODY, case["test_command"], PLAN_JSON, "planner"),
    ).fetchone()[0]
    # The Task is in ``reviewing`` by the time the pass grades it, and a parked
    # Task may only leave parked through the human's own release. The
    # test sets the pull-request fields the grader reads and leaves the state
    # where the Planner put it: the grader has no business reading state.
    conn.execute("UPDATE tasks SET pr_number = 7, branch = 'task/1' WHERE id = %s",
                 (task_id,))
    conn.commit()
    return task_id


# --- the fake sandbox ------------------------------------------------------------


class _Box:
    """One fake Sandbox: it hands back the report it was queued with."""

    def __init__(self, name: str, report: bytes | None, *, fail_copy: bool = False,
                 timed_out: bool = False):
        self.name = name
        self.report = report
        self.fail_copy = fail_copy
        self.timed_out = timed_out
        self.destroyed = False
        self.commands: list = []

    def copy_in(self, src) -> None:
        if self.fail_copy:
            raise sandbox.SandboxError("the Sandbox refused the copy")

    def exec(self, command, *, timeout, stdin=None):
        self.commands.append(command)
        return sandbox.ExecResult(137 if self.timed_out else 0, "", False, self.timed_out)

    def read_file(self, path, *, max_bytes=5_000_000, deadline=30):
        return self.report

    def destroy(self) -> None:
        self.destroyed = True


class _FakeSandboxFactory:
    """Build a fresh fake Sandbox per call, from a queue of reports."""

    def __init__(self, reports, *, fail_copy: bool = False, timed_out: bool = False):
        self.reports = list(reports)
        self.fail_copy = fail_copy
        self.timed_out = timed_out
        self.created: list[_Box] = []

    def __call__(self, image, name, labels):
        report = self.reports.pop(0) if self.reports else None
        box = _Box(name, report, fail_copy=self.fail_copy, timed_out=self.timed_out)
        self.created.append(box)
        return box


def _xml(cases: list[tuple[str, str]]) -> bytes:
    """A JUnit report from ``(name, "" | "failure" | "error")`` pairs."""
    parts = []
    for name, kind in cases:
        if kind:
            parts.append(f'<testcase classname="tests" name="{name}">'
                         f'<{kind} message="{kind}"/></testcase>')
        else:
            parts.append(f'<testcase classname="tests" name="{name}"/>')
    return ('<testsuite>' + "".join(parts) + "</testsuite>").encode()


def _grade_offline(conn, tmp_path, monkeypatch, *, base_xml=None, head_xml=None,
                   head_files, head_deletes=(), fail_copy=False, with_task=True,
                   fake_sandbox=True, timed_out=False):
    repository, base, fix, head = _repository(
        tmp_path, head_files=head_files, head_deletes=head_deletes)
    case = _manifest(tmp_path, base=base, fix=fix)
    _seed_project(conn, case)
    task_id = _task_id(conn, case) if with_task else None
    factory = None
    if fake_sandbox:
        factory = _FakeSandboxFactory([base_xml, head_xml], fail_copy=fail_copy,
                                      timed_out=timed_out)
        monkeypatch.setattr(public_source, "_new_sandbox", factory)
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.delenv("TMPDIR", raising=False)
    deps = _Deps(forge=_Forge(head), forge_url=str(tmp_path))
    return case, head, deps, factory, task_id


# --- the module's own shape ------------------------------------------------------

FORBIDDEN_CALLS = ("push", "create_pull", "transition", "settle")


def _tree() -> ast.AST:
    return ast.parse((ROOT / "agentctl" / "public_source.py").read_text(encoding="utf-8"),
                     filename="agentctl/public_source.py")


def test_the_grader_calls_none_of_the_forbidden_operations():
    """No push, no pull request, no transition and no settle, anywhere in it."""
    called: set[str] = set()
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called.add(node.func.attr)

    assert called & set(FORBIDDEN_CALLS) == set(), called & set(FORBIDDEN_CALLS)


def test_the_grade_vocabulary_is_the_three_words():
    assert public_source.GRADE_VERDICTS == ("solved", "not-solved", "regressed")


# --- the three verdicts, against a local fixture ---------------------------------


def test_grade_is_solved_when_the_held_back_test_passes(conn, tmp_path, monkeypatch):
    case, head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "")]),
        head_files={"widget.py": WIDGET_FIXED})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "solved"
    assert result["head_sha"] == head
    assert result["command"] == COMMAND
    assert set(result) == {"verdict", "junit", "head_sha", "command", "evidence_path"}
    assert result["junit"]["tests"] == 2
    assert result["junit"]["failures"] == 0
    assert len(factory.created) == 2, "a fresh Sandbox per run, never a reused one"


def test_grade_is_not_solved_when_the_held_back_test_still_fails(conn, tmp_path,
                                                                 monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_files={"README.md": "no change to the code\n"})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "not-solved"
    assert result["junit"]["failures"] == 1


def test_grade_is_regressed_when_more_tests_fail_than_at_the_base(conn, tmp_path,
                                                                  monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "failure"),
                       ("test_broken", "failure")]),
        head_files={"README.md": "x\n", "tests/test_broken.py": BROKEN})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "regressed"


def test_grade_is_not_solved_when_the_report_does_not_parse(conn, tmp_path, monkeypatch):
    """A held-back test that fails to collect is not-solved, never solved."""
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=b"this is not xml",
        head_files={"README.md": "x\n"})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "not-solved"
    assert result["junit"] is None
    evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    assert "parse" in evidence["head"]["note"].lower(), evidence["head"]


# --- fresh, disposed, on every path ----------------------------------------------


def test_each_run_gets_a_fresh_sandbox_and_disposes_it(conn, tmp_path, monkeypatch):
    case, _head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "")]),
        head_files={"widget.py": WIDGET_FIXED})

    public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    names = [box.name for box in factory.created]
    assert len(names) == 2
    assert names[0] != names[1], "a run never reuses another run's Sandbox"
    assert all(box.destroyed for box in factory.created), (
        "every Sandbox the grader creates is disposed")


def test_the_sandbox_is_disposed_when_a_run_raises(conn, tmp_path, monkeypatch):
    case, _head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"README.md": "x\n"}, fail_copy=True)

    with pytest.raises(sandbox.SandboxError):
        public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert factory.created, "the grader created its own Sandbox"
    assert all(box.destroyed for box in factory.created), (
        "a raised run still disposes the Sandbox")


def test_the_sandbox_is_disposed_when_a_run_times_out(conn, tmp_path, monkeypatch):
    """A timed-out run is not-solved, and it still disposes its Sandbox."""
    case, _head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=None, head_files={"widget.py": WIDGET_FIXED}, timed_out=True)

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "not-solved"
    assert result["junit"] is None
    assert all(box.destroyed for box in factory.created), (
        "a timed-out run still disposes the Sandbox")


def test_the_grader_refuses_a_task_with_no_pull_request(conn, tmp_path, monkeypatch):
    """No pull request, no head to grade: one sentence, never a traceback."""
    case, _head, deps, _factory, _task = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"README.md": "x\n"}, with_task=False)

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.grade(conn, case, {"id": 1, "pr_number": None}, deps=deps)

    assert "pull request" in str(caught.value).lower()
    assert "\n" not in str(caught.value)


# --- the system's verdict, beside and never as ------------------------------------


def _seed_attempt(conn, task_id: int, *, outcome: str, reason: str,
                  tests_total: int, tests_failed: int) -> None:
    plan = queue.plan(conn, task_id)
    stage = plan["stages"][0]
    worker = stage["workers"][0]
    attempt = queue.start_attempt(conn, task_id=task_id, epoch=1, stage_id=stage["id"],
                                  worker_id=worker["id"], attempt_no=1,
                                  base_sha="a" * 40, model_id="fake")
    queue.finish_attempt(conn, attempt, outcome=outcome, reason=reason,
                         tests_total=tests_total, tests_failed=tests_failed,
                         tests_errors=0, tests_skipped=0)


def test_system_verdict_reads_the_gates_own_verdict_and_counts(conn, tmp_path):
    case = _manifest(tmp_path, base="a" * 40, fix="b" * 40)
    _seed_project(conn, case)
    task_id = _task_id(conn, case)
    _seed_attempt(conn, task_id, outcome="fail",
                  reason="green: the run has failing tests",
                  tests_total=3, tests_failed=1)

    verdict = public_source.system_verdict(conn, task_id)

    assert verdict["verdict"] == "fail"
    assert verdict["gate"] == "green"
    assert verdict["stage"] == "test"
    assert verdict["tests"] == {"total": 3, "failed": 1, "errors": 0, "skipped": 0}


def test_the_systems_verdict_is_recorded_beside_and_never_as_the_grade(
        conn, tmp_path, monkeypatch, events):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "")]),
        head_files={"widget.py": WIDGET_FIXED})
    # The system's own gates say the work failed; the fix's own test says it is
    # solved. Both are true, and the grade is not the system's opinion.
    _seed_attempt(conn, task_id, outcome="fail",
                  reason="green: the run has failing tests",
                  tests_total=3, tests_failed=1)

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)
    system = public_source.system_verdict(conn, task_id)

    assert result["verdict"] == "solved"
    assert system["verdict"] == "fail"
    assert result["verdict"] != system["verdict"]

    evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["verdict"] == "solved", "the grade's own field is the grade"
    assert evidence["system"]["verdict"] == "fail", (
        "the system's verdict is recorded beside the grade, in its own field")


def test_a_failing_gate_does_not_change_the_grade(conn, tmp_path, monkeypatch):
    """The grader decides from its own runs, never from the Task's attempts."""
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", ""), ("test_exact", "failure")]),
        head_xml=_xml([("test_smoke", ""), ("test_exact", "")]),
        head_files={"widget.py": WIDGET_FIXED})
    _seed_attempt(conn, task_id, outcome="fail", reason="red: no failures",
                  tests_total=1, tests_failed=1)

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "solved"


def test_the_module_declares_its_registered_component():
    assert public_source.COMPONENT == "public.source"
    assert debuglog.COMPONENTS["public.source"]


# --- the three verdicts against a real Sandbox ------------------------------------


@requires_docker
def test_grade_solves_a_case_the_worker_fixed(conn, tmp_path, monkeypatch, image):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch, fake_sandbox=False,
        head_files={"widget.py": WIDGET_FIXED})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "solved", result
    assert result["junit"]["failures"] == 0
    assert result["junit"]["errors"] == 0


@requires_docker
def test_grade_reports_not_solved_when_the_bug_remains(conn, tmp_path, monkeypatch, image):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch, fake_sandbox=False,
        head_files={"README.md": "x\n"})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "not-solved", result
    assert result["junit"]["failures"] >= 1


@requires_docker
def test_grade_reports_regressed_when_the_patch_breaks_a_green_test(
        conn, tmp_path, monkeypatch, image):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch, fake_sandbox=False,
        head_files={"README.md": "x\n", "tests/test_broken.py": BROKEN})

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "regressed", result
