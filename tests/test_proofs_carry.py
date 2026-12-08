"""tests/test_proofs_carry.py — coverage and mutation in a real Task Execution.

``carry()`` as in ``tests/test_carry.py``. The implementation here has a branch
its test never takes and a line its test never checks, and what is asserted is
that the Scheduler says so — in the Evidence Package and the pull request —
without refusing anything, until the project names a minimum.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, projects, settings  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    FakeForgejo,
    IMPL_PATH,
    NOTE,
    TEST_PATH,
    _attempts,
    _deps,
    _project,
    _task,
    forge_root,
    model_server,
)

pytestmark = requires_docker

TESTS = ("def test_add():\n"
         "    import add\n"
         "    assert add.add(1, 2) == 3\n")
# Line 3 is a branch no test takes; the bound on line 2 is never probed.
WEAK = ("def add(a, b):\n"
        "    if a > 100:\n"
        "        return 0\n"
        "    return a + b\n")


def _run(conn, forge_root, tmp_path, model_server, monkeypatch, **overrides):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    resolved = settings.resolve({"retries.model": 1, **overrides})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    _, url = model_server({"test": [(TEST_PATH, TESTS)],
                           "implementation": [(IMPL_PATH, WEAK)],
                           "report": [(".tomsquad/note.md", NOTE)]})
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    outcome = carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url, forge))
    return (outcome, evidence.package_dir(project_id, task_id, claim.epoch), forge,
            _attempts(conn, task_id, claim.epoch))


def test_what_the_tests_do_not_look_at_is_reported_and_refuses_nothing(
        conn, forge_root, tmp_path, image, model_server, monkeypatch, events):
    outcome, package, forge, _ = _run(conn, forge_root, tmp_path, model_server,
                                      monkeypatch)

    assert outcome == "reviewing"
    tests = evidence.read_manifest(package)["tests"]
    cover = tests["coverage"]
    assert (cover["lines"], cover["covered"], cover["percent"]) == (4, 3, 75.0)
    assert cover["files"][IMPL_PATH]["uncovered"] == [3]
    mutation = tests["mutation"]
    assert mutation["run"] == mutation["generated"] >= 5
    assert mutation["killed"] >= 2                 # `+ → -`, `return … → None`
    survived = {(item["line"], item["mutation"]) for item in mutation["survivors"]}
    assert (2, "100 → 101") in survived            # the bound nobody probes
    assert (3, "0 → 1") in survived                # the branch nobody takes
    assert (4, "+ → -") not in survived
    body = forge.created[0]["body"]
    assert "coverage of the changed lines: 75 % (3 of 4)" in body
    assert f"`{IMPL_PATH}` not executed: 3" in body
    assert f"survived: `{IMPL_PATH}:2` 100 → 101" in body
    advised = {fields["gate"]: fields["passed"] for _component, kind, fields in events
               if kind == "scheduler.advisory"}
    assert advised["coverage"] is True and advised["mutation"] is True


def test_a_minimum_makes_the_measurement_a_gate(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    outcome, _, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                       monkeypatch, **{"proof.coverage.min": 90})

    assert outcome == "failed"
    assert attempts[-1]["stage"] == "implementation"
    assert attempts[-1]["reason"] == ("coverage: coverage of the changed lines is 75 %,"
                                      " and this project asks for 90 %")


def test_a_mutation_minimum_names_the_score(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    outcome, _, _, attempts = _run(conn, forge_root, tmp_path, model_server,
                                   monkeypatch, **{"proof.mutation.min_score": 100})

    assert outcome == "failed"
    assert attempts[-1]["reason"].startswith(
        "mutation: the mutation score of the changed lines is ")


def test_both_can_be_switched_off(conn, forge_root, tmp_path, image, model_server,
                                  monkeypatch, events):
    outcome, package, forge, _ = _run(
        conn, forge_root, tmp_path, model_server, monkeypatch,
        **{"proof.coverage.mode": "off", "proof.mutation.mode": "off"})

    assert outcome == "reviewing"
    tests = evidence.read_manifest(package)["tests"]
    assert tests["coverage"] is None and tests["mutation"] is None
    assert "Proofs on the changed lines" not in forge.created[0]["body"]
    assert {"coverage", "mutation"} <= {
        fields["gate"] for _component, kind, fields in events
        if kind == "scheduler.gate_skipped"}
