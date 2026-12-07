"""tests/test_gate_canary.py — one assembled canary per gate seam.

A standing control: **every gate seam has an assembled
canary that a planted defect turns red**. ``tests/test_gates.py`` proves each
pure check in isolation and ``tests/test_carry.py`` proves one assembled
refusal, so what the report found missing is the standing, per-seam proof that
the whole carrier — the claim, the real Sandbox, the real gates, the queue and
the one pull request — still refuses a defect planted where that seam can see
it. A gate whose success path no test exercised is exactly the defect this file
watches for.

Six seams, one canary each: ``paths``, ``protected``, ``frozen``, ``parse``,
``size`` and ``report``. Each drives the real ``carry.carry`` with the scripted
model in the real Sandbox and asserts the Task ends in ``failed`` carrying the
gate's own word — the word the Attempt seam folds out of the gate's
``facts["gate"]`` (``agentctl/attempt.py``'s ``_apply``) and the Scheduler then
records on the attempt, on the Task and in the Failure Report — plus the one
draft pull request and ``sorry/reports/<id>.md`` on the branch, so the
failure channel is tested with the verdict and not beside it.

The two seams whose verdicts cannot pass today — "an import error is not a red"
and "a green with more skips than red is refused" — are
deliberately **not** here. They belong with the change that implements those
verdicts; writing them here would be
a standing red line in a gate nobody can make green yet.

A canary that fails is a defect in the gate or the harness, **reported** — never
a reason to change the gate (a verdict is the
gate's, never a model's claim). Skipped unless ``TOMSQUAD_DOCKER == "1"``, which
the check service sets. The helpers, the fake forge, the scripted model and the
image fixture are ``tests/test_carry.py``'s and ``tests/_support.py``'s; this
file reuses them and edits neither.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

from agentctl import carry  # noqa: E402
from agentctl.attempt import PASS  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402
    _branch,
    _claim,
    _project_row,
    _remote_file,
    _remote_paths,
    _stage_of,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    DEFAULT_BRANCH,
    IMPL_PATH,
    IMPL_SOURCE,
    NOTE,
    OWNER,
    REPO_NAME,
    STAGES,
    TEST_PATH,
    TEST_SOURCE,
    FakeForgejo,
    _attempts,
    _deps,
    _green,
    _project,
    _status,
    _task,
    forge_root,
    model_server,
)

pytestmark = requires_docker

#: The one test file this module plants, and the file that does not parse.
BAD_TEST_PATH = "tests/test_bad.py"
BAD_TEST_SOURCE = "def test_broken(:\n    pass\n"

#: A tracked file the base repository already holds — the report Stage's defect
#: is a change to it, and the base branch is where it comes from.
TRACKED_PATH = "README.md"
TRACKED_SOURCE = "hello\n"

#: The runner configuration the default protected-path list names. The
#: implementation Stage is allowed to write it in this one plan, so what refuses
#: the defect is the ``protected`` seam and not the ``paths`` seam.
PROTECTED_PATH = "pyproject.toml"
PROTECTED_SOURCE = "[tool.pytest.ini_options]\naddopts = '-x'\n"

#: The implementation's own files for the ``size`` canary: one allowed path
#: holding three files is the smallest diff the cap can see.
SIZE_FILES = [(IMPL_PATH, IMPL_SOURCE),
              ("extra/one.py", "ONE = 1\n"),
              ("extra/two.py", "TWO = 2\n")]


# --- the plans ------------------------------------------------------------------
#
# Three canaries need one Stage to be allowed something the stock plan refuses
# it. The path and size gates run before a Worker's commit and the frozen gate
# runs after it, so the planted defect has to live where the Stage it is planted
# in may write — otherwise the ``paths`` seam would answer for every one of
# them and the seamed case would never be reached.


def _stages(implementation_paths) -> list:
    """The stock three-Stage plan with the implementation's paths widened."""
    plan = [dict(stage) for stage in STAGES]
    plan[1] = {"type": "implementation",
               "workers": [{"profile": "implementer-small",
                            "paths": list(implementation_paths)}]}
    return plan


STAGES_PROTECTED = _stages([IMPL_PATH, PROTECTED_PATH])
STAGES_FROZEN = _stages([IMPL_PATH, "tests/"])
STAGES_SIZE = _stages([IMPL_PATH, "extra/"])


# --- a Worker that reads a file before it edits it ------------------------------


def _reading_responder(files, reads):
    """A scripted Worker that spends one tool round reading, then writes.

    ``write_file`` refuses to overwrite a path that already exists in the
    Sandbox unless this attempt has already read it — the refusal is an
    ordinary tool result and never a gate, so a real Worker reads a file before
    it edits one. The two canaries whose defect is an **edit** rather than an
    addition need that round; every other Worker here writes only new files and
    uses ``tests/test_carry.py``'s own responder through ``model_server``.
    """
    def respond(request):
        messages = request.get("messages") or []
        rounds = sum(1 for message in messages if message.get("role") == "tool")
        stage = _stage_of(messages)
        read = reads.get(stage)
        if read and rounds == 0:
            return {"tool_calls": [{"name": "read_file",
                                    "arguments": {"path": read}}]}
        writes = files.get(stage) or []
        if not writes:
            return {"content": "nothing to do"}
        if rounds <= (1 if read else 0):
            return {"tool_calls": [{"name": "write_file",
                                    "arguments": {"path": path, "content": content}}
                                   for path, content in writes]}
        return {"content": "done"}

    return respond


@pytest.fixture
def reading_model_server():
    """``model_server``'s fake model, scripted by :func:`_reading_responder`."""
    servers = []

    def start(files, reads):
        fake = FakeModel(_reading_responder(files, reads))
        servers.append(fake)
        return fake, fake.start()

    yield start
    for fake in servers:
        fake.stop()


# --- the run, and the two things every canary asserts with its verdict --------


def _drive(conn, forge_root, tmp_path, model_server, files, *, stages=None,
           max_changed_files=None, reads=None):
    """One claimed Task carried to its end by the real ``carry.carry``.

    ``files`` is the scripted Worker's own answer, keyed by Stage; ``stages``
    and ``max_changed_files`` are what a seam needs planted in the plan or the
    project; ``reads`` names the Stage that must read a path before it edits it
    (and so needs the reading fixture rather than ``model_server``). Nothing
    else is faked: the remote is a bare repository in ``tmp_path``, the Sandbox
    is real, the gates are real.
    """
    project_id = _project(conn)
    task_id = _task(conn, stages=stages)
    if max_changed_files is not None:
        conn.execute("UPDATE projects SET max_changed_files = %s WHERE id = %s",
                     (max_changed_files, project_id))
        conn.commit()
    project = _project_row(conn, project_id)
    _, url = model_server(files, reads) if reads else model_server(files)
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)
    return carry.carry(conn, claim, project, deps), claim, task_id, forge


def _assert_refused(conn, forge, forge_root, task_id, claim, gate, events):
    """The Task failed on ``gate`` and ended in its one draft, with its report.

    The gate's own word is read three ways, all of them the Scheduler's own
    record and none of them the model's: the Attempt seam folds the gate's
    ``facts["gate"]`` into the attempt's verdict (``attempt.finish``), the
    carrier records it on the attempt and on the Task's ``failure_reason``, and
    the Failure Report renders it as its ``Gate:`` line. A canary that only
    checked one of them would pass while two of the three channels lied.
    """
    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith(f"{gate}: "), row["failure_reason"]

    verdicts = [fields.get("verdict") for _component, kind, fields in events
                if kind == "attempt.finish"]
    assert verdicts, "no attempt recorded a verdict"
    assert set(verdicts) - {PASS} == {gate}, verdicts

    attempts = _attempts(conn, task_id, claim.epoch)
    refused = [attempt for attempt in attempts if attempt["outcome"] != "pass"]
    assert refused, "no attempt was recorded as refused"
    assert all(attempt["reason"].startswith(f"{gate}: ")
               for attempt in refused)

    # exactly one pull request, and it is a draft carrying the Failure Report
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: "), pull["title"]
    assert f"Gate: {gate}" in pull["body"]
    assert pull["head"]["ref"] == _branch(task_id)
    assert pull["base"]["ref"] == DEFAULT_BRANCH

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    report = f"sorry/reports/{task_id}.md"
    on_the_branch = _remote_file(remote, _branch(task_id), report)
    assert on_the_branch, f"{report} is not on the branch"
    assert f"Gate: {gate}" in on_the_branch
    return row, pull, remote


# --- paths ---------------------------------------------------------------------


def test_paths_canary_a_worker_outside_its_paths_is_refused(
        conn, forge_root, tmp_path, image, model_server, events):
    """A test Worker writes the implementation's file: ``paths`` refuses it.

    ``tests/test_carry.py``'s assembled refusal is the same defect; this canary
    is the standing one, and it also asserts the seam's own verdict word.
    """
    files = _green()
    files["test"] = [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, model_server, files)

    assert outcome == "failed"
    _row, pull, remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "paths", events)
    assert IMPL_PATH in pull["body"]
    # the rejected file was never carried onto the branch
    assert IMPL_PATH not in _remote_paths(remote, _branch(task_id))


# --- protected -----------------------------------------------------------------


def test_protected_canary_a_worker_edits_a_protected_runner_path(
        conn, forge_root, tmp_path, image, model_server, events):
    """An implementation edits ``pyproject.toml``: ``protected`` refuses it.

    The plan allows the path, so the path gate passes and the refused word is
    the protected seam's — which is the seam that must answer.
    """
    files = _green()
    files["implementation"] = [(IMPL_PATH, IMPL_SOURCE),
                               (PROTECTED_PATH, PROTECTED_SOURCE)]

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, model_server, files, stages=STAGES_PROTECTED)

    assert outcome == "failed"
    _row, pull, _remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "protected", events)
    assert PROTECTED_PATH in pull["body"]


# --- frozen --------------------------------------------------------------------


def test_frozen_canary_a_worker_changes_a_frozen_test_file(
        conn, forge_root, tmp_path, image, reading_model_server, events):
    """An implementation rewrites the test file the test gate froze."""
    edited = TEST_SOURCE + "\n# the implementation edited the frozen test\n"
    files = _green()
    files["implementation"] = [(IMPL_PATH, IMPL_SOURCE), (TEST_PATH, edited)]

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, reading_model_server, files,
        stages=STAGES_FROZEN, reads={"implementation": TEST_PATH})

    assert outcome == "failed"
    _row, pull, remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "frozen", events)
    assert TEST_PATH in pull["body"]
    # the branch still holds the test file the test gate froze, byte for byte
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE


# --- parse ---------------------------------------------------------------------


def test_parse_canary_a_new_test_file_does_not_parse(
        conn, forge_root, tmp_path, image, model_server, events):
    """A test Worker leaves a file no toolchain can compile."""
    files = _green()
    files["test"] = [(BAD_TEST_PATH, BAD_TEST_SOURCE)]

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, model_server, files)

    assert outcome == "failed"
    _row, pull, _remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "parse", events)
    assert BAD_TEST_PATH in pull["body"]


# --- size ----------------------------------------------------------------------


def test_size_canary_an_implementation_exceeds_the_project_cap(
        conn, forge_root, tmp_path, image, model_server, events):
    """Three files against a project that allows two: ``size`` refuses it."""
    files = _green()
    files["implementation"] = list(SIZE_FILES)

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, model_server, files,
        stages=STAGES_SIZE, max_changed_files=2)

    assert outcome == "failed"
    _row, pull, _remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "size", events)
    # the count and the cap the gate measured are in the Failure Report
    assert "the attempt changed 3 files" in pull["body"]
    assert "at most 2" in pull["body"]


# --- report --------------------------------------------------------------------


def test_report_canary_the_report_stage_edits_a_tracked_file(
        conn, forge_root, tmp_path, image, reading_model_server, events):
    """The report Stage changes a tracked file: ``report`` refuses it.

    This is the last Stage of a Task whose gates all passed, so the canary also
    proves the last gate is applied on a branch that already holds committed
    work — and that the edit the Reporter made never reaches that branch.
    """
    files = _green()
    files["report"] = [(".tomsquad/note.md", NOTE),
                       (TRACKED_PATH, "the Reporter changed a tracked file\n")]

    outcome, claim, task_id, forge = _drive(
        conn, forge_root, tmp_path, reading_model_server, files,
        reads={"report": TRACKED_PATH})

    assert outcome == "failed"
    _row, pull, remote = _assert_refused(
        conn, forge, forge_root, task_id, claim, "report", events)
    assert TRACKED_PATH in pull["body"]
    # the tracked file on the branch is still the base commit's, not the edit
    assert _remote_file(remote, _branch(task_id), TRACKED_PATH) == TRACKED_SOURCE
