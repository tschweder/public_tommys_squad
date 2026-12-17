"""tests/test_lesson_detector.py — the detector.

The public-source pass measures the software with work nobody here wrote, and its
**lessons are the output**. This module is the detector: fixed rules
over the Queue's own facts — ``pass_records`` joined to ``tasks`` and
``attempts`` — that produce one lesson per ``(case, gate, signature)`` at no
token cost, and that decide nothing.

Seven rules, and no more: ``gate`` (an attempt that failed a named gate),
``stalled`` (a stop reason of ``stalled`` or ``max_turns``), ``grade`` (a case
graded ``not-solved`` or ``regressed`` while its own gates were green — the most
valuable lesson the pass produces), ``cost`` (a case above the pass's own median
by the documented factor), ``unknown`` (a failure whose reason matches no
rule, which is itself a finding about the software), and the two of planned
against built: ``built-not-planned`` and ``planned-not-built``, read from the
lists the Task's last Model Worker attempt kept, with the Task, the Planner's
model and the Worker's model as evidence.

Everything here is offline, reads only the throwaway database ``conn`` gives each
test, and costs nothing.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import debuglog, lesson_detector, lessons, public_source  # noqa: E402,F401
from _support import events  # noqa: E402,F401

from scripts import run_public_source  # noqa: E402

#: Every lesson names exactly these facts, in the contracted shape.
LESSON_KEYS = {"case_slug", "task_id", "epoch", "stage", "gate", "reason",
               "signature", "evidence"}

#: The pass every fixture below records under.
PASS = "pass-1"


# --- helpers ------------------------------------------------------------------


def _seed_task(conn, slug: str, *, state: str = "reviewing") -> int:
    """One Target Project and one Task, in the shape the Planner files."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'planner', %s) RETURNING id",
        (project_id, state)).fetchone()[0]
    conn.commit()
    return task_id


def _case(conn, slug: str, *, grade=None, head_sha=None, pass_id: str = PASS) -> int:
    """One case: a Task, and the pass record that links the pass to it."""
    task_id = _seed_task(conn, slug)
    public_source.record_facts(conn, pass_id=pass_id, case={"slug": slug},
                               task={"id": task_id}, grade=grade,
                               head_sha=head_sha)
    return task_id


def _stage(conn, task_id: int, kind: str = "implementation", ordinal: int = 2) -> int:
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
        " RETURNING id", (task_id, ordinal, kind)).fetchone()[0]
    conn.commit()
    return stage_id


def _attempt(conn, task_id: int, *, stage_id=None, epoch: int = 1,
             attempt_no: int = 1, outcome: str = "fail", reason=None,
             tokens_in: int = 0, tokens_out: int = 0, duration_ms: int = 1000,
             tests_total=None, tests_failed=None, tests_errors=None) -> int:
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, attempt_no, outcome,"
        " reason, tokens_in, tokens_out, duration_ms, tests_total, tests_failed,"
        " tests_errors)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, stage_id, attempt_no, outcome, reason, tokens_in,
         tokens_out, duration_ms, tests_total, tests_failed,
         tests_errors)).fetchone()[0]
    conn.commit()
    return attempt_id


def _keys(found: list[dict]) -> list[tuple]:
    return [(lesson["case_slug"], lesson["gate"], lesson["signature"])
            for lesson in found]


# --- the gate rule -------------------------------------------------------------


def test_every_named_gate_becomes_one_lesson(conn):
    for index, gate in enumerate(lessons.LESSON_GATES):
        slug = f"case-{gate}"
        task_id = _case(conn, slug)
        _attempt(conn, task_id, reason=f"{gate}: 3 tests, 1 failure")

    found = lesson_detector.detect(conn, PASS)
    assert [(lesson["case_slug"], lesson["gate"]) for lesson in found] == [
        (f"case-{gate}", gate) for gate in sorted(lessons.LESSON_GATES)]


def test_a_gate_lesson_names_the_case_the_task_and_its_execution(conn):
    task_id = _case(conn, "case-red")
    stage_id = _stage(conn, task_id)
    _attempt(conn, task_id, stage_id=stage_id, epoch=4, attempt_no=2,
             reason="red: 3 tests, 1 failure")

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert set(lesson) == LESSON_KEYS
    assert lesson["case_slug"] == "case-red"
    assert lesson["task_id"] == task_id
    assert lesson["epoch"] == 4
    assert lesson["stage"] == "implementation"
    assert lesson["gate"] == "red"
    assert lesson["reason"] == "3 tests, 1 failure"
    assert lesson["signature"] == lessons.signature("red", "3 tests, 1 failure")
    assert "red: 3 tests, 1 failure" in lesson["evidence"]


def test_one_lesson_per_case_gate_and_signature_not_per_attempt(conn):
    """A retry with the same shape is one lesson; a different shape is another."""
    task_id = _case(conn, "case-red")
    _attempt(conn, task_id, epoch=1, attempt_no=1, reason="red: 3 tests, 1 failure")
    # Same shape, different numbers: one signature, and the first attempt is kept.
    _attempt(conn, task_id, epoch=5, attempt_no=2, reason="red: 41 tests, 2 failure")
    _attempt(conn, task_id, epoch=9, attempt_no=3,
             reason="red: the suite failed to collect")

    found = lesson_detector.detect(conn, PASS)
    assert [lesson["gate"] for lesson in found] == ["red", "red"]
    assert len(found) == 2, "one lesson per (case, gate, signature), never per attempt"
    assert len({lesson["signature"] for lesson in found}) == 2
    by_signature = {lesson["signature"]: lesson for lesson in found}
    assert by_signature[lessons.signature("red", "3 tests, 1 failure")]["epoch"] == 1
    assert by_signature[lessons.signature(
        "red", "the suite failed to collect")]["epoch"] == 9


# --- the stalled rule ----------------------------------------------------------


def test_a_stalled_or_max_turns_stop_becomes_one_lesson(conn):
    stalled_task = _case(conn, "case-stalled")
    _attempt(conn, stalled_task, reason="stalled: stalled")
    turns_task = _case(conn, "case-maxturns")
    _attempt(conn, turns_task, reason="budget: max_turns")

    found = lesson_detector.detect(conn, PASS)
    assert [(lesson["case_slug"], lesson["gate"], lesson["reason"])
            for lesson in found] == [
        ("case-maxturns", "stalled", "max_turns"),
        ("case-stalled", "stalled", "stalled"),
    ]


def test_a_stall_with_its_kind_is_the_same_stalled_lesson(conn):
    """The attempt's reason names the stall's kind beside the stop reason; the
    lesson is the one a stall always was, with the reason kept as evidence."""
    task_id = _case(conn, "case-reread")
    _attempt(conn, task_id, reason="stalled: stalled (re-read)")

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert (lesson["gate"], lesson["reason"]) == ("stalled", "stalled")
    assert lesson["signature"] == lessons.signature("stalled", "stalled")
    assert "stalled (re-read)" in lesson["evidence"]


def test_a_deadline_stop_is_not_the_stalled_rule(conn):
    """The rule names ``stalled`` and ``max_turns`` and nothing else."""
    task_id = _case(conn, "case-deadline")
    _attempt(conn, task_id, reason="budget: deadline")

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert lesson["gate"] == "unknown"


# --- the grade rule ------------------------------------------------------------


def test_a_not_solved_case_with_green_gates_is_the_sharpest_lesson(conn):
    task_id = _case(conn, "case-not-solved", grade="not-solved", head_sha="b" * 40)
    _attempt(conn, task_id, outcome="pass", reason=None, tests_total=12,
             tests_failed=0, tests_errors=0)

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert lesson["gate"] == "grade"
    assert lesson["case_slug"] == "case-not-solved"
    assert lesson["task_id"] == task_id
    assert lesson["reason"] == "graded not-solved while the system's own gates were green"
    assert "12 tests" in lesson["evidence"]


def test_a_regressed_case_with_green_gates_is_a_grade_lesson(conn):
    task_id = _case(conn, "case-regressed", grade="regressed")
    _attempt(conn, task_id, outcome="pass", tests_total=12, tests_failed=0)

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert lesson["gate"] == "grade"
    assert lesson["reason"] == "graded regressed while the system's own gates were green"


def test_the_grade_rule_is_silent_when_the_case_is_solved(conn):
    task_id = _case(conn, "case-solved", grade="solved")
    _attempt(conn, task_id, outcome="pass", tests_total=12, tests_failed=0)

    assert lesson_detector.detect(conn, PASS) == []


def test_the_grade_rule_is_silent_when_the_tasks_own_gates_were_red(conn):
    """A case the software already refused is not "green gates, failed reality"."""
    task_id = _case(conn, "case-red-graded", grade="not-solved")
    _attempt(conn, task_id, attempt_no=1, outcome="pass", tests_total=12,
             tests_failed=0)
    _attempt(conn, task_id, attempt_no=2, outcome="fail",
             reason="green: 12 tests, 1 failure")

    found = lesson_detector.detect(conn, PASS)
    assert [lesson["gate"] for lesson in found] == ["green"]


def test_the_grade_rule_is_silent_before_the_pass_computed_a_grade(conn):
    task_id = _case(conn, "case-authored")
    _attempt(conn, task_id, outcome="pass", tests_total=12, tests_failed=0)

    assert lesson_detector.detect(conn, PASS) == []


# --- the cost rule -------------------------------------------------------------


def test_a_case_above_the_pass_median_by_the_factor_is_a_cost_lesson(conn):
    for slug in ("case-cheap-a", "case-cheap-b", "case-expensive"):
        task_id = _case(conn, slug)
        tokens = 1000 if slug == "case-expensive" else 100
        _attempt(conn, task_id, outcome="pass", tokens_in=tokens, tokens_out=0)

    found = lesson_detector.detect(conn, PASS)
    assert [(lesson["case_slug"], lesson["gate"]) for lesson in found] == [
        ("case-expensive", "cost")]
    assert lesson_detector.COST_FACTOR == 2.0
    assert "tokens" in found[0]["reason"]


def test_wall_time_above_the_pass_median_is_a_cost_lesson_too(conn):
    for slug in ("case-quick-a", "case-quick-b", "case-slow"):
        task_id = _case(conn, slug)
        millis = 600_000 if slug == "case-slow" else 1_000
        _attempt(conn, task_id, outcome="pass", tokens_in=100, tokens_out=0,
                 duration_ms=millis)

    found = lesson_detector.detect(conn, PASS)
    assert [(lesson["case_slug"], lesson["gate"]) for lesson in found] == [
        ("case-slow", "cost")]
    assert "wall time" in found[0]["reason"]


def test_a_pass_with_no_median_has_no_cost_lesson(conn):
    """Every case the same is no case above the median."""
    for slug in ("case-one", "case-two", "case-three"):
        task_id = _case(conn, slug)
        _attempt(conn, task_id, outcome="pass", tokens_in=100, tokens_out=0,
                 duration_ms=1_000)

    assert lesson_detector.detect(conn, PASS) == []


# --- the unknown rule ----------------------------------------------------------


def test_a_failure_whose_reason_matches_no_rule_is_an_unknown_lesson(conn):
    task_id = _case(conn, "case-infra")
    _attempt(conn, task_id, outcome="infra_error",
             reason="infra: SandboxError: the box went away")

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert lesson["gate"] == "unknown"
    assert lesson["reason"] == "infra: SandboxError: the box went away"
    assert "SandboxError" in lesson["evidence"]


def test_a_failure_with_no_reason_at_all_is_still_an_unknown_lesson(conn):
    task_id = _case(conn, "case-silent")
    _attempt(conn, task_id, outcome="fail", reason=None)

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert lesson["gate"] == "unknown"
    assert lesson["reason"].strip(), "a lesson needs a reason the store can record"
    assert lesson["signature"] == lessons.signature("unknown", lesson["reason"])


def test_a_running_attempt_is_not_a_failure(conn):
    task_id = _case(conn, "case-running")
    _attempt(conn, task_id, outcome="running", reason=None)

    assert lesson_detector.detect(conn, PASS) == []


# --- planned against built ---------------------------------------------------------


def _planned(planned_and_built=((), ()), built_not_planned=((), ()),
             planned_not_built=((), ())) -> dict:
    """Planned against built, as a Model Worker's attempt keeps it."""
    def one(pair):
        return {"elements": list(pair[0]), "relationships": list(pair[1])}
    return {"planned_and_built": one(planned_and_built),
            "built_not_planned": one(built_not_planned),
            "planned_not_built": one(planned_not_built)}


def _filed_by(conn, task_id: int, model: str) -> None:
    """The Planner session that filed the Task, its turn answered by ``model``."""
    session = conn.execute(
        "INSERT INTO planner_sessions (project_id, title)"
        " SELECT project_id, 'a plan' FROM tasks WHERE id = %s RETURNING id",
        (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload, model_id, created_at)"
        " VALUES (%s, 1, 'assistant', '{}'::jsonb, %s, now() - interval '1 hour')",
        (session, model))
    conn.execute("UPDATE tasks SET planner_session = %s WHERE id = %s",
                 (str(session), task_id))
    conn.commit()


def _model_attempt(conn, task_id: int, planned: dict, *, outcome: str = "pass",
                   model: str = "worker-model", epoch: int = 1) -> int:
    """A Model Worker's attempt: no Stage, no Worker, its lists in ``evidence``."""
    import json
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason, model_id,"
        " evidence) VALUES (%s, %s, 1, %s, %s, %s, %s::jsonb) RETURNING id",
        (task_id, epoch, outcome, None if outcome == "pass" else "model-additive: x",
         model, json.dumps({"model": {"updated": outcome == "pass",
                                      "planned": planned}}))).fetchone()[0]
    conn.commit()
    return attempt_id


def test_built_but_not_planned_is_a_lesson_with_the_task_and_both_models(conn):
    task_id = _case(conn, "case-unplanned")
    _filed_by(conn, task_id, "planner-model")
    _model_attempt(conn, task_id, _planned(
        planned_and_built=(["Calc"], []),
        built_not_planned=(["Cache"], ["Web -> Cache"])), epoch=3)

    (lesson,) = lesson_detector.detect(conn, PASS)

    assert set(lesson) == LESSON_KEYS
    assert lesson["gate"] == lesson_detector.BUILT_NOT_PLANNED
    assert lesson["reason"] == "built but not planned"
    assert lesson["signature"] == lessons.signature(lesson_detector.BUILT_NOT_PLANNED,
                                                    "built but not planned")
    assert (lesson["task_id"], lesson["epoch"], lesson["stage"]) == (
        task_id, 3, "architecture")
    assert f"Task {task_id}" in lesson["evidence"]
    assert "the Planner's model planner-model" in lesson["evidence"]
    assert "the Worker's model worker-model" in lesson["evidence"]
    assert "elements `Cache`; relationships `Web -> Cache`" in lesson["evidence"]


def test_planned_but_not_built_is_a_lesson_with_the_task_and_both_models(conn):
    task_id = _case(conn, "case-unbuilt")
    _filed_by(conn, task_id, "planner-model")
    _model_attempt(conn, task_id, _planned(planned_not_built=(["Audit"], [])))

    (lesson,) = lesson_detector.detect(conn, PASS)

    assert lesson["gate"] == lesson_detector.PLANNED_NOT_BUILT
    assert lesson["reason"] == "planned but not built"
    assert "the Planner's model planner-model" in lesson["evidence"]
    assert "the Worker's model worker-model" in lesson["evidence"]
    assert "elements `Audit`" in lesson["evidence"]


def test_a_task_built_as_planned_teaches_nothing(conn):
    task_id = _case(conn, "case-as-planned")
    _model_attempt(conn, task_id, _planned(planned_and_built=(["Calc"], ["Web -> Calc"])))

    assert lesson_detector.detect(conn, PASS) == []


def test_the_lists_of_the_last_model_worker_attempt_are_the_ones_read(conn):
    """A refused attempt built nothing; the attempt after it, which passed, is
    what the Task ended with. A Task the Planner did not file names no
    Planner's model."""
    task_id = _case(conn, "case-retried")
    _model_attempt(conn, task_id, _planned(planned_not_built=(["Calc"], [])),
                   outcome="fail")
    _model_attempt(conn, task_id, _planned(planned_and_built=(["Calc"], []),
                                           built_not_planned=(["Cache"], [])))

    found = [lesson for lesson in lesson_detector.detect(conn, PASS)
             if lesson["gate"] in (lesson_detector.BUILT_NOT_PLANNED,
                                   lesson_detector.PLANNED_NOT_BUILT)]
    assert [lesson["gate"] for lesson in found] == [lesson_detector.BUILT_NOT_PLANNED]
    assert "the Planner's model unknown" in found[0]["evidence"]


def test_both_lessons_of_two_cases_share_their_signatures(conn):
    for slug in ("case-one", "case-two"):
        task_id = _case(conn, slug)
        _model_attempt(conn, task_id, _planned(built_not_planned=([slug], []),
                                               planned_not_built=(["Audit"], [])))

    found = lesson_detector.detect(conn, PASS)

    assert len(found) == 4
    assert len({lesson["signature"] for lesson in found}) == 2


# --- evidence is data, and capped ----------------------------------------------


def test_the_evidence_is_a_capped_fragment_of_the_systems_own_fact(conn):
    task_id = _case(conn, "case-long")
    long_reason = "model: " + ("x" * 5_000)
    _attempt(conn, task_id, reason=long_reason)

    (lesson,) = lesson_detector.detect(conn, PASS)
    assert 0 < len(lesson["evidence"]) <= lesson_detector.EVIDENCE_CHARS


# --- determinism and the pass's own facts --------------------------------------


def test_the_same_queue_facts_give_the_same_lessons_twice(conn):
    red = _case(conn, "case-red")
    _attempt(conn, red, reason="red: 3 tests, 1 failure")
    stalled = _case(conn, "case-stalled")
    _attempt(conn, stalled, reason="stalled: stalled")
    graded = _case(conn, "case-graded", grade="not-solved")
    _attempt(conn, graded, outcome="pass", tests_total=12, tests_failed=0)

    first = lesson_detector.detect(conn, PASS)
    second = lesson_detector.detect(conn, PASS)
    assert first == second
    assert len(first) == 3
    assert _keys(first) == sorted(_keys(first))


def test_a_pass_with_no_records_has_no_lessons(conn):
    _case(conn, "other-case", pass_id="some-other-pass")
    assert lesson_detector.detect(conn, PASS) == []


def test_the_detector_reads_only_the_pass_it_is_named(conn):
    task_id = _case(conn, "case-red")
    _attempt(conn, task_id, reason="red: 3 tests, 1 failure")

    assert lesson_detector.detect(conn, "some-other-pass") == []
    assert len(lesson_detector.detect(conn, PASS)) == 1


# --- no model, no network, no tokens -------------------------------------------


def _module_tree(relative: str) -> tuple[ast.AST, str]:
    source = (ROOT / relative).read_text(encoding="utf-8")
    return ast.parse(source, filename=relative), source


def test_the_detector_imports_no_model_and_no_network():
    tree, _ = _module_tree("agentctl/lesson_detector.py")
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {alias.name for alias in node.names}
    assert not any(name == "agentctl.agent" or name.startswith("agentctl.agent.")
                   for name in imported), imported
    assert imported.isdisjoint({"urllib", "urllib.request", "http", "http.client",
                                "socket", "requests", "agent"}), imported


def test_the_detector_calls_no_model_client():
    tree, _ = _module_tree("agentctl/lesson_detector.py")
    called = {node.func.attr for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert called.isdisjoint({"chat", "complete", "create", "messages", "post"})


def test_the_detector_writes_nothing(conn):
    """It returns records; it changes no Task, no attempt and no draft status."""
    _, source = _module_tree("agentctl/lesson_detector.py")
    for verb in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert verb not in source.upper(), verb


def test_carry_does_not_import_the_detector():
    """A lesson decides nothing: the Scheduler never reads one."""
    tree, source = _module_tree("agentctl/carry.py")
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {alias.name for alias in node.names}
    assert "lesson_detector" not in source
    assert not any(name.endswith("lesson_detector") for name in imported)


def test_only_the_operators_command_imports_the_detector():
    """It runs when the human asks, never automatically during a run."""
    importers = []
    for area in ("agentctl", "planner_panel", "scripts"):
        for path in sorted((ROOT / area).rglob("*.py")):
            if path.name == "lesson_detector.py":
                continue
            if "lesson_detector" in path.read_text(encoding="utf-8"):
                importers.append(path.relative_to(ROOT).as_posix())
    assert importers == ["scripts/run_public_source.py"], importers


# --- the operator command records what the detector found ----------------------


def test_the_lessons_command_records_every_lesson_through_the_store(monkeypatch):
    class _Connection:
        closed = False

        def close(self):
            self.closed = True

    sentinel = _Connection()
    seen: dict = {}

    monkeypatch.setattr(run_public_source.db, "connect", lambda role: sentinel)

    def fake_detect(conn, pass_id):
        seen["detect"] = (conn, pass_id)
        return [{"case_slug": "case-red", "task_id": 7, "epoch": 2,
                 "stage": "implementation", "gate": "red",
                 "reason": "3 tests, 1 failure", "signature": "sig",
                 "evidence": "red: 3 tests, 1 failure"}]

    monkeypatch.setattr(run_public_source.lesson_detector, "detect", fake_detect)
    recorded = []
    monkeypatch.setattr(run_public_source.lesson_store, "record",
                        lambda conn, **facts: recorded.append((conn, facts)) or 1)

    assert run_public_source.main(["lessons", "--pass", "pass-9"]) == 0
    assert seen["detect"] == (sentinel, "pass-9")
    assert sentinel.closed, "the command closes the connection it opened"
    assert len(recorded) == 1
    connection, facts = recorded[0]
    assert connection is sentinel
    assert facts == {"pass_id": "pass-9", "case_slug": "case-red", "task_id": 7,
                     "epoch": 2, "stage": "implementation", "gate": "red",
                     "reason": "3 tests, 1 failure", "signature": "sig",
                     "evidence": "red: 3 tests, 1 failure"}


# --- instrumentation -----------------------------------------------------------


def test_the_detector_declares_its_registered_component():
    assert lesson_detector.COMPONENT == "lesson.detector"
    assert debuglog.COMPONENTS["lesson.detector"]


def test_detecting_emits_one_event_naming_the_pass_and_the_lessons(conn, events):
    task_id = _case(conn, "case-red")
    _attempt(conn, task_id, reason="red: 3 tests, 1 failure")

    found = lesson_detector.detect(conn, PASS)

    emitted = [event for event in events
               if event[0] == "lesson.detector" and event[1] == "lesson.detected"]
    assert len(emitted) == 1
    fields = emitted[0][2]
    assert fields["pass_id"] == PASS
    assert fields["lessons"] == len(found) == 1
    assert fields["signatures"] == [found[0]["signature"]]
