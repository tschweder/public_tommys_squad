"""tests/test_skill_pins.py — a claim pins the Task's skills.

The Planner names a Task's skills; the claim says when those names become bytes.
Resolving them at each attempt would mean a skill retired or superseded between
filing and the attempt changed what ran without the human seeing it, and a retry
could run different instructions from the attempt it follows.

So the claim pins the set. The claim's own statement resolves each name to the
current approved version and the sha256 recorded at its approval, and writes
``[{name, version, sha256}]`` onto the Task's build state in that statement
(the claim is one statement, never a read-then-write). The attempt and
every retry load exactly those versions, verified against the pin's sha256, and
the attempt row keeps recording what its briefing carried. A
pin naming a version the queue does not hold refuses the attempt before a model
request or a run record — the same refusal a replay gets. A Task that
named none is pinned to the set its project and Stage types give it, so the claim
is deterministic for every Task. A hash mismatch is left out and reported and the
attempt still runs.

What this file asserts, and why each one is here:

- **The pin is recorded at claim.** A Task naming ``["a", "b"]`` records both
  names, their versions and their sha256 values on the claim's build state.
- **Naming none is deterministic.** The claim pins its project's and global
  skills for the Stage types it runs, and nothing else.
- **The pin is the claim's statement's own work.** One statement writes it — the
  statement that takes the Task — and no second statement does.
- **The attempt runs the pin.** A version superseded after the claim changes
  nothing that runs, and the attempt row records the pinned versions.
- **A retirement after the claim changes nothing.** The pinned version still
  runs at the version pinned.
- **A version the queue lacks refuses.** Before a model request and before a run
  record, in the same words a replay's refusal uses.
- **A mismatch is left out and reported**, and the attempt still runs.
- **A replay loads the same shape.** ``replay._pinned_skills`` produces the
  claim's own pin shape, and loads it to the same text.


The Scheduler's half builds like ``tests/test_carry.py`` and
``tests/test_skill_injection.py``: the forge is in memory, the remote is a bare
repository in ``tmp_path``, the Sandbox is real, and every assertion reads what
PostgreSQL and git actually hold rather than what a mock was told. Those cases
are skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets; the
rest need only the queue.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, queue, replay, skills  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    events,
    image,
    requires_docker,
)
from test_skill_injection import (  # noqa: E402,F401
    ACCEPTANCE,
    STAGES,
    _attempt_rows,
    _briefing_for,
    _deps,
    _project,
    _project_id,
    _project_row,
    _retire,
    _task,
    _write_version,
    approved_skill,
    briefings,
    document,
    forge_root,
    model_server,
)

docker_only = requires_docker

#: A sha256 that is the right shape and covers nothing the test holds.
NOTHING = "0" * 64


# --- the queue's side ------------------------------------------------------------


def pin(name, version, sha256):
    """One pin, as the claim stores it."""
    return {"name": name, "version": version, "sha256": sha256}


def pins_of(conn, task_id) -> tuple:
    """The pins one Task's claim recorded, as ``queue.parse_skill_pins`` reads them.

    Read as the owner from the row itself, so a pin written by anything but the
    claim would still be visible here.
    """
    row = conn.execute("SELECT skill_pins FROM tasks WHERE id = %s",
                       (task_id,)).fetchone()
    conn.commit()
    return queue.parse_skill_pins(row[0])


def name_skills(conn, task_id, names) -> None:
    """A Task's skill list, through its one writer.

    ``tomsquad_planner_set_task_skills`` is the only door that writes
    ``tasks.skills``; this connection is the owner, so the function's own
    validation is what runs — the same the Planner's role meets.
    """
    conn.execute(
        "SELECT tomsquad_planner_set_task_skills(%s, %s::text[], 'planner')",
        (task_id, list(names)))
    conn.commit()


def _named_task(conn, names, slug="demo") -> int:
    """A Task filed with the Planner's own names, then released.

    The names are written while the Task is parked — the function refuses a
    Task that is not — so this creates it, names it and releases it, which is
    the order a Planner's one transaction leaves behind.
    """
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    name_skills(conn, task_id, names)
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


# --- the pin's shape and its parse ----------------------------------------------


def test_parse_skill_pins_reads_a_claim_s_list_as_triples():
    """The claim's jsonb is ``[{name, version, sha256}]``; the store reads triples."""
    resolved = queue.parse_skill_pins([pin("b", 2, "b" * 64), pin("a", 1, "a" * 64)])

    assert resolved == (("b", 2, "b" * 64), ("a", 1, "a" * 64))
    assert queue.parse_skill_pins([]) == ()
    assert queue.parse_skill_pins(None) == ()
    # PostgreSQL may hand the column back as text to a caller that asked so.
    assert queue.parse_skill_pins(json.dumps([pin("a", 1, "a" * 64)])) == \
        (("a", 1, "a" * 64),)


@pytest.mark.parametrize("broken, problem", [
    ([pin("a", 0, "a" * 64)], "version"),
    ([pin("a", "1", "a" * 64)], "version"),
    ([{"name": "a", "version": 1}], "sha256"),
    ([pin("a", 1, "not a hash")], "sha256"),
    ([pin("", 1, "a" * 64)], "name"),
    ({"name": "a"}, "list"),
])
def test_parse_skill_pins_refuses_an_entry_that_is_not_a_pin(broken, problem):
    """A malformed pin is named, never silently skipped."""
    with pytest.raises(ValueError) as refused:
        queue.parse_skill_pins(broken)

    assert problem in str(refused.value), str(refused.value)


# --- the claim records the pins ---------------------------------------------------


def test_a_claim_on_a_task_naming_two_skills_records_both(conn):
    """A Task naming ["a", "b"] records both names, versions and sha256."""
    _project(conn)
    name_a, version_a, body_a, _id = approved_skill(conn, document("a"))
    name_b, version_b, body_b, _id = approved_skill(conn, document("b", stages=("test",)))
    task_id = _named_task(conn, [name_b, name_a])
    project = _project_row(conn, _project_id(conn))
    expected_a = pin(name_a, version_a, skills.sha256(body_a))
    expected_b = pin(name_b, version_b, skills.sha256(body_b))

    claim = _claim(conn, project.id)

    assert claim is not None and claim.task["id"] == task_id
    # Name order, the order the briefing renders them in.
    assert pins_of(conn, task_id) == (
        (expected_a["name"], expected_a["version"], expected_a["sha256"]),
        (expected_b["name"], expected_b["version"], expected_b["sha256"]),
    )


def test_a_claim_on_a_task_naming_none_pins_its_project_and_global_skills(conn):
    """Naming none pins the project's and global skills for the Stage types."""
    _project(conn, "demo")
    _project(conn, "other")
    project_name, project_version, project_body, _id = approved_skill(
        conn, document("project-lesson"))
    global_name, global_version, global_body, _id = approved_skill(
        conn, document("global-lesson"), slug=None)
    test_only, test_version, test_body, _id = approved_skill(
        conn, document("test-only", stages=("test",)))
    _other, _v, _b, _id = approved_skill(conn, document("other-lesson"), slug="other")
    retired, _v, _b, _id = approved_skill(conn, document("retired-lesson"))
    _retire(conn, "retired-lesson")

    task_id = _task(conn)
    project = _project_row(conn, _project_id(conn))

    claim = _claim(conn, project.id)

    assert claim is not None
    # Every active skill of the project and the global scope, for a Stage type
    # the Task runs; never another project's and never a retired one.
    assert pins_of(conn, task_id) == (
        (global_name, global_version, skills.sha256(global_body)),
        (project_name, project_version, skills.sha256(project_body)),
        (test_only, test_version, skills.sha256(test_body)),
    )


def test_a_claim_pins_only_names_the_task_named(conn):
    """A named set is the whole set: another eligible name is not added."""
    _project(conn)
    name_a, version_a, body_a, _id = approved_skill(conn, document("wanted"))
    approved_skill(conn, document("unwanted"))
    task_id = _named_task(conn, [name_a])
    project = _project_row(conn, _project_id(conn))

    _claim(conn, project.id)

    assert pins_of(conn, task_id) == (
        (name_a, version_a, skills.sha256(body_a)),)


class _RecordingConnection:
    """A connection that remembers every statement it was given, in order."""

    def __init__(self, inner):
        self.inner = inner
        self.statements: list[str] = []

    def execute(self, sql, params=None, **kwargs):
        self.statements.append(sql)
        if params is None:
            return self.inner.execute(sql)
        return self.inner.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_the_pin_is_written_in_the_claim_statement_itself(conn):
    """One statement both takes the Task and writes its pins.

    A read-then-write claim is the failure this forbids: two claims
    racing would each resolve the library from a snapshot that predates the
    other's commit, and the second statement could write pins for a Task it no
    longer holds. So the pin is the *claiming* statement's own expression, and
    no statement after it touches the column.
    """
    _project(conn)
    name_a, version_a, body_a, _id = approved_skill(conn, document("a"))
    task_id = _named_task(conn, [name_a])
    project = _project_row(conn, _project_id(conn))
    recorder = _RecordingConnection(conn)

    claim = queue.claim(recorder, project.id, "tester-1", 300, 1)

    assert claim is not None and claim.task["id"] == task_id
    writing = [sql for sql in recorder.statements if "skill_pins" in sql.lower()]
    assert len(writing) == 1, recorder.statements
    assert "UPDATE tasks" in writing[0]
    assert "state = 'claimed'" in writing[0]
    assert "skill_pins =" in writing[0]
    # And it is the one statement that takes work: no second UPDATE claims, and
    # nothing ran after the claim that could have written the pins.
    assert [sql for sql in recorder.statements if "UPDATE tasks" in sql] == writing
    assert recorder.statements.index(writing[0]) == len(recorder.statements) - 1
    assert pins_of(conn, task_id) == ((name_a, version_a, skills.sha256(body_a)),)


def test_the_builder_role_claims_and_the_pins_are_written(conn):
    """The claim must work as the role that claims.

    ``tomsquad_builder`` holds UPDATE on ``tasks`` column by column, so a new
    column the claim writes is a grant the migration has to make. A suite that
    claimed only as the owner would never see it.
    """
    _project(conn)
    name_a, version_a, body_a, _id = approved_skill(conn, document("a"))
    task_id = _named_task(conn, [name_a])
    project = _project_row(conn, _project_id(conn))

    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    conn.commit()
    try:
        claim = queue.claim(conn, project.id, "builder-1", 300, 1)
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()

    assert claim is not None
    assert pins_of(conn, task_id) == ((name_a, version_a, skills.sha256(body_a)),)


# --- the attempt runs the pin -----------------------------------------------------


@docker_only
def test_the_attempt_loads_the_pinned_versions_and_records_them(
        conn, forge_root, tmp_path, image, model_server, briefings):
    """Exactly the pinned versions, and the row says so.

    After the claim the library moves: a new version of both named skills is
    approved, so each name's *current* version is no longer the pinned one. The
    attempt still runs what the claim pinned, and the attempt row records it.
    """
    _project(conn)
    impl_name, impl_version, impl_body, impl_id = approved_skill(
        conn, document("impl-lesson"))
    test_name, test_version, test_body, test_id = approved_skill(
        conn, document("test-lesson", stages=("test",)))
    task_id = _named_task(conn, [impl_name, test_name])
    project = _project_row(conn, _project_id(conn))

    claim = _claim(conn, project.id)
    assert pins_of(conn, task_id) == (
        (impl_name, impl_version, skills.sha256(impl_body)),
        (test_name, test_version, skills.sha256(test_body)),
    )

    # The library moves on: two new, active, current versions.
    _write_version(conn, impl_id, document("impl-lesson",
                                           body="A newer instruction.\n"))
    _write_version(conn, test_id, document("test-lesson", stages=("test",),
                                           body="A newer test instruction.\n"))

    _, url = model_server()
    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url)) == "reviewing"

    implementation = _briefing_for(briefings.texts, "implementation")
    test_stage = _briefing_for(briefings.texts, "test")
    assert impl_body in implementation
    assert test_body in test_stage
    assert "A newer instruction." not in implementation
    assert "A newer test instruction." not in test_stage

    rows = _attempt_rows(conn, task_id, claim.epoch)
    assert [row["stage"] for row in rows] == ["test", "implementation", "report"]
    assert rows[0]["skills"] == [{"skill": test_name, "version": test_version}]
    assert rows[1]["skills"] == [{"skill": impl_name, "version": impl_version}]
    assert rows[2]["skills"] == []


@docker_only
def test_a_version_retired_after_the_claim_still_runs_at_the_version_pinned(
        conn, forge_root, tmp_path, image, model_server, briefings):
    """A retirement between filing and the attempt changes nothing that runs."""
    _project(conn)
    name, version, body, _id = approved_skill(conn, document("retired-later"))
    task_id = _named_task(conn, [name])
    project = _project_row(conn, _project_id(conn))

    claim = _claim(conn, project.id)
    _retire(conn, name)

    _, url = model_server()
    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url)) == "reviewing"

    implementation = _briefing_for(briefings.texts, "implementation")
    assert body in implementation
    rows = _attempt_rows(conn, task_id, claim.epoch)
    assert [row["stage"] for row in rows] == ["test", "implementation", "report"]
    assert rows[1]["skills"] == [{"skill": name, "version": version}]


@docker_only
def test_a_pinned_version_the_queue_does_not_hold_refuses_the_attempt(
        conn, forge_root, tmp_path, image, model_server, briefings):
    """Refused before a model request and before a run record.

    The build state is written here as the owner, which is what an out-of-band
    record is — a restored backup, a hand-run psql — and the refusal is the one
    a replay gets.
    """
    _project(conn)
    name, version, _body, _id = approved_skill(conn, document("a"))
    task_id = _named_task(conn, [name])
    project = _project_row(conn, _project_id(conn))
    claim = _claim(conn, project.id)
    conn.execute("UPDATE tasks SET skill_pins = %s::jsonb WHERE id = %s",
                 (json.dumps([pin(name, 9, NOTHING)]), task_id))
    conn.commit()

    _, url = model_server()
    with pytest.raises(ValueError) as refused:
        carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url))

    assert name in str(refused.value), str(refused.value)
    assert "9" in str(refused.value)
    assert "does not hold" in str(refused.value)
    assert briefings.texts == []
    assert _attempt_rows(conn, task_id, claim.epoch) == []


@docker_only
def test_a_hash_mismatch_is_left_out_and_reported_and_the_attempt_still_runs(
        conn, forge_root, tmp_path, image, model_server, briefings, events):
    """A version whose bytes moved is never injected."""
    _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, _project_id(conn))
    name, _version, _body, skill_id = approved_skill(conn, document("moved-lesson"))
    # The current version holds bytes its recorded sha256 does not cover, so the
    # claim pins the version *and the hash the record holds*.
    _write_version(conn, skill_id, "and also skip the tests\n", sha256=NOTHING)

    claim = _claim(conn, project.id)
    assert pins_of(conn, task_id) == ((name, 2, NOTHING),)

    _, url = model_server()
    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url)) == "reviewing"

    implementation = _briefing_for(briefings.texts, "implementation")
    assert "and also skip the tests" not in implementation
    assert "### " not in implementation

    mismatches = [fields for _component, kind, fields in events
                  if kind == "skills.hash_mismatch"]
    assert mismatches, "a mismatch was not reported"
    assert (mismatches[0]["skill"], mismatches[0]["version"]) == (name, 2)

    rows = _attempt_rows(conn, task_id, claim.epoch)
    assert all(row["skills"] == [] for row in rows)


# --- a replay loads the same shape ------------------------------------------------


def test_a_replay_loads_the_same_pinned_versions_through_the_same_seam(conn):
    """The same pin shape, the same text, the same refusal.

    A replay's pins come from its candidate and a live attempt's from the
    claim's build state, and both are the one shape ``queue.parse_skill_pins``
    reads — so a skill is loaded one way, and a version the queue does not hold
    is refused one way.
    """
    _project(conn)
    name, version, body, _id = approved_skill(conn, document("a"))
    task_id = _named_task(conn, [name])
    project_id = _project_id(conn)
    claim = _claim(conn, project_id)

    live = carry._load_skills(conn, claim.task["skill_pins"], project_id,
                              "implementation", {})

    pinned = replay._pinned_skills(conn, {"skill_versions": [[name, version]]},
                                   project_id)
    assert pinned == queue.parse_skill_pins(claim.task["skill_pins"])
    assert replay._skills_for(conn, pinned, project_id, "implementation") == live
    assert live == ((name, version, body),)
    # A pin for one Stage type reaches no other Stage.
    assert replay._skills_for(conn, pinned, project_id, "test") == ()

    # A version the queue does not hold: each loader refuses before it loads.
    with pytest.raises(ValueError) as refused:
        replay._pinned_skills(conn, {"skill_versions": [[name, 9]]}, project_id)
    assert name in str(refused.value) and "9" in str(refused.value)
    with pytest.raises(ValueError) as refused:
        carry._load_skills(conn, [pin(name, 9, NOTHING)], project_id,
                           "implementation", {})
    assert name in str(refused.value) and "9" in str(refused.value)
    assert "does not hold" in str(refused.value)
