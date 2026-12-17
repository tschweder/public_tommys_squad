"""tests/test_queue_migrations.py — the queue schema.

Runs against the session-scoped ``fresh_db`` fixture (a fresh, migrated
database) with per-test truncation. Skipped when the database is not
reachable (the check service provides it).
"""

import re
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import queue  # noqa: E402
from agentctl import db  # noqa: E402

EXPECTED_TABLES = {
    "schema_migrations",
    "projects",
    "proof_requests",
    "tasks",
    # One row per approval of a Task's specification: the version, its hash
    # and the specification whole. Insert-only.
    "task_specs",
    "task_stages",
    "task_workers",
    "task_dependencies",
    "attempts",
    "frozen_files",
    "events",
    "projection_state",
    "builder_control",
    "builder_status",
    # The skill store: suggestions, skills, proposals, immutable versions
    # and suppressions exist only as rows in this queue.
    "skill_suggestions",
    "skills",
    "skill_proposals",
    "skill_versions",
    "skill_suppressions",
    # Documentation units: one row per unit of an opted-in project's
    # docs directory. The stamp itself lives in the unit's front
    # matter; this table caches the verdict the panel lists.
    "doc_units",
    # Docs Tasks: the units one names, with the globs each covers.
    # The unit files themselves live in the Target Project.
    "task_doc_units",
    # Stocktake: one row per recorded keep/revise/retire/merge verdict,
    # written only through the panel's function and acting on nothing.
    "skill_stocktake",
    # Replay corpus and candidate registry: cases read out
    # of finished code Tasks, sets the human curates, candidates addressed by
    # their sha256 and the runs' recorded verdicts. All append-only but the
    # sets. Beside them, the active-baseline pointer (one mutable row) and the
    # append-only audit of every promotion.
    "replay_cases",
    "replay_sets",
    "replay_candidates",
    "replay_runs",
    "replay_baseline",
    "replay_promotions",
    # Endpoint probes: one row per request from the panel for the builder
    # to send one tool request through a profile's Endpoint Settings before they
    # are saved.
    "endpoint_probes",
    # Planner restarts: one row per human's confirmed "Restart Planner",
    # which the builder answered by restarting its own project's harness.
    "planner_restarts",
    # Architecture Snapshots: one insert-only row per claimed Task
    # execution of an opted-in project, recording what its starting commit's
    # Structurizr DSL workspace held. A snapshot decides nothing.
    "architecture_snapshots",
    # Code-Graph Snapshots: one insert-only row per claim of a Task
    # execution, recording the starting commit's computed code graph, its
    # status and its counts. A snapshot decides nothing.
    "code_graph_snapshots",
    # Settings Proposals: one row per change to a project's settings an
    # agent asked for, inert until the human's own function decides it; an
    # approval is the panel's write to the project file.
    "setting_proposals",
    # Lessons: one insert-only row per lesson the public-source pass
    # draws from the Queue's own facts, at no token cost, with a stable
    # signature and its evidence. A lesson decides nothing.
    "lessons",
    # Pass records: one insert-only row per (pass, case, Task) the
    # public-source pass observed, holding the grade and the head SHA when the
    # pass computed them, so the detector reads the Queue's own facts and never
    # an evidence file.
    "pass_records",
    # Board Messages: the insert-only, bounded exchange between an
    # External Client and the Planner, read forward from the last id either
    # side saw, with no read flag and no UPDATE for anyone.
    "board_messages",
    # Project Outlines: one insert-only row per rendered default-branch
    # head, the Planner's own view of a Target Project's structure with no file
    # body.
    "project_outlines",
    # Decision Records: one insert-only row per default-branch head of an
    # opted-in project, holding the text of the one file its decisions are
    # entered in and what the link check found — how the Planner, which holds no
    # repository, is given what every Worker reads in its briefing.
    "decision_records",
    "decision_proposals",
    # Starter pull requests: one row per project created with documentation
    # and an Architecture Model, inserted by the owner's create and answered by
    # the builder — the pull request it opened, the state the forge gives it,
    # and whether the last default-branch head read holds its files.
    "starter_pulls",
    # Stop requests: one row per request of the human to end a running Task
    # Execution, granted or refused — the audit — bound to the claim epoch;
    # the builder marks the one it honoured and changes nothing else.
    "stop_requests",
    # Planner reads: one row per file the Planner asked to see, inserted
    # by the Planner's role and answered by the builder from a clean export of
    # the commit the row names — capped, screened and never a Task's checkout.
    "planner_reads",
    # Acceptance Probes: one row per proposed Acceptance Command the
    # Planner asks the builder to try in a fresh Sandbox through the gate's own
    # runner, filled with the exit code, whether a JUnit report was written, its
    # counts and the output's tail. A probe decides nothing and no gate reads it.
    "acceptance_probes",
    # Planner session store: one row per Planner session, and one
    # insert-only row per event inside it — every user message, assistant
    # message, tool call, tool result, question, answer, notice, compaction and
    # attachment — ordered by seq and never rewritten. The Planner's role
    # inserts and reads both tables directly; no role ever deletes a row.
    "planner_sessions",
    "planner_events",
    # Durable effects: one row per side effect a state write intends,
    # written in that write's own transaction and performed after its commit by
    # the builder's pump. A row is a work list, not a Task state.
    "effects",
    # Agent Messages: one typed row of traffic a Task produced — a
    # report, a note, a hand-back, an attention request, an answer. Insert-only
    # and read forward from the last id like a Board Message; deduped on
    # (source_kind, source_sha); owned by exactly one Task. A record, never a
    # conversation, and never an instruction.
    "agent_messages",
    # Release manifests: one append-only row per release, naming the git
    # revision, every service's image digest, the schema version the code expects
    # and one hash of the configuration it was built against. The owner inserts,
    # the panel reads, and nothing updates or deletes.
    "release_manifests",
    # Rollbacks: one insert-only row per restoration, naming the manifest
    # restored and the one moved away from, so the release history reads as a
    # sequence rather than a series of islands. `release_manifests` takes no
    # UPDATE, so the step is its own fact.
    "release_rollbacks",
    # Smoke state: one insert-only row per fact the release's own Task was
    # seen to do — skipped, progressing, deployed, degraded or timeout — read
    # forward. A manifest with no row reads `not smoked`, never `deployed`.
    "release_smoke",
    # Rollback requests: the panel asks for a rollback through the queue
    # and the builder answers it — shaped exactly like 0013's endpoint probes,
    # with its own doorbell trigger. A request is evidence from the moment it is
    # filed, so neither role may DELETE or TRUNCATE.
    "release_rollback_requests",
    # Worker bundles: a proposal's own fields plus the skills it would
    # carry, inert until a human approves it. The Planner files and reads; the
    # panel reads; no role updates or deletes, because a decision is a function's
    # and a decided row is evidence.
    "worker_proposals",
    # Retirements: one insert-only row per human act — retire or
    # un-retire — with its reason, actor and time. The panel and the Planner
    # read; no role inserts, updates or deletes, because the two functions are
    # the only door and the history is a sequence.
    "worker_retirements",
    # Deprecations: one insert-only row per human act — deprecate or
    # un-deprecate — with its reason, actor and time. It is the retirements' shape and
    # deliberately not its table: a deprecation is the softer act, and the two
    # histories never fold into one another. The panel and the Planner read; no
    # role inserts, updates or deletes, because the two functions are the only
    # door and the history is a sequence.
    "worker_deprecations",
    # Health claims: one row per first-party service name, claimed once
    # under a 30 s lease and renewed by a beat. The four claiming roles read and
    # write their own row; a state outside the closed four is refused by the
    # CHECK.
    "health_claims",
    # Release basis: one insert-only row per released Task — the
    # surface the function was called from, the time of that release, the
    # plan's sha256, its snapshot and two id columns that stay empty because
    # no write path supplies one. The release function is the only writer.
    "task_releases",
}


def public_tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
    ).fetchall()
    return {row[0] for row in rows}


def test_migrate_is_idempotent(conn):
    assert db.migrate(conn) == []


def test_public_tables_are_exactly_the_expected_tables(conn):
    # No count in the name: every migration that adds a table would make it
    # wrong again (it said "forty_seven" long after there were more).
    assert public_tables(conn) == EXPECTED_TABLES


def test_workable_tasks_view_exists(conn):
    row = conn.execute("SELECT to_regclass('public.workable_tasks')").fetchone()
    assert row[0] is not None


def make_project(conn, slug="alpha") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]


def make_task(conn, project_id, title="a task", state="parked") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'acceptance', 'tommy', %s) RETURNING id",
        (project_id, title, state),
    ).fetchone()[0]


def test_task_state_is_constrained(conn):
    project_id = make_project(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
            " VALUES (%s, 'x', 'acceptance', 'tommy', 'nonsense')",
            (project_id,),
        )


def test_blocked_task_is_not_workable_until_its_blocker_is_done(conn):
    project_id = make_project(conn, slug="beta")
    blocker = make_task(conn, project_id, title="blocker", state="parked")
    blocked = make_task(conn, project_id, title="blocked", state="parked")
    conn.execute(
        "INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
        (blocker, blocked),
    )
    conn.commit()
    # Release both through the human function (its guard is live).
    queue.approve(conn, blocker, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (blocker,))
    queue.approve(conn, blocked, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (blocked,))
    conn.commit()

    workable_ids = [
        row[0]
        for row in conn.execute("SELECT id FROM workable_tasks WHERE project_id = %s", (project_id,))
    ]
    assert blocked not in workable_ids

    # Move the blocker to done through the builder's only legal path.
    conn.execute("SET ROLE tomsquad_builder")
    conn.execute(
        "UPDATE tasks SET state = 'claimed', claimed_by = 'b1', claim_epoch = 1 WHERE id = %s",
        (blocker,),
    )
    conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s", (blocker,))
    conn.execute("UPDATE tasks SET state = 'reviewing' WHERE id = %s", (blocker,))
    conn.execute("UPDATE tasks SET state = 'done' WHERE id = %s", (blocker,))
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()

    workable_ids = [
        row[0]
        for row in conn.execute("SELECT id FROM workable_tasks WHERE project_id = %s", (project_id,))
    ]
    assert blocked in workable_ids


def test_schema_version_matches_expected(conn):
    assert db.schema_version(conn) == db.EXPECTED_SCHEMA_VERSION


def test_require_schema_raises_on_mismatch(conn, monkeypatch):
    monkeypatch.setattr(db, "EXPECTED_SCHEMA_VERSION", db.EXPECTED_SCHEMA_VERSION + 1)
    with pytest.raises(db.SchemaMismatch):
        db.require_schema(conn)


def test_migration_order_is_numeric():
    assert db.sort_migrations(["0010_a.sql", "0002_b.sql"]) == ["0002_b.sql", "0010_a.sql"]
    assert db.sort_migrations(["0002_b.sql", "0010_a.sql"]) == ["0002_b.sql", "0010_a.sql"]

# --- The attempt row pins the instructions it ran under --------------------------

ATTEMPT_HASH_COLUMNS = ("prompt_sha256", "profile_sha256", "tool_contract_sha256")


def test_the_attempt_hash_columns_are_added_nullable_and_with_no_default():
    """A row written before the migration keeps NULL: it recorded no such fact."""
    text = (db.MIGRATIONS_DIR / "0031_attempt_instructions.sql").read_text(
        encoding="utf-8")
    statements = "\n".join(line for line in text.splitlines()
                           if not line.lstrip().startswith("--"))
    assert "ALTER TABLE attempts" in statements
    for column in ATTEMPT_HASH_COLUMNS:
        match = re.search(rf"ADD COLUMN\s+{column}\s+(\w+)([^,\n;]*)", statements)
        assert match, f"0031 does not add {column}"
        kind, rest = match.group(1).lower(), match.group(2).lower()
        assert kind == "text"
        assert "not null" not in rest and "default" not in rest, (
            f"{column} must stay nullable with no default")


def test_jsonb_is_the_drivers_own_wrapper_around_the_value():
    """A module that may not import the driver binds a ``jsonb``
    column through ``db.jsonb`` — the driver's wrapper, nothing of its own."""
    from psycopg.types.json import Jsonb

    value = {"elements": 3, "calls": 0}
    wrapped = db.jsonb(value)
    assert type(wrapped) is Jsonb
    assert wrapped.obj is value


def test_jsonb_binds_a_value_the_database_reads_back_as_jsonb(conn):
    value = {"elements": 3, "names": ["a", "b"], "nothing": None}
    kind, back = conn.execute(
        "SELECT pg_typeof(%s), %s", (db.jsonb(value), db.jsonb(value))).fetchone()
    assert kind == "jsonb"
    assert back == value
