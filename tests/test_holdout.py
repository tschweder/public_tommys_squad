"""tests/test_holdout.py — the hidden check suite of a Task.

A second suite, written from the specification by a Worker that never saw the
implementation, and that the test Worker and the implementation Worker never
see. ``carry()`` runs here as in ``tests/test_carry.py``; the scripted model
also plays the holdout Worker, recognised by its own briefing. What is asserted
is that the suite runs against the implementation, that its result is a hint
and never a verdict, and that the other Workers were not shown it.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, projects, settings  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _project_row,
    _release_debug_sink,
    _stage_of,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    FakeForgejo,
    IMPL_PATH,
    IMPL_SOURCE,
    NOTE,
    TEST_PATH,
    TEST_SOURCE,
    _attempts,
    _deps,
    _project,
    _task,
    forge_root,
)

pytestmark = requires_docker

# One hidden test the implementation meets, and one it does not: nobody asked
# the first suite about negative numbers.
HIDDEN = ("def test_adds():\n"
          "    import add\n"
          "    assert add.add(2, 2) == 4\n"
          "\n\ndef test_refuses_a_string():\n"
          "    import add, pytest\n"
          "    with pytest.raises(TypeError):\n"
          "        add.add('1', '2')\n")

FILES = {"test": [(TEST_PATH, TEST_SOURCE)],
         "implementation": [(IMPL_PATH, IMPL_SOURCE)],
         "report": [(".tomsquad/note.md", NOTE)],
         "holdout": [(".tomsquad/holdout/test_hidden.py", HIDDEN)]}


def _model(files, seen):
    """The scripted Workers; every briefing is kept by the stage that got it."""
    def respond(request):
        messages = request.get("messages") or []
        briefing = next(message["content"] for message in messages
                        if message.get("role") == "user")
        stage = "holdout" if "(holdout suite)" in briefing else _stage_of(messages)
        seen.setdefault(stage, messages)
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(stage) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return FakeModel(respond)


def _run(conn, forge_root, tmp_path, monkeypatch, files=FILES, **overrides):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    resolved = settings.resolve({"proof.holdout.mode": "advisory", **overrides})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    seen: dict = {}
    fake = _model(files, seen)
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, project,
                              _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()
    return (outcome, evidence.package_dir(project_id, task_id, claim.epoch), forge,
            seen, task_id, claim.epoch)


def test_the_hidden_suite_runs_against_the_implementation_and_is_only_a_hint(
        conn, forge_root, tmp_path, image, monkeypatch, events):
    outcome, package, forge, _, task_id, epoch = _run(conn, forge_root, tmp_path,
                                                      monkeypatch)

    # One hidden test fails — and the Task is green all the same.
    assert outcome == "reviewing"
    held = evidence.read_manifest(package)["tests"]["holdout"]
    assert held["cases"] == {
        ".tomsquad.holdout.test_hidden::test_adds": "passed",
        ".tomsquad.holdout.test_hidden::test_refuses_a_string": "failure"}
    assert held["files"] == ["test_hidden.py"]
    assert held["problem"] == ""
    # The suite itself and its report are in the package.
    assert (package / evidence.FILES / "holdout" / "test_hidden.py").read_text() == HIDDEN
    assert (package / evidence.FILES / "junit" / "holdout.xml").is_file()
    body = forge.created[0]["body"]
    assert "Holdout suite — advisory" in body
    assert "- 2 hidden tests, 1 not failing, 1 failing" in body
    assert "failing: `.tomsquad.holdout.test_hidden::test_refuses_a_string`" in body
    (advised,) = [fields for _component, kind, fields in events
                  if kind == "scheduler.advisory" and fields["gate"] == "holdout"]
    assert advised["passed"] is False


def test_the_holdout_worker_is_given_the_projects_decision_record(
        conn, forge_root, tmp_path, image, monkeypatch):
    """The record every other Worker's briefing carries stands in this one's
    too. The seed's README stands in for the file here."""
    from agentctl import briefing, decision_store

    monkeypatch.setattr(decision_store, "config",
                        lambda conn, project_id: {"path": "README.md", "expected": []})

    outcome, _, _, seen, _, _ = _run(conn, forge_root, tmp_path, monkeypatch)

    assert outcome == "reviewing"
    given = next(message["content"] for message in seen["holdout"]
                 if message.get("role") == "user")
    assert briefing.DECISIONS_HEADING in given
    assert "`README.md`, as it stands at the commit you start from" in given


def test_the_hidden_suite_reaches_no_branch_and_no_other_worker(
        conn, forge_root, tmp_path, image, monkeypatch):
    _, package, _, seen, _, _ = _run(conn, forge_root, tmp_path, monkeypatch)
    manifest = evidence.read_manifest(package)

    # Nothing of it is in a commit…
    changed = [path for position in manifest["positions"]
               for _status, path in position["changes"]]
    assert changed == [TEST_PATH, IMPL_PATH]
    # …the Reporter, who runs after it, was told nothing about it…
    said = " ".join(str(message.get("content")) for message in seen["report"])
    assert "holdout" not in said.lower() and "test_refuses_a_string" not in said
    # …and the holdout Worker saw the specification and the tests, never the
    # implementation: its workspace is the test commit's.
    assert manifest["tests"]["holdout"]["start"] == manifest["commits"]["test"]
    briefing = seen["holdout"][1]["content"]
    assert "a goal" in briefing and ".tomsquad/holdout/" in briefing


def test_its_attempt_is_booked_without_a_position_in_the_plan(
        conn, forge_root, tmp_path, image, monkeypatch):
    _, _, _, _, task_id, epoch = _run(conn, forge_root, tmp_path, monkeypatch)

    rows = conn.execute(
        "SELECT stage_id, worker_id, outcome, tokens_in, tests_total, tests_failed"
        " FROM attempts WHERE task_id = %s AND epoch = %s ORDER BY id",
        (task_id, epoch)).fetchall()

    assert len(rows) == 4
    (holdout,) = [row for row in rows if row[0] is None]
    assert holdout[1] is None and holdout[2] == "pass"
    assert holdout[3] > 0                       # what it spent is on the record
    assert (holdout[4], holdout[5]) == (2, 1)
    # The three positions of the plan are untouched by it.
    assert [row["stage"] for row in _attempts(conn, task_id, epoch)] == [
        "test", "implementation", "report"]


def test_a_holdout_worker_that_writes_nothing_costs_the_task_nothing(
        conn, forge_root, tmp_path, image, monkeypatch):
    outcome, package, forge, _, _, _ = _run(
        conn, forge_root, tmp_path, monkeypatch, files={**FILES, "holdout": []})

    assert outcome == "reviewing"
    held = evidence.read_manifest(package)["tests"]["holdout"]
    assert held["problem"] == "the Worker left no file in .tomsquad/holdout"
    assert "cases" not in held
    assert "- not run: the Worker left no file in .tomsquad/holdout" in (
        forge.created[0]["body"])


def test_off_is_the_default_and_spends_nothing(conn, forge_root, tmp_path, image,
                                               monkeypatch):
    outcome, package, forge, seen, task_id, epoch = _run(
        conn, forge_root, tmp_path, monkeypatch, **{"proof.holdout.mode": "off"})

    assert settings.entry_for("proof.holdout.mode").default == "off"
    assert outcome == "reviewing"
    assert "holdout" not in seen
    assert evidence.read_manifest(package)["tests"]["holdout"] is None
    assert "Holdout suite" not in forge.created[0]["body"]
    assert len(_attempts(conn, task_id, epoch)) == 3
