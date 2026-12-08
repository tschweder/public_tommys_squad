"""tests/test_settings_engine.py — the engine under a project's settings.

The Scheduler resolves a project's settings **once
per Task Execution, at the claim**, from the project file — never from the
queue's cache — and every attempt of that execution runs under what it
resolved. These cases drive the real seam: a real claim on the real queue, the
real Sandbox, the real gates and a bare repository; only the Workers' model and
the forge are fakes.

What is proved, one setting at a time: the retry budget, the Acceptance
Command's timeout, the Sandbox limits, a role's bounds and its project
guidance, the parse gate's switch, green's skip condition, the token ceiling,
and a project's own gate — which is *added* to the engine's gates and runs in
a fresh Sandbox the Scheduler creates, with no model anywhere near it. The
last block proves the wall: with every setting at its most permissive the
path gate, the frozen-file gate, red and green still refuse.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import attempt, carry, gates, junit, projects, sandbox as sb  # noqa: E402
from agentctl import settings  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    ACCEPTANCE,
    FakeForgejo,
    IMPL_PATH,
    IMPL_SOURCE,
    NOTE,
    TEST_PATH,
    TEST_SOURCE,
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

PROJECT_FILE = ("slug: demo\nowner: tommy\nrepo: demo\ndefault_branch: main\n"
                "concurrency_limit: 1\n")


@pytest.fixture
def project_file(tmp_path, monkeypatch):
    """Write the project's own file where the Scheduler reads it."""
    directory = tmp_path / "projects"
    directory.mkdir()
    monkeypatch.setattr(projects, "PROJECTS_DIR", directory)

    def write(block: str = "") -> Path:
        path = directory / "demo.yaml"
        path.write_text(PROJECT_FILE + block, encoding="utf-8")
        return path

    return write


def _run(conn, forge_root, tmp_path, model_server, files=None, *, forge=None):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(files or _green())
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)
    outcome = carry.carry(conn, claim, project, deps)
    return outcome, task_id, claim


def _gate_events(events) -> list:
    return [(fields.get("gate"), fields.get("passed"))
            for component, kind, fields in events
            if component == "scheduler" and kind == "scheduler.gate"]


# --- the resolution itself ------------------------------------------------------


def test_a_project_with_no_file_runs_under_the_catalogs_defaults(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    resolved = [fields for component, kind, fields in events
                if kind == "scheduler.settings"]
    assert len(resolved) == 1, "resolved once per Task Execution, at the claim"
    assert resolved[0]["overrides"] == []
    assert resolved[0]["found"] is False


def test_the_resolved_settings_name_what_the_project_changed(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    project_file("settings:\n  retries:\n    model: 3\n  sandbox:\n    memory: 1g\n")
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    resolved = [fields for component, kind, fields in events
                if kind == "scheduler.settings"]
    assert resolved[0]["overrides"] == ["retries.model", "sandbox.memory"]
    assert resolved[0]["found"] is True


def test_a_project_file_the_loader_refuses_runs_under_the_defaults_and_says_so(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    project_file("settings:\n  gates:\n    red: false\n")
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    resolved = [fields for component, kind, fields in events
                if kind == "scheduler.settings"]
    assert resolved[0]["overrides"] == []
    assert "gates.red" in resolved[0]["refused"]


# --- retries, timeouts, limits ---------------------------------------------------


def test_the_model_retry_budget_is_the_projects(
        conn, forge_root, tmp_path, image, model_server, project_file):
    project_file("settings:\n  retries:\n    model: 1\n")
    files = {"test": [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]}
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, files)
    assert outcome == "failed"
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["attempt_no"] for a in attempts] == [1], "one attempt, where the default is two"


def test_the_acceptance_timeout_and_the_sandbox_limits_are_the_projects(
        conn, forge_root, tmp_path, image, model_server, project_file, monkeypatch):
    project_file("settings:\n  limits:\n    acceptance_timeout: 240\n"
                 "  sandbox:\n    memory: 1g\n    cpus: 1\n    pids: 256\n")
    timeouts, created = [], []
    real_run, real_create = gates.run_acceptance, sb.Sandbox.create.__func__

    def run_acceptance(tree, command, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return real_run(tree, command, **kwargs)

    def create(cls, image_name, *, name, labels, limits=sb.Limits()):
        created.append((labels.get("tomsquad.role"), limits))
        return real_create(cls, image_name, name=name, labels=labels, limits=limits)

    monkeypatch.setattr(gates, "run_acceptance", run_acceptance)
    monkeypatch.setattr(sb.Sandbox, "create", classmethod(create))
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    assert timeouts and set(timeouts) == {240}
    expected = sb.Limits(cpus="1", memory="1g", pids=256, tmp_size="512m")
    assert {role for role, _ in created} >= {"worker", "gate"}
    assert all(limits == expected for _, limits in created), created


def test_a_roles_bounds_and_guidance_reach_only_that_worker(
        conn, forge_root, tmp_path, image, model_server, project_file, monkeypatch):
    project_file("settings:\n  roles:\n    implementer-small:\n      max_turns: 7\n"
                 "      timeout: 123\n      instructions: Use pnpm, never npm.\n")
    seen = []
    real = attempt.run_worker

    def record(**kwargs):
        seen.append((kwargs["profile"]["name"], kwargs["profile"]["max_turns"],
                     kwargs["deadline_s"], kwargs["briefing"]))
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    by_name = {name: (turns, deadline, briefing) for name, turns, deadline, briefing in seen}
    turns, deadline, briefing = by_name["implementer-small"]
    assert (turns, deadline) == (7, 123)
    assert "## Project guidance" in briefing and "Use pnpm, never npm." in briefing
    for name in ("testwriter", "reporter"):
        assert by_name[name][0] != 7
        assert "## Project guidance" not in by_name[name][2]
    # Guidance is below the binding rules, never above them.
    assert briefing.index("You are sealed") < briefing.index("## Project guidance")


def test_the_token_ceiling_ends_the_retries(
        conn, forge_root, tmp_path, image, model_server, project_file):
    """A refused attempt is not retried once the execution spent its ceiling."""
    project_file("settings:\n  retries:\n    model: 5\n  limits:\n    task_tokens: 1\n")
    files = {"test": [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]}
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, files)
    assert outcome == "failed"
    attempts = _attempts(conn, task_id, claim.epoch)
    assert len(attempts) == 1, "five model attempts were allowed and the ceiling granted one"
    assert "token ceiling" in attempts[0]["failure_report"]


# --- gates as data ----------------------------------------------------------------


def test_the_parse_gate_can_be_switched_off_and_says_so(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    project_file("settings:\n  gates:\n    parse: false\n")
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    names = [gate for gate, _ in _gate_events(events)]
    assert "parse" not in names
    assert {"paths", "frozen", "red", "green", "report"} <= set(names)
    skipped = [fields for _, kind, fields in events if kind == "scheduler.gate_skipped"]
    # …beside the criteria trace, which a Task filed without criterion ids
    # does not have either.
    assert [fields["gate"] for fields in skipped] == ["parse", "criteria"]


def test_a_projects_own_gate_runs_after_the_engines_and_can_refuse(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    project_file("settings:\n  retries:\n    model: 1\n  gates:\n    checks:\n"
                 "      - name: no-add\n        stage: implementation\n"
                 "        command: \"echo add.py is not wanted here; test ! -e add.py\"\n")
    forge = FakeForgejo()
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, forge=forge)
    assert outcome == "failed"
    attempts = _attempts(conn, task_id, claim.epoch)
    refused = attempts[-1]
    assert refused["outcome"] == "fail"
    assert refused["reason"].startswith("check:no-add: ")
    assert "add.py is not wanted here" in refused["failure_report"]
    # The refusal names the command the Scheduler ran, so the next attempt and
    # the human both know what the project asked for (a live run on 2026-11-18
    # failed three attempts on "exited 1" and nothing else).
    assert "test ! -e add.py" in refused["reason"]
    assert "test ! -e add.py" in refused["failure_report"]
    names = _gate_events(events)
    # The engine's own verdict was read first, and it passed.
    assert names.index(("green", True)) < names.index(("check:no-add", False))
    assert forge.created[0]["title"].startswith("WIP: ")


def test_a_passing_project_gate_changes_nothing_but_its_own_event(
        conn, forge_root, tmp_path, image, model_server, events, project_file):
    project_file("settings:\n  gates:\n    checks:\n"
                 "      - name: has-test\n        stage: test\n"
                 "        command: test -e tests/test_add.py\n"
                 "      - name: has-add\n        stage: implementation\n"
                 "        command: test -e add.py\n        timeout: 60\n")
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    names = _gate_events(events)
    assert ("check:has-test", True) in names and ("check:has-add", True) in names
    assert names.index(("red", True)) < names.index(("check:has-test", True))


def test_a_worker_is_told_the_projects_gates_for_its_own_stage(
        conn, forge_root, tmp_path, image, model_server, project_file, monkeypatch):
    """The gates are in the briefing as the Acceptance Command is: a Worker may
    run them, and only the Scheduler's own run counts."""
    project_file("settings:\n  gates:\n    checks:\n"
                 "      - name: has-test\n        stage: test\n"
                 "        command: test -e tests/test_add.py\n"
                 "      - name: has-add\n        stage: implementation\n"
                 "        command: test -e add.py\n")
    seen = {}
    real = attempt.run_worker

    def record(**kwargs):
        seen[kwargs["profile"]["name"]] = kwargs["briefing"]
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    assert "## Project gates" in seen["testwriter"]
    assert "has-test" in seen["testwriter"] and "test -e tests/test_add.py" in seen["testwriter"]
    assert "has-add" not in seen["testwriter"], "another Stage's gate is not this Worker's"
    assert "has-add" in seen["implementer-small"] and "test -e add.py" in seen["implementer-small"]
    assert "## Project gates" not in seen["reporter"]
    briefing = seen["implementer-small"]
    assert briefing.index("You are sealed") < briefing.index("## Project gates")


def test_a_silent_project_gate_still_says_what_it_ran(
        conn, forge_root, tmp_path, image, model_server, project_file):
    project_file("settings:\n  retries:\n    model: 1\n  gates:\n    checks:\n"
                 "      - name: quiet\n        stage: implementation\n"
                 "        command: test -e nowhere.txt\n")
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "failed"
    refused = _attempts(conn, task_id, claim.epoch)[-1]
    assert refused["reason"] == "check:quiet: exited 1 — test -e nowhere.txt"
    assert "printed nothing" in refused["failure_report"]


def test_a_project_gate_runs_in_a_sandbox_with_no_network_and_no_model(
        conn, forge_root, tmp_path, image, model_server, project_file, monkeypatch):
    project_file("settings:\n  gates:\n    checks:\n"
                 "      - name: sealed\n        stage: implementation\n"
                 "        command: \"! ls /sys/class/net | grep -v lo\"\n")
    outcome, _, _ = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing", "the check saw no interface but loopback"


# --- green's own condition ----------------------------------------------------------


def _acceptance(tests, skipped=0, failures=0, exit_code=0):
    return gates.AcceptanceRun(exit_code, junit.JUnitSummary(
        tests=tests, failures=failures, errors=0, skipped=skipped), "")


def test_green_ignores_skips_unless_the_project_bounds_them():
    assert gates.verdict_green(_acceptance(3, skipped=2), 3) is True
    assert gates.verdict_green(_acceptance(3, skipped=2), 3,
                               red_skipped=2, max_new_skips=0) is True
    assert gates.verdict_green(_acceptance(3, skipped=3), 3,
                               red_skipped=2, max_new_skips=1) is True
    with pytest.raises(gates.StageFailure) as refused:
        gates.verdict_green(_acceptance(3, skipped=3), 3, red_skipped=2, max_new_skips=0)
    assert refused.value.facts["gate"] == "green"
    assert "skipped" in str(refused.value)


def test_the_skip_bound_never_loosens_green():
    """With the bound set, every older condition of green still refuses."""
    with pytest.raises(gates.StageFailure):
        gates.verdict_green(_acceptance(3, failures=1), 3, red_skipped=0, max_new_skips=99)
    with pytest.raises(gates.StageFailure):
        gates.verdict_green(_acceptance(2), 3, red_skipped=0, max_new_skips=99)
    with pytest.raises(gates.StageFailure):
        gates.verdict_green(_acceptance(3, exit_code=1), 3, red_skipped=0, max_new_skips=99)


# --- the wall: nothing here loosens what the engine enforces -------------------------

PERMISSIVE = ("settings:\n  retries:\n    model: 1\n  gates:\n    parse: false\n"
              "    green:\n      max_new_skips: 100000\n"
              "  sandbox:\n    cpus: 8\n    memory: 8g\n")


def test_the_path_gate_still_refuses_under_the_most_permissive_settings(
        conn, forge_root, tmp_path, image, model_server, project_file):
    project_file(PERMISSIVE)
    files = {"test": [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]}
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, files)
    assert outcome == "failed"
    assert _attempts(conn, task_id, claim.epoch)[0]["reason"].startswith("paths: ")


def test_red_still_refuses_a_test_that_passes_before_the_implementation(
        conn, forge_root, tmp_path, image, model_server, project_file):
    project_file(PERMISSIVE)
    files = {"test": [(TEST_PATH, "def test_nothing():\n    assert True\n")]}
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, files)
    assert outcome == "failed"
    assert _attempts(conn, task_id, claim.epoch)[0]["reason"].startswith("red: ")


def test_green_still_refuses_a_failing_implementation(
        conn, forge_root, tmp_path, image, model_server, project_file):
    project_file(PERMISSIVE)
    files = {"test": [(TEST_PATH, TEST_SOURCE)],
             "implementation": [(IMPL_PATH, "def add(a, b):\n    return a - b\n")]}
    outcome, task_id, claim = _run(conn, forge_root, tmp_path, model_server, files)
    assert outcome == "failed"
    assert _attempts(conn, task_id, claim.epoch)[-1]["reason"].startswith("green: ")


def test_every_sandbox_stays_sealed_whatever_the_limits_say():
    limits = sb.Limits(**settings.resolve({"sandbox.cpus": "8", "sandbox.memory": "8g",
                                           "sandbox.pids": 4096}).sandbox())
    argv = sb.create_argv("image", "name", {}, limits)
    joined = " ".join(argv)
    assert "--network none" in joined and "--read-only" in joined
    assert "--cap-drop ALL" in joined and "no-new-privileges" in joined
    assert "--memory 8g" in joined and "--cpus 8" in joined and "--pids-limit 4096" in joined
