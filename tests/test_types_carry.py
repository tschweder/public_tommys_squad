"""tests/test_types_carry.py — a refactor and a protected Task, carried for real.

``carry()`` as in ``tests/test_carry.py``, on a small shop that already has
code and tests on its default branch. A `refactor` has no test Stage: what the
Scheduler holds it to is that no test file moved, that the whole suite was
green before and is green after, that nothing a caller can see changed, and
that the tests notice a mutant of the changed lines at least as often as they
did before. A `protected` Task may change exactly the Protected Paths its
approval names, and the pull request shows that diff on its own.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, projects, queue, settings, verify  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    DEFAULT_BRANCH,
    FakeForgejo,
    NOTE,
    OWNER,
    REPO_NAME,
    _attempts,
    _deps,
    _project,
    _stage_of,
    forge_root,
)

pytestmark = requires_docker

SUITE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

PRICING = '''RATE = 0.2


def gross(amount, rate=RATE):
    return amount * (1 + rate)


def net(amount):
    return amount
'''
TESTS = ("from shop import pricing\n\n\n"
         "def test_gross_adds_the_tax():\n    assert pricing.gross(100) == 120\n\n\n"
         "def test_gross_takes_a_rate():\n    assert pricing.gross(100, 0.5) == 150\n\n\n"
         "def test_net():\n    assert pricing.net(5) == 5\n")
PYPROJECT = "[project]\nname = \"shop\"\nversion = \"1\"\n"

# The same behaviour, written with a private helper.
TIDY = PRICING.replace(
    "def gross(amount, rate=RATE):\n    return amount * (1 + rate)\n",
    "def _factor(rate):\n    return 1 + rate\n\n\n"
    "def gross(amount, rate=RATE):\n    return amount * _factor(rate)\n")
# A caller that passes `rate=` by name breaks.
RENAMED = PRICING.replace("def gross(amount, rate=RATE):\n    return amount * (1 + rate)",
                          "def gross(amount, tax=RATE):\n    return amount * (1 + tax)")
# A branch no test takes: the suite stays green and notices less.
UNWATCHED = PRICING.replace(
    "    return amount * (1 + rate)\n",
    "    if amount > 100000:\n        return amount * (2 + rate)\n"
    "    return amount * (1 + rate)\n")


def _seed(forge_root, tmp_path, tests=TESTS) -> Path:
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    work = tmp_path / "seed-shop"
    subprocess.run(["git", "clone", str(remote), str(work)], capture_output=True,
                   check=True)
    for name, content in (("shop/__init__.py", ""), ("shop/pricing.py", PRICING),
                          ("tests/test_pricing.py", tests),
                          ("pyproject.toml", PYPROJECT)):
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed", "commit", "-m",
         "the shop", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)
    return remote


def _stage(messages):
    """The Stage a briefing is for; a Task with no test Stage briefs its
    implementation Worker in its type's own words."""
    for message in messages:
        text = message.get("content") or "" if message.get("role") == "user" else ""
        if "must pass exactly as before" in text or "The owner allowed this Task" in text:
            return "implementation"
    return _stage_of(messages)


def _worker(files):
    """A scripted Worker that reads a file that is there before it rewrites it."""
    def respond(request):
        messages = request.get("messages") or []
        writes = files.get(_stage(messages)) or []
        called = [call["function"]["name"] for message in messages
                  for call in message.get("tool_calls") or ()]
        if "write_file" in called or not writes:
            return {"content": "done"}
        if "read_file" not in called:
            return {"tool_calls": [{"name": "read_file", "arguments": {"path": path}}
                                   for path, _content in writes]}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _run(conn, forge_root, tmp_path, monkeypatch, *, task_type, impl_paths, writes,
         protected=(), tests=TESTS, **overrides):
    """File, approve, release and carry one Task of ``task_type``."""
    remote = _seed(forge_root, tmp_path, tests)
    project_id = _project(conn)
    stages = [
        {"type": "implementation", "workers": [{"profile": "implementer-small",
                                                "paths": list(impl_paths)}]},
        {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
    ]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'tidy the shop', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')", (SUITE, json.dumps(stages))).fetchone()[0]
    conn.execute("SELECT tomsquad_set_task_type(%s, %s, 'planner')",
                 (task_id, task_type))
    queue.approve(conn, task_id, "panel", protected=protected)
    assert queue.release(conn, task_id, "panel")
    resolved = settings.resolve({"retries.model": 1, **overrides})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    fake = FakeModel(_worker({"implementation": list(writes),
                              "report": [(".tomsquad/note.md", NOTE)]}))
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path / "work", url, forge))
    finally:
        fake.stop()
    return {"outcome": outcome, "forge": forge, "remote": remote, "model": fake,
            "attempts": _attempts(conn, task_id, claim.epoch),
            "package": evidence.package_dir(project_id, task_id, claim.epoch)}


def _refactor(conn, forge_root, tmp_path, monkeypatch, source, **more):
    more.setdefault("impl_paths", ["shop/pricing.py"])
    more.setdefault("writes", [("shop/pricing.py", source)])
    return _run(conn, forge_root, tmp_path, monkeypatch, task_type="refactor", **more)


# --- refactor ------------------------------------------------------------------


def test_a_refactor_that_changes_nothing_a_caller_or_a_test_sees_is_proven(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, TIDY)

    assert ran["outcome"] == "reviewing", ran["attempts"][-1]["reason"]
    assert [attempt["stage"] for attempt in ran["attempts"]] == [
        "implementation", "report"]
    manifest = evidence.read_manifest(ran["package"])
    assert manifest["spec"]["version"] == 1
    assert manifest["commits"]["test"] is None
    tests = manifest["tests"]
    assert tests["red"] is None and tests["green"]["summary"]["tests"] == 3
    suite = tests["suite"]
    assert suite["before"] == suite["after"] == {
        "tests": 3, "passed": 3, "failed": 0, "skipped": 0}
    assert suite["problems"] == []
    assert tests["interface"]["removed"] == tests["interface"]["changed"] == []
    assert tests["interface"]["files"] == ["shop/pricing.py"]
    before, after = tests["refactor"]["mutation"]["before"], tests["mutation"]
    assert before["run"] > 0 and after["run"] > 0
    assert after["score"] >= before["score"]
    body = ran["forge"].created[0]["body"]
    assert "Refactor proof:" in body
    assert "the whole suite: 3 of 3 passed before, 3 of 3 after" in body
    assert "the public interface of 1 changed file is unchanged" in body

    # And a stranger makes the same proof again: the base run, the green run,
    # and the interface read from git.
    points = {point.name: point for point in
              verify.verify(ran["package"], repo=ran["remote"])}
    for name in ("approval", "suite", "interface", "base run", "green run"):
        assert (name, points[name].verdict) == (name, verify.CONFIRMED), points[name].detail
    assert [(point.name, point.detail) for point in points.values()
            if point.verdict != verify.CONFIRMED
            and point.name not in ("signature", "anchor")] == []


def test_a_refactor_that_renames_a_parameter_is_refused(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, RENAMED)

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"].startswith(
        "interface: the public interface changed: shop/pricing.py::gross:"
        " def gross(amount, rate=RATE) → def gross(amount, tax=RATE)")


def test_the_interface_rule_can_be_advisory(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, RENAMED,
                    **{"gates.interface.mode": "advisory"})

    assert ran["outcome"] == "reviewing", ran["attempts"][-1]["reason"]
    assert "public interface changed: shop/pricing.py::gross" in \
        ran["forge"].created[0]["body"]


def test_a_refactor_that_touches_a_test_file_is_refused(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, TIDY,
                    impl_paths=["shop/"],
                    writes=[("shop/pricing.py", TIDY),
                            ("shop/test_extra.py", "def test_x():\n    assert True\n")])

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"] == (
        "tests: shop/test_extra.py — a refactor changes no test file")


def test_a_refactor_on_a_suite_that_is_already_red_costs_no_model_request(
        conn, forge_root, tmp_path, image, monkeypatch):
    broken = TESTS.replace("== 120", "== 121")
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, TIDY, tests=broken)

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"].startswith(
        "suite: tests.test_pricing::test_gross_adds_the_tax was not green before"
        " the Task")
    assert ran["model"].requests == 0
    assert len(ran["attempts"]) == 1


def test_a_refactor_the_tests_notice_less_is_refused_by_its_mutation_score(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, UNWATCHED)

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"].startswith(
        "mutation: the mutation score of the changed files fell from 100 % to ")


def test_the_mutation_comparison_can_be_advisory(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, UNWATCHED,
                    **{"proof.refactor.mutation": "advisory"})

    assert ran["outcome"] == "reviewing", ran["attempts"][-1]["reason"]
    assert "the mutation score of the changed files fell from 100 %" in \
        ran["forge"].created[0]["body"]


# --- protected -------------------------------------------------------------------


BUMPED = PYPROJECT.replace('version = "1"', 'version = "2"')


def test_a_protected_task_changes_the_paths_its_approval_names(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch, task_type="protected",
               impl_paths=["pyproject.toml"], protected=["pyproject.toml"],
               writes=[("pyproject.toml", BUMPED)])

    assert ran["outcome"] == "reviewing", ran["attempts"][-1]["reason"]
    manifest = evidence.read_manifest(ran["package"])
    assert manifest["spec"]["approved"]["protected_paths"] == ["pyproject.toml"]
    assert manifest["tests"]["protected"] == {
        "approved": ["pyproject.toml"], "changed": ["pyproject.toml"]}
    assert manifest["tests"]["suite"]["problems"] == []
    body = ran["forge"].created[0]["body"]
    assert "Protected paths changed (allowed by the owner for this Task):" in body
    assert '-version = "1"' in body and '+version = "2"' in body

    points = {point.name: point for point in
              verify.verify(ran["package"], repo=ran["remote"], rerun=False)}
    assert points["protected"].verdict == verify.CONFIRMED


def test_a_protected_task_with_tests_of_its_own_is_red_then_green_too(
        conn, forge_root, tmp_path, image, monkeypatch):
    """With ``test_paths`` a protected Task keeps its test Stage: the new test
    is red at an assertion and then green, and the suite rule holds beside it."""
    remote = _seed(forge_root, tmp_path)
    project_id = _project(conn)
    stages = [
        {"type": "test", "workers": [{"profile": "testwriter",
                                      "paths": ["tests/test_version.py"]}]},
        {"type": "implementation", "workers": [{"profile": "implementer-small",
                                                "paths": ["pyproject.toml"]}]},
        {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
    ]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'bump the version', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')", (SUITE, json.dumps(stages))).fetchone()[0]
    conn.execute("SELECT tomsquad_set_task_type(%s, 'protected', 'planner')", (task_id,))
    queue.approve(conn, task_id, "panel", protected=["pyproject.toml"])
    assert queue.release(conn, task_id, "panel")
    resolved = settings.resolve({"retries.model": 1})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    version_test = ("from pathlib import Path\n\n\n"
                    "def test_the_version_is_two():\n"
                    "    assert 'version = \"2\"' in Path('pyproject.toml').read_text()\n")
    fake = FakeModel(_worker({"test": [("tests/test_version.py", version_test)],
                              "implementation": [("pyproject.toml", BUMPED)],
                              "report": [(".tomsquad/note.md", NOTE)]}))
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path / "work", url, forge))
    finally:
        fake.stop()

    attempts = _attempts(conn, task_id, claim.epoch)
    assert outcome == "reviewing", attempts[-1]["reason"]
    assert [attempt["stage"] for attempt in attempts] == [
        "test", "implementation", "report"]
    tests = evidence.read_manifest(
        evidence.package_dir(project_id, task_id, claim.epoch))["tests"]
    assert tests["red"]["summary"]["failures"] == 1
    assert tests["suite"]["before"]["tests"] == 3 and tests["suite"]["after"]["tests"] == 4
    assert tests["suite"]["problems"] == []
    assert tests["protected"]["changed"] == ["pyproject.toml"]
    assert "Protected paths changed" in forge.created[0]["body"]


def test_a_protected_task_that_changes_an_existing_test_is_refused_in_its_own_words(
        conn, forge_root, tmp_path, image, monkeypatch):
    """Only a Task of type `change` retires a test, and a `change` Task may
    name no Protected Path. So a `protected` Task whose test Worker changes an
    existing test is refused at the test gate, and told what it can act on:
    it leaves existing tests as they are, and a rule change that also needs a
    Protected Path is two Tasks."""
    _seed(forge_root, tmp_path)
    project_id = _project(conn)
    stages = [
        {"type": "test", "workers": [{"profile": "testwriter",
                                      "paths": ["tests/test_pricing.py"]}]},
        {"type": "implementation", "workers": [{"profile": "implementer-small",
                                                "paths": ["pyproject.toml"]}]},
        {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
    ]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'bump the version', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')", (SUITE, json.dumps(stages))).fetchone()[0]
    conn.execute("SELECT tomsquad_set_task_type(%s, 'protected', 'planner')", (task_id,))
    queue.approve(conn, task_id, "panel", protected=["pyproject.toml"])
    assert queue.release(conn, task_id, "panel")
    resolved = settings.resolve({"retries.model": 1})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    changed = TESTS.replace("assert pricing.net(5) == 5", "assert pricing.net(5) == 6")
    fake = FakeModel(_worker({"test": [("tests/test_pricing.py", changed)],
                              "implementation": [("pyproject.toml", BUMPED)],
                              "report": [(".tomsquad/note.md", NOTE)]}))
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path / "work", url, forge))
    finally:
        fake.stop()

    attempts = _attempts(conn, task_id, claim.epoch)
    assert outcome == "failed"
    assert {attempt["stage"] for attempt in attempts} == {"test"}
    assert attempts[0]["reason"] == (
        "matrix: tests.test_pricing::test_net is an existing test and was changed — a"
        " `protected` Task leaves existing tests as they are; a rule change that also"
        " needs a Protected Path is filed as two Tasks")
    assert 'type: "change"' not in attempts[0]["failure_report"]


def test_a_protected_task_may_not_change_a_protected_path_nobody_named(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch, task_type="protected",
               impl_paths=["pyproject.toml", "shop/"], protected=["pyproject.toml"],
               writes=[("pyproject.toml", BUMPED), ("shop/conftest.py", "X = 1\n")])

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"].startswith("protected: shop/conftest.py")


def test_verify_refutes_a_protected_change_no_approval_names(
        conn, forge_root, tmp_path, image, monkeypatch):
    from test_evidence_carry import _reseal, _writable

    ran = _run(conn, forge_root, tmp_path, monkeypatch, task_type="protected",
               impl_paths=["pyproject.toml"], protected=["pyproject.toml"],
               writes=[("pyproject.toml", BUMPED)])
    package = ran["package"]
    _writable(package)
    manifest = evidence.read_manifest(package)
    manifest["tests"]["protected"]["approved"] = []
    manifest["spec"]["approved"]["protected_paths"] = []
    _reseal(package, manifest)

    points = {point.name: point for point in
              verify.verify(package, repo=ran["remote"], rerun=False)}
    assert points["protected"].verdict == verify.REFUTED
    assert "pyproject.toml" in points["protected"].detail


def test_a_task_with_no_test_of_its_own_must_change_something(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, PRICING, writes=[])

    assert ran["outcome"] == "failed"
    assert ran["attempts"][-1]["reason"].startswith("change: no file was changed")


# --- the merge queue --------------------------------------------------------------


def _move_main(remote, tmp_path, name, content) -> str:
    """Another change lands on the default branch; its new head."""
    work = tmp_path / "moved"
    subprocess.run(["git", "clone", str(remote), str(work)], capture_output=True,
                   check=True)
    (work / name).parent.mkdir(parents=True, exist_ok=True)
    (work / name).write_text(content)
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed", "commit", "-m",
         "moved on", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work).stdout.strip()


def _prove(conn, fresh_db, forge_root, tmp_path, forge, task_id) -> dict:
    import psycopg

    from agentctl import reprove

    assert queue.request_proof(conn, task_id, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(forge_root, tmp_path / "prover", "http://unused", forge))
    assert prover.run_once() == 1
    return queue.proofs(conn, task_id)[-1]


def test_a_refactor_is_proven_again_on_a_default_branch_that_moved(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, TIDY)
    assert ran["outcome"] == "reviewing"
    task_id = evidence.read_manifest(ran["package"])["package"]["task"]
    # Someone else's test lands meanwhile: the suite the refactor is held to grew.
    main = _move_main(ran["remote"], tmp_path, "tests/test_more.py",
                      "from shop import pricing\n\n\n"
                      "def test_net_of_zero():\n    assert pricing.net(0) == 0\n")

    answer = _prove(conn, fresh_db, forge_root, tmp_path, ran["forge"], task_id)

    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    package = ran["package"].parent / f"{ran['package'].name}-p1"
    manifest = evidence.read_manifest(package)
    assert manifest["commits"]["base"] == main and manifest["commits"]["test"] is None
    assert manifest["tests"]["red"] is None
    suite = manifest["tests"]["suite"]
    assert suite["before"]["tests"] == suite["after"]["tests"] == 4
    assert suite["problems"] == []
    assert manifest["tests"]["interface"]["files"] == ["shop/pricing.py"]
    points = verify.verify(package, repo=ran["remote"], root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


def test_a_refactor_whose_suite_broke_on_the_new_default_branch_needs_a_rebase(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    ran = _refactor(conn, forge_root, tmp_path, monkeypatch, TIDY)
    task_id = evidence.read_manifest(ran["package"])["package"]["task"]
    # A test that is red on the default branch itself: nothing is proven on it.
    _move_main(ran["remote"], tmp_path, "tests/test_more.py",
               "def test_red():\n    assert 1 == 2\n")

    answer = _prove(conn, fresh_db, forge_root, tmp_path, ran["forge"], task_id)

    assert answer["result"] == "needs_rebase"
    assert answer["detail"].startswith("suite: tests.test_more::test_red was not green")
    assert queue.task(conn, task_id)["state"] == "needs_rebase"
