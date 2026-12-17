"""tests/test_spec_hint_carry.py — the hint "possible Specification problem" in a
real Task Execution.

``carry()`` as in ``tests/test_types_carry.py`` — a scripted model, an
in-memory forge, everything else real, on a seed that already has tests. For
each of the three patterns: shown by every failed attempt of the position whose
budget ran out, the failed Task carries the hint with the tests or the
criterion it names, in the queue, in its draft pull request and in the Failure
Report on its branch; shown once and then a different failure, it carries none.
Either way the attempts, the budget, the reason and the state are the ones the
gates settled. A requeued Task's Workers are given the hint of the execution
before.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (briefing, carry, projects, queue, reports, settings,  # noqa: E402
                      spec_hint, stages)
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _stage_of,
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
    forge_root,
)

pytestmark = requires_docker

SUITE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

PRICING = ("RATE = 0.2\n\n\n"
           "def gross(amount, rate=RATE):\n    return amount * (1 + rate)\n\n\n"
           "def net(amount):\n    return amount\n")
TESTS = ("from shop import pricing\n\n\n"
         "def test_gross_adds_the_tax():\n    assert pricing.gross(100) == 120\n\n\n"
         "def test_gross_takes_a_rate():\n    assert pricing.gross(100, 0.5) == 150\n\n\n"
         "def test_net():\n    assert pricing.net(5) == 5\n")
OLD = "tests.test_pricing::test_gross_adds_the_tax"

# The test Worker rewrites the rule an existing test holds — which a `feature`
# may not do.
REWRITTEN = TESTS.replace("== 120", "== 125")
# A new test of the new rule, and one of each criterion.
QUARTER = ("from shop import pricing\n\n\n"
           "def test_k1_gross_at_a_quarter():\n    assert pricing.gross(100) == 125\n")
SECOND = ("from shop import pricing\n\n\n"
          "def test_k2_net_rounds():\n    assert pricing.net(5.5) == 6\n")
# A test that passes before the implementation exists: refused at red.
ALREADY_TRUE = ("from shop import pricing\n\n\n"
                "def test_the_rate():\n    assert pricing.RATE == 0.2\n")
# The implementation of the new rule, which the existing test contradicts.
QUARTER_RATE = PRICING.replace("RATE = 0.2", "RATE = 0.25")

BODY = stages.render_body("Tax at a quarter.", ["the gross adds a quarter",
                                                "the net is rounded"])


def _seed(forge_root, tmp_path) -> Path:
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    work = tmp_path / "seed-shop"
    subprocess.run(["git", "clone", str(remote), str(work)], capture_output=True,
                   check=True)
    for name, content in (("shop/__init__.py", ""), ("shop/pricing.py", PRICING),
                          ("tests/test_pricing.py", TESTS)):
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed", "commit", "-m",
         "the shop", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)
    return remote


def _worker(files, briefings):
    """A scripted Worker: in the position's n-th attempt (the last entry for
    every later one) read ``files[stage][n]``'s paths — a file that is there is
    overwritten only once it was read — then write them, then stop. Every
    briefing it is handed is kept."""
    seen: dict = {}
    current: dict = {}

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage_of(messages)
        called = [call["function"]["name"] for message in messages
                  for call in message.get("tool_calls") or ()]
        if not called:
            # The first request of an attempt.
            briefings.append((stage, next((message.get("content") or "" for message
                                           in messages if message.get("role") == "user"),
                                          "")))
            script = files.get(stage) or []
            number = seen.get(stage, 0)
            seen[stage] = number + 1
            current[stage] = script[min(number, len(script) - 1)] if script else []
        writes = current.get(stage) or []
        if "write_file" in called or not writes:
            return {"content": "done"}
        if "read_file" not in called:
            return {"tool_calls": [{"name": "read_file", "arguments": {"path": path}}
                                   for path, _content in writes]}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _file(conn, *, body="a goal", slug="demo"):
    stages_ = [
        {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
        {"type": "implementation",
         "workers": [{"profile": "implementer-small", "paths": ["shop/pricing.py"]}]},
        {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
    ]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'tax at a quarter', %s, %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, body, SUITE, json.dumps(stages_))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    assert queue.release(conn, task_id, "panel")
    return task_id


def _execute(conn, forge_root, tmp_path, project_id, files, *, forge, briefings,
             name="work"):
    fake = FakeModel(_worker(files, briefings))
    url = fake.start()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path / name, url, forge))
    finally:
        fake.stop()
    return outcome, claim.epoch


def _run(conn, forge_root, tmp_path, monkeypatch, files, *, body="a goal"):
    """File, approve, release and carry one `feature` Task on the seeded shop."""
    remote = _seed(forge_root, tmp_path)
    project_id = _project(conn)
    task_id = _file(conn, body=body)
    resolved = settings.resolve({"retries.model": 2})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    forge, briefings = FakeForgejo(), []
    outcome, epoch = _execute(conn, forge_root, tmp_path, project_id,
                              {**files, "report": [[(".tomsquad/note.md", NOTE)]]},
                              forge=forge, briefings=briefings)
    return {"outcome": outcome, "task": task_id, "epoch": epoch, "forge": forge,
            "remote": remote, "project": project_id, "briefings": briefings,
            "attempts": _attempts(conn, task_id, epoch),
            "hint": _stored(conn, task_id), "files": files}


def _stored(conn, task_id):
    row = conn.execute("SELECT specification_hint FROM tasks WHERE id = %s",
                       (task_id,)).fetchone()
    conn.commit()
    return row[0]


def _attempt_ids(conn, task_id, epoch, stage_type):
    rows = conn.execute(
        "SELECT a.id FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = %s ORDER BY a.id",
        (task_id, epoch, stage_type)).fetchall()
    conn.commit()
    return [row[0] for row in rows]


def _report_on_branch(remote, task_id) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(remote), "show", f"task/{task_id}:sorry/reports/{task_id}.md"],
        capture_output=True, text=True, check=True).stdout


def _assert_hint(ran, conn, *, pattern, stage_type, tests=None, criteria=None):
    """The failed Task carries the hint, everywhere it is said, and nothing
    the gates settled moved."""
    assert ran["outcome"] == "failed"
    hint = ran["hint"]
    assert hint is not None, "the failed Task carries no hint"
    assert hint["pattern"] == pattern
    assert hint["name"] == spec_hint.NAME
    if tests is not None:
        assert hint["tests"] == tests
    if criteria is not None:
        assert hint["criteria"] == criteria
    failed = _attempt_ids(conn, ran["task"], ran["epoch"], stage_type)
    assert hint["attempts"] == failed[-2:]
    assert hint["epoch"] == ran["epoch"] and hint["stage"] == stage_type
    text = hint["text"]
    assert text.startswith("Possibly a problem of the Specification, not of the Worker")
    assert text.endswith("It may also be a mistake the Worker repeated.")
    # The draft pull request and the Failure Report on the branch both say it.
    body = ran["forge"].created[0]["body"]
    assert ran["forge"].created[0]["title"].startswith("WIP: ")
    assert reports.SPECIFICATION_HINT_HEADING in body and text in body
    assert text in _report_on_branch(ran["remote"], ran["task"])
    # The position spent its model budget, as it always did.
    refused = [row for row in ran["attempts"] if row["stage"] == stage_type]
    assert [row["outcome"] for row in refused[-2:]] == ["fail", "fail"]
    return hint


def _assert_no_hint(ran):
    assert ran["outcome"] == "failed"
    assert ran["hint"] is None
    body = ran["forge"].created[0]["body"]
    assert reports.SPECIFICATION_HINT_HEADING not in body
    assert "Possibly a problem of the Specification" not in body


# --- a: a feature that changed an existing test, in every attempt -------------------


def test_a_feature_that_rewrites_an_existing_test_every_time_carries_the_hint(
        conn, forge_root, tmp_path, image, monkeypatch, events):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_pricing.py", REWRITTEN)]]})

    hint = _assert_hint(ran, conn, pattern=spec_hint.RETIRED, stage_type="test",
                        tests=[OLD])
    assert "type `change`" in hint["text"]
    # The reason is the gate's own, and so is the class of every attempt.
    status = conn.execute("SELECT failure_reason FROM tasks WHERE id = %s",
                          (ran["task"],)).fetchone()[0]
    conn.commit()
    assert status.startswith("matrix: ")
    added = [fields for component, kind, fields in events
             if kind == "scheduler.specification_hint"]
    assert added and added[-1]["pattern"] == spec_hint.RETIRED
    assert added[-1]["attempts"] == hint["attempts"]


def test_a_rewritten_test_once_and_then_another_failure_carries_no_hint(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_pricing.py", REWRITTEN)],
                         [("tests/test_rates.py", ALREADY_TRUE)]]})

    assert [row["reason"].split(":")[0] for row in ran["attempts"]] == ["matrix", "red"]
    _assert_no_hint(ran)


# --- b: every test of the Task green, the same existing tests red ---------------------


def test_the_same_existing_test_red_in_every_implementation_attempt_carries_the_hint(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_rates.py", QUARTER)]],
                "implementation": [[("shop/pricing.py", QUARTER_RATE)]]})

    hint = _assert_hint(ran, conn, pattern=spec_hint.EXISTING_RED,
                        stage_type="implementation", tests=[OLD])
    assert "contradict" in hint["text"]


def test_an_existing_test_red_once_and_then_another_failure_carries_no_hint(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_rates.py", QUARTER)]],
                "implementation": [[("shop/pricing.py", QUARTER_RATE)],
                                   [("shop/pricing.py", PRICING + "\n")]]})

    assert [row["reason"].split(":")[0] for row in ran["attempts"]
            if row["stage"] == "implementation"] == ["green", "green"]
    _assert_no_hint(ran)


# --- c: the same criterion without a test --------------------------------------------


def test_the_same_criterion_without_a_test_every_time_carries_the_hint(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_rates.py", QUARTER)]]}, body=BODY)

    hint = _assert_hint(ran, conn, pattern=spec_hint.UNTESTED, stage_type="test",
                        criteria={"K2": "the net is rounded"})
    assert "K2 (the net is rounded)" in hint["text"]


def test_one_criterion_missing_and_then_another_carries_no_hint(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_rates.py", QUARTER)],
                         [("tests/test_rates.py", SECOND)]]}, body=BODY)

    assert [row["reason"].split(":")[0] for row in ran["attempts"]] == [
        "criteria", "criteria"]
    _assert_no_hint(ran)


# --- what a requeued Task's Workers are given ---------------------------------------------


def test_a_requeued_task_s_workers_are_given_the_hint_of_the_execution_before(
        conn, forge_root, tmp_path, image, monkeypatch):
    ran = _run(conn, forge_root, tmp_path, monkeypatch,
               {"test": [[("tests/test_rates.py", QUARTER)]]}, body=BODY)
    hint = ran["hint"]
    assert hint is not None
    # The first execution's Workers were told nothing of the kind.
    assert all(spec_hint.OPENING not in text for _stage, text in ran["briefings"])

    assert queue.requeue(conn, ran["task"], "human") is True
    briefings: list = []
    outcome, epoch = _execute(
        conn, forge_root, tmp_path, ran["project"],
        {"test": [[("tests/test_rates.py", QUARTER + "\n\n" + SECOND.split("\n\n\n", 1)[1])]],
         "implementation": [[("shop/pricing.py", QUARTER_RATE.replace(
             "    return amount\n", "    return round(amount)\n"))]],
         "report": [[(".tomsquad/note.md", NOTE)]]},
        forge=ran["forge"], briefings=briefings, name="again")

    assert epoch == ran["epoch"] + 1
    told = [text for _stage, text in briefings]
    assert told, "the requeued execution briefed no Worker"
    assert all(hint["text"] in text for text in told)
    assert all(briefing.EARLIER_HEADING in text for text in told)
    # The second execution met the existing test that holds the old rule, in
    # both its implementation attempts: its own end replaces the hint.
    assert outcome == "failed"
    again = _stored(conn, ran["task"])
    assert again["epoch"] == epoch and again["pattern"] == spec_hint.EXISTING_RED
    assert again["tests"] == [OLD]


# --- the hint changes nothing the gates settled --------------------------------------


def test_the_hint_changes_no_reason_state_or_attempt(conn, forge_root, tmp_path, image,
                                                     monkeypatch):
    """The same Task on the same seed, once as it runs and once with the hint
    switched off: the same outcome, state, reason and attempts, outcome and
    reason for each."""
    remote = _seed(forge_root, tmp_path)
    shutil.copytree(remote, forge_root / OWNER / "plain.git")
    resolved = settings.resolve({"retries.model": 2})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    files = {"test": [[("tests/test_rates.py", QUARTER)]],
             "implementation": [[("shop/pricing.py", QUARTER_RATE)]],
             "report": [[(".tomsquad/note.md", NOTE)]]}

    def one(slug, repo, name):
        project_id = conn.execute(
            "INSERT INTO projects (slug, owner, repo, default_branch)"
            " VALUES (%s, %s, %s, %s) RETURNING id",
            (slug, OWNER, repo, DEFAULT_BRANCH)).fetchone()[0]
        conn.commit()
        task_id = _file(conn, slug=slug)
        outcome, epoch = _execute(conn, forge_root, tmp_path, project_id, files,
                                  forge=FakeForgejo(), briefings=[], name=name)
        state, reason = conn.execute(
            "SELECT state, failure_reason FROM tasks WHERE id = %s", (task_id,)).fetchone()
        conn.commit()
        attempts = [(row["stage"], row["attempt_no"], row["outcome"], row["reason"])
                    for row in _attempts(conn, task_id, epoch)]
        return {"outcome": outcome, "state": state, "reason": reason,
                "attempts": attempts}, _stored(conn, task_id)

    hinted, hint = one("demo", REPO_NAME, "with")
    monkeypatch.setattr(spec_hint, "decide", lambda *args, **kwargs: None)
    plain, none = one("plain", "plain", "without")

    assert hint is not None and none is None
    assert hinted == plain
    assert hinted["state"] == "failed"
