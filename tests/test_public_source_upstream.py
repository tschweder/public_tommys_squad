"""tests/test_public_source_upstream.py — upstream mode, a patch for
an issue that is still open.

The default mode solves cases
whose fix already exists. Upstream mode is the other direction — an issue that is
still open today, worked to produce a patch the **human** may hand upstream.
Nothing can be graded the same way: an open issue has no fix and therefore no
held-back test. What can be established mechanically is that the patch breaks
nothing — the repository's own suite stays green on the head — and what cannot is
whether it fixes the issue, which is the human's judgement with the diff and the
issue side by side.

So the case kind decides which keys a manifest needs (``agentctl/cases.py``); the
base is **today's default-branch tip**, taken and recorded when the case starts,
and the record says the base moves between runs; the grading vocabulary is
``no-regression``, ``regressed`` or ``inconclusive`` and ``solved`` is not in it;
and the patch is a ``git format-patch`` file written into the pass's evidence
directory, for the human to submit or not.

Everything here is offline and costs nothing: ``upstream_case`` is driven against
a **local fixture repository** (no network, no Forgejo, no token), the grading
against a local fixture with the Sandbox report faked (fast tier) and against a
real sealed Sandbox running real pytest (``requires_docker``), and the patch
against a real local git checkout. No model is called anywhere.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cases, debuglog, public_source, queue, sandbox  # noqa: E402
from agentctl import workspace  # noqa: E402
from _support import _git, events, image, requires_docker  # noqa: E402,F401

#: The repository's own command: pytest's JUnit report into the path the gate
#: exports as ``$TOMSQUAD_JUNIT``. It is the manifest's command,
#: pinned, and upstream mode runs it exactly as the repository does.
COMMAND = ("python3 -m pytest -q -p no:cacheprovider "
           "--junitxml=$TOMSQUAD_JUNIT tests")

PLAN_JSON = json.dumps([
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_utils.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["widget.py"]}]},
    {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]},
])

TITLE = "Handle empty bytes in echo"
BODY = "The Task as the Planner wrote it.\n"

HELD_BACK_KEYS = ("base_commit", "fix_commit", "test_paths")
COMMON_KEYS = ("slug", "repo", "clone_addr", "test_command", "issue", "profiles",
               "overlay")


# --- the fixtures -----------------------------------------------------------------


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


WIDGET_BASE = "def answer():\n    return 1\n"
WIDGET_PATCHED = "def answer():\n    return 2\n"
WIDGET_OTHER = "def answer():\n    return 3\n"
SMOKE = ("import widget\n\n\ndef test_smoke():\n"
         "    assert widget.answer() is not None\n")
BROKEN = "def test_broken():\n    assert False\n"


def _fixture(tmp_path, *, head_files, head_deletes=()):
    """A local repository: a default branch, then the Task's head on ``task/1``.

    ``main`` holds the base (today's tip when the case started); the head is the
    Worker's own patch. Nothing here is upstream — ``upstream_case`` and the
    grader both read the *imported* copy through the internal Forgejo URL.
    """
    root = tmp_path / "acme" / "widget.git"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)],
                   capture_output=True, check=True)
    _write(root, "widget.py", WIDGET_BASE)
    _write(root, "tests/test_smoke.py", SMOKE)
    _commit(root, "base")
    base = _sha(root, "HEAD")

    _git("checkout", "-q", "-b", "task/1", base, cwd=root)
    for name in head_deletes:
        (root / name).unlink()
    for name, text in head_files.items():
        _write(root, name, text)
    _commit(root, "head")
    head = _sha(root, "HEAD")
    # Leave the repository's HEAD where the imported copy's is: on the default
    # branch. The Task's head stays on ``task/1``, exactly as Forgejo keeps it.
    _git("checkout", "-q", "main", cwd=root)
    return root, base, head


def _raw(**overrides) -> dict:
    """An upstream manifest: no base_commit, no fix_commit, no test_paths."""
    raw = {
        "slug": "acme-widget",
        # `repo` is the import pair; the clone address is upstream and is a
        # different pair. Nothing here reads upstream: both
        # graders clone the imported copy through the internal Forgejo.
        "repo": "acme/widget",
        "clone_addr": "https://example.invalid/upstream/acme-widget.git",
        "mode": "upstream",
        "test_command": COMMAND,
        "issue": "config/cases/acme-widget/issue.md",
        "profiles": {"test": "testwriter", "implementation": "implementer-small",
                     "report": "reporter"},
        "overlay": "docker/worker/overlays/acme.Dockerfile",
    }
    raw.update(overrides)
    return raw


def _manifest(tmp_path, **overrides) -> dict:
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(_raw(**overrides), sort_keys=False),
                    encoding="utf-8")
    return cases.load_case(path)


def _evidence(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.delenv("TMPDIR", raising=False)
    return public_source.evidence_root()


# --- the case kind (PART 1) -------------------------------------------------------


def test_an_upstream_manifest_needs_no_base_fix_or_test_paths(tmp_path):
    case = _manifest(tmp_path)

    assert case["mode"] == "upstream"
    assert case["base_commit"] is None
    assert case["fix_commit"] is None
    assert case["test_paths"] == []
    assert tuple(case) == cases.CASE_KEYS


def test_an_absent_mode_is_the_historical_case(tmp_path):
    raw = _raw()
    raw.pop("mode")
    raw.update({"base_commit": "a" * 40, "fix_commit": "b" * 40,
                "test_paths": ["tests/test_utils.py"]})
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    case = cases.load_case(path)

    assert case["mode"] == "historical"
    assert case["base_commit"] == "a" * 40


@pytest.mark.parametrize("key", HELD_BACK_KEYS)
def test_a_historical_manifest_without_a_held_back_key_is_refused_by_name(
        tmp_path, key):
    raw = _raw(mode="historical", base_commit="a" * 40, fix_commit="b" * 40,
               test_paths=["tests/test_utils.py"])
    raw.pop(key)
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(path)

    assert key in str(caught.value), str(caught.value)


@pytest.mark.parametrize("key", HELD_BACK_KEYS)
def test_an_upstream_manifest_naming_a_held_back_key_is_refused_by_name(
        tmp_path, key):
    """An issue still open has no fix, so its manifest may not name one."""
    values = {"base_commit": "a" * 40, "fix_commit": "b" * 40,
              "test_paths": ["tests/test_utils.py"]}
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(_raw(**{key: values[key]}), sort_keys=False),
                    encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(path)

    assert key in str(caught.value), str(caught.value)


def test_an_unknown_mode_is_refused_by_name(tmp_path):
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(_raw(mode="sometimes"), sort_keys=False),
                    encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(path)

    assert "mode" in str(caught.value), str(caught.value)


@pytest.mark.parametrize("key", COMMON_KEYS)
def test_an_upstream_manifest_still_requires_the_common_keys(tmp_path, key):
    raw = _raw()
    raw.pop(key)
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(path)

    assert key in str(caught.value), str(caught.value)


def test_an_upstream_case_has_no_held_back_test(tmp_path):
    case = _manifest(tmp_path)

    with pytest.raises(cases.CaseRefused) as caught:
        cases.held_back(case, read_ref=lambda path, ref: b"")

    assert "fix_commit" in str(caught.value)
    assert "\n" not in str(caught.value)


def test_an_upstream_case_still_requires_the_junit_command(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        _manifest(tmp_path, test_command="python3 -m pytest -q tests")

    assert "$TOMSQUAD_JUNIT" in str(caught.value)


# --- the base taken from today (PART 1) -------------------------------------------


def test_upstream_case_records_the_default_tip_and_when_it_took_it(
        tmp_path, monkeypatch, events):
    root, base, _head = _fixture(tmp_path, head_files={})
    _evidence(tmp_path, monkeypatch)
    case = _manifest(tmp_path)

    record = public_source.upstream_case(case, repo_url=root.as_uri())

    assert record["base_commit"] == base
    assert record["default_branch"] == "main"
    taken = datetime.fromisoformat(record["taken_at"])
    assert taken is not None
    recorded = json.loads(
        (public_source.evidence_dir(case) / "upstream-base.json").read_text(
            encoding="utf-8"))
    assert recorded["base_commit"] == base
    assert recorded["taken_at"] == record["taken_at"]
    kinds = [kind for component, kind, _ in events
             if component == "public.source"]
    assert "public.source.upstream_base" in kinds


def test_upstream_case_says_the_base_moves_between_runs(tmp_path, monkeypatch):
    root, base, _head = _fixture(tmp_path, head_files={})
    _evidence(tmp_path, monkeypatch)
    case = _manifest(tmp_path)

    first = public_source.upstream_case(case, repo_url=root.as_uri())

    _git("checkout", "-q", "main", cwd=root)
    _write(root, "widget.py", WIDGET_OTHER)
    _commit(root, "today moved on")
    second = public_source.upstream_case(case, repo_url=root.as_uri())

    assert second["base_commit"] != first["base_commit"]
    assert "moves" in second["note"], second["note"]


def test_upstream_case_refuses_a_historical_case(tmp_path, monkeypatch):
    root, _base, _head = _fixture(tmp_path, head_files={})
    _evidence(tmp_path, monkeypatch)
    case = _manifest(tmp_path, mode="historical", base_commit="a" * 40,
                     fix_commit="b" * 40, test_paths=["tests/test_utils.py"])

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.upstream_case(case, repo_url=root.as_uri())

    message = str(caught.value)
    assert case["slug"] in message
    assert "upstream" in message
    assert "\n" not in message


def test_upstream_case_refuses_a_repository_it_cannot_read(tmp_path, monkeypatch):
    _evidence(tmp_path, monkeypatch)
    case = _manifest(tmp_path)

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.upstream_case(
            case, repo_url=(tmp_path / "nowhere.git").as_uri())

    message = str(caught.value)
    assert "nowhere.git" in message
    assert "\n" not in message


# --- the grading that cannot know (PART 2) ----------------------------------------


def test_the_upstream_vocabulary_never_contains_solved():
    assert public_source.UPSTREAM_VERDICTS == (
        "no-regression", "regressed", "inconclusive")
    assert "solved" not in public_source.UPSTREAM_VERDICTS
    # The historical grader's ``solved`` is a different vocabulary on purpose:
    # upstream mode cannot know whether the patch fixes the issue, so it may
    # never report one.
    assert "solved" in public_source.GRADE_VERDICTS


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


class _Box:
    def __init__(self, name: str, report: bytes | None):
        self.name = name
        self.report = report
        self.destroyed = False
        self.commands: list = []

    def copy_in(self, src) -> None:
        pass

    def exec(self, command, *, timeout, stdin=None):
        self.commands.append(command)
        return sandbox.ExecResult(0, "", False, False)

    def read_file(self, path, *, max_bytes=5_000_000, deadline=30):
        return self.report

    def destroy(self) -> None:
        self.destroyed = True


class _FakeSandboxFactory:
    def __init__(self, reports):
        self.reports = list(reports)
        self.created: list[_Box] = []

    def __call__(self, image, name, labels):
        report = self.reports.pop(0) if self.reports else None
        box = _Box(name, report)
        self.created.append(box)
        return box


def _xml(cases_: list[tuple[str, str]]) -> bytes:
    parts = []
    for name, kind in cases_:
        if kind:
            parts.append(f'<testcase classname="tests" name="{name}">'
                         f'<{kind} message="{kind}"/></testcase>')
        else:
            parts.append(f'<testcase classname="tests" name="{name}"/>')
    return ('<testsuite>' + "".join(parts) + "</testsuite>").encode()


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
    conn.execute("UPDATE tasks SET pr_number = 7, branch = 'task/1',"
                 " base_sha = %s WHERE id = %s",
                 (case.get("base_commit"), task_id))
    conn.commit()
    return task_id


def _grade_offline(conn, tmp_path, monkeypatch, *, head_files, base_xml=None,
                   head_xml=None, with_task=True, fake_sandbox=True,
                   case_base=None, recorded_base=None):
    repository, base, head = _fixture(tmp_path, head_files=head_files)
    case = _manifest(tmp_path)
    case["base_commit"] = base if case_base is None else case_base
    _seed_project(conn, case)
    task_id = _task_id(conn, case) if with_task else None
    factory = None
    if fake_sandbox:
        factory = _FakeSandboxFactory([base_xml, head_xml])
        monkeypatch.setattr(public_source, "_new_sandbox", factory)
    _evidence(tmp_path, monkeypatch)
    if recorded_base is not None:
        if recorded_base == "__fixture__":
            recorded_base = base
        public_source.evidence_dir(case).mkdir(parents=True, exist_ok=True)
        (public_source.evidence_dir(case) / "upstream-base.json").write_text(
            json.dumps({"base_commit": recorded_base}), encoding="utf-8")
    deps = _Deps(forge=_Forge(head), forge_url=str(tmp_path))
    return case, head, deps, factory, task_id


def test_grade_upstream_is_no_regression_when_the_suite_stays_green(
        conn, tmp_path, monkeypatch):
    case, head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"widget.py": WIDGET_PATCHED})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "no-regression"
    assert result["head_sha"] == head
    assert result["command"] == COMMAND
    assert set(result) == {"verdict", "junit", "head_sha", "command",
                           "evidence_path"}
    assert len(factory.created) == 2, "a fresh Sandbox per run"


def test_grade_upstream_is_regressed_when_a_green_test_now_fails(
        conn, tmp_path, monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", ""), ("test_broken", "failure")]),
        head_files={"tests/test_broken.py": BROKEN})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "regressed"


def test_grade_upstream_is_inconclusive_when_the_suite_is_not_green(
        conn, tmp_path, monkeypatch):
    """A failing suite that broke nothing that was green is not a regression,
    and it is certainly not solved."""
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "failure")]),
        head_xml=_xml([("test_smoke", "failure")]),
        head_files={"README.md": "x\n"})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "inconclusive"


def test_grade_upstream_is_inconclusive_when_the_report_does_not_parse(
        conn, tmp_path, monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=b"this is not xml",
        head_files={"README.md": "x\n"})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "inconclusive"
    assert result["junit"] is None


def test_grade_upstream_reads_the_recorded_base_when_the_case_has_none(
        conn, tmp_path, monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"widget.py": WIDGET_PATCHED},
        case_base="", recorded_base="__fixture__")
    written = json.loads(
        (public_source.evidence_dir(case) / "upstream-base.json").read_text(
            encoding="utf-8"))

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["base_sha"] == written["base_commit"]


def test_grade_upstream_refuses_a_task_with_no_pull_request(
        conn, tmp_path, monkeypatch):
    case, _head, deps, _factory, _task = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={}, with_task=False)

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.grade_upstream(conn, case, {"id": 1, "pr_number": None},
                                     deps=deps)

    assert "pull request" in str(caught.value).lower()
    assert "\n" not in str(caught.value)


def test_grade_upstream_disposes_its_sandboxes(conn, tmp_path, monkeypatch):
    case, _head, deps, factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"widget.py": WIDGET_PATCHED})

    public_source.grade_upstream(conn, case, {"id": task_id, "pr_number": 7},
                                 deps=deps)

    names = [box.name for box in factory.created]
    assert len(names) == 2 and names[0] != names[1]
    assert all(box.destroyed for box in factory.created)


def test_the_system_verdict_is_beside_and_never_as_the_upstream_grade(
        conn, tmp_path, monkeypatch):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch,
        base_xml=_xml([("test_smoke", "")]),
        head_xml=_xml([("test_smoke", "")]),
        head_files={"widget.py": WIDGET_PATCHED})
    plan = queue.plan(conn, task_id)
    stage = plan["stages"][0]
    worker = stage["workers"][0]
    attempt = queue.start_attempt(conn, task_id=task_id, epoch=1,
                                  stage_id=stage["id"], worker_id=worker["id"],
                                  attempt_no=1, base_sha="a" * 40,
                                  model_id="fake")
    queue.finish_attempt(conn, attempt, outcome="fail",
                         reason="green: the run has failing tests",
                         tests_total=3, tests_failed=1, tests_errors=0,
                         tests_skipped=0)

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)
    system = public_source.system_verdict(conn, task_id)

    assert result["verdict"] == "no-regression"
    assert system["verdict"] == "fail"
    evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["verdict"] == "no-regression"
    assert evidence["system"]["verdict"] == "fail"


# --- the patch (PART 2) -----------------------------------------------------------


def _checkout(root: Path, tmp_path: Path) -> workspace.Checkout:
    checkout = workspace.Checkout(
        tmp_path / "patch-checkout", clone_url=str(root), username="",
        token="", branch="case/upstream-patch")
    checkout.path.mkdir(parents=True, exist_ok=True)
    checkout._run("clone", "--quiet", str(root), ".", auth=False)
    # The Task's head is the branch its pull request has, not the default branch.
    checkout._run("checkout", "--quiet", "task/1", auth=False)
    return checkout


def test_patch_writes_a_format_patch_into_the_evidence_directory(
        tmp_path, monkeypatch):
    root, base, head = _fixture(tmp_path, head_files={"widget.py": WIDGET_PATCHED})
    evidence = _evidence(tmp_path, monkeypatch)
    checkout = _checkout(root, tmp_path)

    path = public_source.patch({"id": 12, "base_sha": base}, checkout=checkout)

    written = Path(path)
    assert written.is_file()
    assert evidence in written.parents, written
    body = written.read_text(encoding="utf-8")
    assert "diff --git" in body
    assert body.count(WIDGET_PATCHED.splitlines()[1]) >= 1
    assert checkout.head() == head


def test_patch_refuses_a_task_that_records_no_base(tmp_path, monkeypatch):
    root, _base, _head = _fixture(tmp_path, head_files={})
    _evidence(tmp_path, monkeypatch)
    checkout = _checkout(root, tmp_path)

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.patch({"id": 12, "base_sha": None}, checkout=checkout)

    assert "base" in str(caught.value).lower()
    assert "\n" not in str(caught.value)


# --- nothing leaves the machine (PART 3) ------------------------------------------


def _module_tree(relative: str) -> ast.AST:
    return ast.parse((ROOT / relative).read_text(encoding="utf-8"),
                     filename=relative)


def test_the_upstream_path_never_reaches_the_foreign_clone_address():
    """The module reads the imported copy through the internal Forgejo only.

    ``clone_addr`` is the upstream URL imported once; no code in the pass
    may read or write it, and no write call exists in the module at all. Its name
    may appear in a docstring that explains exactly that; a subscript of it in
    code, or a network client, may not.
    """
    tree = _module_tree("agentctl/public_source.py")
    imported: set[str] = set()
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called.add(node.func.attr)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            assert node.slice.value != "clone_addr", (
                "the pass reads the foreign clone_addr")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "get":
            for argument in node.args:
                if isinstance(argument, ast.Constant):
                    assert argument.value != "clone_addr", (
                        "the pass reads the foreign clone_addr")

    assert imported.isdisjoint({"urllib", "http", "socket", "requests"}), imported
    assert called.isdisjoint({"push", "create_pull", "merge", "transition",
                              "settle", "release", "requeue", "cancel"}), called


def test_grade_upstream_invents_no_held_back_test():
    """There is no fix for an open issue, so no held-back file is read or written."""
    tree = _module_tree("agentctl/public_source.py")
    graders = [node for node in ast.walk(tree)
               if isinstance(node, ast.FunctionDef)
               and node.name in ("grade_upstream", "_reduce_upstream")]
    assert graders, "grade_upstream is defined"
    for function in graders:
        source = ast.get_source_segment(
            (ROOT / "agentctl" / "public_source.py").read_text(encoding="utf-8"),
            function)
        assert "_write_held_back" not in source, function.name
        assert "held_back" not in source, function.name


def test_the_upstream_command_exists_and_grades_without_a_held_back_test():
    source = (ROOT / "scripts" / "run_public_source.py").read_text(encoding="utf-8")
    assert "upstream" in source
    assert "grade_upstream" in source
    assert "patch" in source


# --- the real Sandbox -------------------------------------------------------------


@requires_docker
def test_grade_upstream_keeps_the_repositorys_own_suite_green(conn, tmp_path,
                                                              monkeypatch, image):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch, fake_sandbox=False,
        head_files={"widget.py": WIDGET_PATCHED})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "no-regression", result
    assert result["junit"]["failures"] == 0
    assert result["junit"]["errors"] == 0


@requires_docker
def test_grade_upstream_reports_regressed_when_the_patch_breaks_a_green_test(
        conn, tmp_path, monkeypatch, image):
    case, _head, deps, _factory, task_id = _grade_offline(
        conn, tmp_path, monkeypatch, fake_sandbox=False,
        head_files={"tests/test_broken.py": BROKEN})

    result = public_source.grade_upstream(
        conn, case, {"id": task_id, "pr_number": 7}, deps=deps)

    assert result["verdict"] == "regressed", result


def test_the_module_declares_its_registered_component():
    assert public_source.COMPONENT == "public.source"
    assert cases.COMPONENT == "cases"
    assert debuglog.COMPONENTS["public.source"]
    assert debuglog.COMPONENTS["cases"]
