"""tests/test_skill_store.py — the skill store and the skill rule.

A skill proposal is untrusted model output and an approved skill becomes part
of a model's instructions, so the enforcement is built here before
any flow writes one: the tables live only in the queue, the functions decide
who may raise, propose and decide, every approved version is immutable with its
sha256 recorded, and the injected-size cap holds at approval.

**A proposal is only ever a row.** Nothing here writes proposal or skill text
to a file; the one file this suite writes is a ``tmp_path`` fixture that
``reserved_names(root)`` reads, which is a reserved skill, never a proposal.

``SET ROLE`` is transactional: a refused statement rolls the role back with its
transaction, so every refused call rolls back and the next call takes the role
again.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import db, history, skills  # noqa: E402


# --- seeding and roles ----------------------------------------------------------


def make_project(conn, slug) -> int:
    """One project row, committed, so a role can see it."""
    project = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project


def as_role(conn, role) -> None:
    conn.execute("SET ROLE " + role)


def call_as(conn, role, sql, params=()):
    """One statement as ``role``, committed; returns the one row it made."""
    as_role(conn, role)
    row = conn.execute(sql, params).fetchone()
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()
    return row


def refused_as(conn, role, sql, params=()) -> None:
    """A statement as ``role`` that the database must refuse.

    The rollback also reverts ``SET ROLE``, so the caller is the owner again.
    """
    as_role(conn, role)
    with pytest.raises(psycopg.Error):
        conn.execute(sql, params)
    conn.rollback()


def _refusal_of(conn, statement, params) -> str:
    """The message ``statement`` raised, as a caller searching it reads it."""
    with pytest.raises(psycopg.Error) as raised:
        conn.execute(statement, params)
    conn.rollback()
    return str(raised.value)


def raise_suggestion(conn, role, slug, signature, kind="retry_lesson") -> int:
    return call_as(
        conn, role,
        "SELECT tomsquad_raise_suggestion(%s, %s, %s, 'worker', 'project',"
        " '{\"attempts\": 3}'::jsonb, 'the raiser')",
        (slug, kind, signature),
    )[0]


def propose(conn, slug, name, stages, body, suggestion=None, observation=None) -> int:
    return call_as(
        conn, "tomsquad_planner",
        "SELECT tomsquad_propose_skill(%s, 'worker', %s, %s::text[], %s, %s, %s, 'planner')",
        (slug, name, stages, body, suggestion, observation),
    )[0]


def approve(conn, proposal, body=None, actor="tommy") -> int:
    return call_as(
        conn, "tomsquad_panel",
        "SELECT tomsquad_approve_skill(%s, %s, %s)",
        (proposal, body, actor),
    )[0]


def an_approved_skill(conn, slug, name, stages, body) -> int:
    """A proposal nobody cited a suggestion for, approved; the skill's id."""
    return approve(conn, propose(conn, slug, name, stages, body,
                                 observation="the planner's observation"))


# --- who may do what ------------------------------------


def test_the_planner_proposes_and_cannot_approve_reject_raise_or_write(conn):
    make_project(conn, "alpha")

    proposal = propose(conn, "alpha", "retry-lesson", ["implementation"],
                       "Run the gate before pushing.", observation="repeats seen")

    # The observation became a suggestion of kind planner, in the same
    # transaction, holding the observation as untrusted model text.
    kind, signature, state, evidence, audience, scope = conn.execute(
        "SELECT s.kind, s.signature, s.state, s.evidence, s.audience, s.scope"
        " FROM skill_proposals p JOIN skill_suggestions s ON s.id = p.suggestion_id"
        " WHERE p.id = %s", (proposal,),
    ).fetchone()
    assert (kind, signature, state, audience, scope) == (
        "planner", "alpha:planner:retry-lesson", "proposed", "worker", "project")
    assert evidence["observation"] == "repeats seen"
    assert evidence["label"] == "untrusted model text"

    # Only the panel's role may decide, and only the panel's or the builder's
    # may raise a suggestion.
    refused_as(conn, "tomsquad_planner", "SELECT tomsquad_approve_skill(%s, NULL, 'planner')", (proposal,))
    refused_as(conn, "tomsquad_planner", "SELECT tomsquad_reject_skill(%s, 'no', 'planner')", (proposal,))
    refused_as(conn, "tomsquad_planner", "SELECT tomsquad_dismiss_suggestion(1, 'no', 'planner')")
    refused_as(conn, "tomsquad_planner", "SELECT tomsquad_reopen('anything', 'planner')")
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_raise_suggestion('alpha', 'human', 's', 'worker', 'project', '{}'::jsonb, 'planner')")
    # No role writes a skill table directly.
    refused_as(conn, "tomsquad_planner",
               "INSERT INTO skill_proposals (audience, name, body) VALUES ('worker', 'x', 'y')")
    refused_as(conn, "tomsquad_planner",
               "INSERT INTO skills (audience, name) VALUES ('worker', 'x')")
    refused_as(conn, "tomsquad_planner", "UPDATE skill_suggestions SET state = 'dismissed'")

    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone()[0] == "pending"


def test_a_proposal_with_neither_a_suggestion_nor_an_observation_is_refused(conn):
    make_project(conn, "alpha")

    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'retry-lesson',"
               " ARRAY['implementation'], 'body', NULL, NULL, 'planner')")
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'retry-lesson',"
               " ARRAY['implementation'], 'body', NULL, '   ', 'planner')")

    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_suggestions").fetchone()[0] == 0


def test_the_builder_raises_a_suggestion_and_cannot_propose(conn):
    make_project(conn, "alpha")
    signature = "alpha:retry_lesson:red:boom"

    suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha", signature)
    assert conn.execute(
        "SELECT kind, signature, state, occurrences, raised_by, audience, scope"
        " FROM skill_suggestions WHERE id = %s", (suggestion,),
    ).fetchone() == ("retry_lesson", signature, "open", 1, "the raiser", "worker", "project")

    # The same signature gains occurrences instead of a second row.
    again = raise_suggestion(conn, "tomsquad_builder", "alpha", signature)
    assert again == suggestion
    assert conn.execute("SELECT occurrences FROM skill_suggestions WHERE id = %s",
                        (suggestion,)).fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM skill_suggestions").fetchone()[0] == 1

    refused_as(conn, "tomsquad_builder",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'x', ARRAY['test'],"
               " 'body', NULL, 'observation', 'builder')")
    refused_as(conn, "tomsquad_builder",
               "INSERT INTO skill_suggestions (kind, signature, audience, scope)"
               " VALUES ('human', 's', 'worker', 'project')")
    refused_as(conn, "tomsquad_builder", "SELECT tomsquad_approve_skill(1, NULL, 'builder')")


def test_the_panel_approves_only_through_the_function_and_the_version_is_hashed(conn):
    make_project(conn, "alpha")
    proposal = propose(conn, "alpha", "retry-lesson", ["implementation"],
                       "The proposal's own text.", observation="observation")

    skill = approve(conn, proposal)  # no body: the proposal's text is approved
    audience, name, current, active = conn.execute(
        "SELECT audience, name, current_version, active FROM skills WHERE id = %s",
        (skill,),
    ).fetchone()
    assert (audience, name, current, active) == ("worker", "retry-lesson", 1, True)

    body, digest = conn.execute(
        "SELECT body, sha256 FROM skill_versions WHERE skill_id = %s AND version = 1",
        (skill,),
    ).fetchone()
    assert body == "The proposal's own text."
    assert digest == hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert conn.execute("SELECT state, decided_by FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone() == ("approved", "tommy")
    assert conn.execute("SELECT skill_id FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone()[0] == skill

    refused_as(conn, "tomsquad_panel",
               "INSERT INTO skills (audience, name) VALUES ('worker', 'x')")
    refused_as(conn, "tomsquad_panel", "UPDATE skills SET active = false")
    refused_as(conn, "tomsquad_panel",
               "INSERT INTO skill_versions (skill_id, version, body, sha256)"
               " VALUES (%s, 2, 'x', 'y')", (skill,))
    refused_as(conn, "tomsquad_panel", "DELETE FROM skill_versions")


def test_the_stored_sha256_is_hashlibs_digest_of_the_humans_edit(conn):
    make_project(conn, "alpha")
    body = "A lesson the human edited before approving.\n"
    proposal = propose(conn, "alpha", "retry-lesson", ["implementation"],
                       "the model's draft", observation="observation")
    skill = approve(conn, proposal, body)

    assert conn.execute("SELECT body FROM skill_versions WHERE skill_id = %s", (skill,)).fetchone()[0] == body
    assert conn.execute("SELECT sha256 FROM skill_versions WHERE skill_id = %s",
                        (skill,)).fetchone()[0] == hashlib.sha256(body.encode("utf-8")).hexdigest()


# --- the functions' refusals ----------------------------------------------------


def test_a_bad_name_a_long_body_and_a_scoped_planner_skill_are_refused(conn):
    make_project(conn, "alpha")

    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'Not_Kebab', ARRAY['test'],"
               " 'body', NULL, 'observation', 'planner')")
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', %s, ARRAY['test'],"
               " 'body', NULL, 'observation', 'planner')", ("a" * 65,))
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'too-long-body', ARRAY['test'],"
               " %s, NULL, 'observation', 'planner')", ("b" * 16385,))
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'planner', 'plan-first', NULL,"
               " 'body', NULL, 'observation', 'planner')")
    # A 64-character kebab-case name and a 16384-byte body are inside the rules.
    assert propose(conn, "alpha", "a" * 64, ["test"], "b" * 16384,
                   observation="observation") > 0


def test_a_reject_dismiss_or_retire_without_a_reason_fails(conn):
    make_project(conn, "alpha")
    suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha", "sig-a")
    pending = propose(conn, "alpha", "retry-lesson", ["implementation"], "body",
                      suggestion=suggestion)
    skill = an_approved_skill(conn, "alpha", "other-skill", ["test"], "other body")

    refused_as(conn, "tomsquad_panel", "SELECT tomsquad_reject_skill(%s, NULL, 'tommy')", (pending,))
    refused_as(conn, "tomsquad_panel", "SELECT tomsquad_reject_skill(%s, '  ', 'tommy')", (pending,))
    refused_as(conn, "tomsquad_panel", "SELECT tomsquad_dismiss_suggestion(%s, NULL, 'tommy')", (suggestion,))
    refused_as(conn, "tomsquad_panel", "SELECT tomsquad_retire_skill(%s, NULL, 'tommy')", (skill,))

    # Nothing moved.
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (pending,)).fetchone()[0] == "pending"
    assert conn.execute("SELECT state FROM skill_suggestions WHERE id = %s",
                        (suggestion,)).fetchone()[0] == "proposed"
    assert conn.execute("SELECT active FROM skills WHERE id = %s", (skill,)).fetchone()[0] is True
    assert conn.execute("SELECT count(*) FROM skill_suppressions").fetchone()[0] == 0


def test_a_rejected_signature_and_name_are_refused_until_reopened(conn):
    make_project(conn, "alpha")
    signature = "alpha:retry_lesson:red:boom"
    suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha", signature)
    proposal = propose(conn, "alpha", "retry-lesson", ["implementation"], "body",
                       suggestion=suggestion)

    call_as(conn, "tomsquad_panel", "SELECT tomsquad_reject_skill(%s, 'not useful', 'tommy')",
            (proposal,))
    assert {row[0] for row in conn.execute("SELECT key FROM skill_suppressions")} == {
        signature, "name:project:retry-lesson"}
    assert conn.execute("SELECT state, reason, decided_by FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone() == ("rejected", "not useful", "tommy")

    refused_as(conn, "tomsquad_builder",
               "SELECT tomsquad_raise_suggestion('alpha', 'retry_lesson', %s, 'worker',"
               " 'project', '{}'::jsonb, 'builder')", (signature,))
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'retry-lesson',"
               " ARRAY['implementation'], 'other body', %s, NULL, 'planner')", (suggestion,))

    call_as(conn, "tomsquad_panel", "SELECT tomsquad_reopen(%s, 'tommy')", (signature,))
    call_as(conn, "tomsquad_panel", "SELECT tomsquad_reopen('name:project:retry-lesson', 'tommy')")
    assert conn.execute("SELECT count(*) FROM skill_suppressions").fetchone()[0] == 0

    # Both go through again. The reopened signature is a fresh, open suggestion
    # — only an *open* suggestion with a signature gains occurrences — and the
    # name is no longer suppressed.
    reopened = raise_suggestion(conn, "tomsquad_builder", "alpha", signature)
    assert conn.execute("SELECT state FROM skill_suggestions WHERE id = %s",
                        (reopened,)).fetchone()[0] == "open"
    assert propose(conn, "alpha", "retry-lesson", ["implementation"], "other body",
                   suggestion=reopened) > proposal


def test_a_missing_program_is_a_kind_of_suggestion_and_an_unknown_kind_is_not(conn):
    make_project(conn, "alpha")

    suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha",
                                  "alpha:missing_program:run:rg",
                                  kind="missing_program")
    assert conn.execute("SELECT kind, state FROM skill_suggestions WHERE id = %s",
                        (suggestion,)).fetchone() == ("missing_program", "open")

    refused_as(conn, "tomsquad_builder",
               "SELECT tomsquad_raise_suggestion('alpha', 'wish', 'alpha:wish:rg',"
               " 'worker', 'project', '{}'::jsonb, 'builder')")


def test_dismissing_a_missing_program_suppresses_its_signature_until_reopened(conn):
    make_project(conn, "alpha")
    signature = "alpha:missing_program:run:rg"
    suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha", signature,
                                  kind="missing_program")

    call_as(conn, "tomsquad_panel",
            "SELECT tomsquad_dismiss_suggestion(%s, 'we use grep', 'tommy')", (suggestion,))

    assert conn.execute("SELECT state, reason, decided_by FROM skill_suggestions"
                        " WHERE id = %s", (suggestion,)).fetchone() == (
        "dismissed", "we use grep", "tommy")
    assert conn.execute("SELECT reason, \"by\" FROM skill_suppressions WHERE key = %s",
                        (signature,)).fetchone() == ("we use grep", "tommy")
    refused_as(conn, "tomsquad_builder",
               "SELECT tomsquad_raise_suggestion('alpha', 'missing_program', %s,"
               " 'worker', 'project', '{}'::jsonb, 'builder')", (signature,))

    call_as(conn, "tomsquad_panel", "SELECT tomsquad_reopen(%s, 'tommy')", (signature,))
    again = raise_suggestion(conn, "tomsquad_builder", "alpha", signature,
                             kind="missing_program")
    assert again != suggestion


def test_dismissing_a_suggestion_of_another_kind_suppresses_nothing(conn):
    # A repeated failure the owner dismissed may be raised again later: the
    # panel says so, and only a missing program's dismissal suppresses.
    make_project(conn, "alpha")
    for kind in ("gate_repeat", "retry_lesson", "human"):
        signature = f"alpha:{kind}:red:boom"
        suggestion = raise_suggestion(conn, "tomsquad_builder", "alpha", signature,
                                      kind=kind)
        call_as(conn, "tomsquad_panel",
                "SELECT tomsquad_dismiss_suggestion(%s, 'not now', 'tommy')",
                (suggestion,))
        assert raise_suggestion(conn, "tomsquad_builder", "alpha", signature,
                                kind=kind) != suggestion
    assert conn.execute("SELECT count(*) FROM skill_suppressions").fetchone()[0] == 0


def test_twenty_open_suggestions_and_twenty_pending_proposals_are_the_caps(conn):
    """The caps: twenty of each, per project, counted over the queue's state."""
    make_project(conn, "alpha")
    make_project(conn, "beta")

    suggestions = [
        call_as(conn, "tomsquad_panel",
                "SELECT tomsquad_raise_suggestion('alpha', 'human', %s, 'worker',"
                " 'project', '{}'::jsonb, 'tommy')", (f"alpha:sig:{n}",))[0]
        for n in range(20)
    ]
    refused_as(conn, "tomsquad_panel",
               "SELECT tomsquad_raise_suggestion('alpha', 'human', 'alpha:sig:20', 'worker',"
               " 'project', '{}'::jsonb, 'tommy')")
    # The cap is the project's, not the queue's.
    assert call_as(conn, "tomsquad_panel",
                   "SELECT tomsquad_raise_suggestion('beta', 'human', 'beta:sig', 'worker',"
                   " 'project', '{}'::jsonb, 'tommy')")[0] > 0

    proposals = [
        propose(conn, "alpha", f"skill-{n}", ["test"], f"body {n}",
                suggestion=suggestions[n])
        for n in range(20)
    ]
    refused_as(conn, "tomsquad_planner",
               "SELECT tomsquad_propose_skill('alpha', 'worker', 'skill-21', ARRAY['test'],"
               " 'body', NULL, 'observation', 'planner')")
    assert propose(conn, "beta", "skill-b", ["test"], "body", suggestion=None,
                   observation="observation") > 0
    # The refusal names the number, so a reader is never told "no" without why.
    assert "twenty pending proposals" in _refusal_of(
        conn, "SELECT tomsquad_propose_skill(%s, 'worker', %s, %s::text[], %s,"
              " NULL, %s, 'planner')",
        ("alpha", "skill-21", ["test"], "body", "an observation"))

    assert conn.execute("SELECT count(*) FROM skill_proposals WHERE state = 'pending'"
                        " AND project_id = (SELECT id FROM projects WHERE slug = 'alpha')"
                        ).fetchone()[0] == 20
    assert len(proposals) == 20


def test_the_number_is_one_number_in_the_library_and_in_the_database(conn):
    """``agentctl/skills.py`` and ``0034_skill_caps.sql`` cannot drift.

    The library states two of them for a reader with no
    database, and the database holds its own copies — one per function that
    needs it. Both are read here and compared, so a change to one alone fails.
    """
    source = (db.MIGRATIONS_DIR / "0034_skill_caps.sql").read_text(encoding="utf-8")
    cap = re.search(r"v_cap constant bigint := (\d+)", source)
    assert cap and int(cap.group(1)) == skills.WORKER_SKILL_CAP_BYTES
    # One cap per function that reads it: the approval, and the three cap
    # checks — the raise, the Planner's proposal and the human's proposal.
    caps = re.findall(r"v_(?:cap) constant bigint := (\d+)", source)
    assert len(caps) == 4, caps
    assert caps[1:] == ["20", "20", "20"]
    assert skills.SUGGESTION_CAP == 20
    # ... and the database itself holds those two numbers, so a migration that
    # reset one to an older value is caught even if this file still reads 20.
    pending = conn.execute(
        "SELECT prosrc FROM pg_proc WHERE proname = 'tomsquad_propose_skill'"
        " AND pronamespace = 'public'::regnamespace").fetchone()[0]
    assert "v_pending >= v_cap" in pending


def test_a_worker_skill_past_the_cap_is_still_approved_and_reported(conn):
    """The approval no longer refuses: it warns, and the version is created.

    Past :data:`skills.WORKER_SKILL_CAP_BYTES` the approval raises a NOTICE
    naming each project and Stage it would push over the cap, and it stores the
    version exactly as it stores one that fits. The briefing's own
    seam still stops at the cap, which ``tests/test_skill_injection.py``
    proves.
    """
    make_project(conn, "alpha")
    make_project(conn, "beta")

    # A global worker skill of 16 KiB on `implementation` fits everywhere.
    an_approved_skill(conn, None, "global-one", ["implementation"], "g" * 16384)
    # Alpha's own 16384 bytes reach exactly 32768, counting the global skill —
    # and a skill body is at most that, so this is the largest project total
    # two approvals can make. (The cap is reached, not crossed: a *second*
    # approval in the same transaction would see this one too.)
    an_approved_skill(conn, "alpha", "alpha-one", ["implementation"], "a" * 16384)

    # One byte more crosses the cap, and it is approved all the same.
    over = propose(conn, "alpha", "alpha-two", ["implementation"], "z",
                   observation="observation")
    as_role(conn, "tomsquad_panel")
    # PostgreSQL puts a NOTICE's whole message in ``message_primary`` and, when
    # it has no ``DETAIL`` of its own, leaves ``message_detail`` empty; the
    # report is one line so that this one field carries all of it.
    notices = []

    def keep(diag) -> None:
        notices.append(diag.message_primary or "")

    conn.add_notice_handler(keep)
    try:
        skill = conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'tommy')",
                             (over,)).fetchone()[0]
    finally:
        conn.remove_notice_handler(keep)
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()

    assert skill > 0
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (over,)).fetchone()[0] == "approved"
    assert conn.execute(
        "SELECT octet_length(body) FROM skill_versions WHERE skill_id = %s"
        " AND version = 1", (skill,)).fetchone()[0] == 1
    warnings = [n for n in notices if n.startswith("skill_cap_exceeded")]
    assert warnings, notices
    detail = warnings[0]
    # The notice carries the numbers as fields and the sentence a human reads.
    assert detail.startswith("skill_cap_exceeded cap=32768 total=32769"
                             " stage=implementation project=alpha detail=")
    assert "over the 32768-byte cap; it is approved anyway" in detail
    assert "PROBE" not in detail
    # The report is the human's: the version the approval created is the one
    # that crossed the cap, and nothing was refused.
    assert conn.execute(
        "SELECT octet_length(body) FROM skill_versions WHERE skill_id = %s",
        (skill,)).fetchone()[0] == 1
    # ... and it is a row, which is what a reader that silences NOTICEs reads:
    # the sentence on its own, and the numbers as columns beside it.
    event = conn.execute(
        "SELECT payload->>'detail', payload->>'total', payload->>'stage'"
        " FROM events WHERE kind = 'skill_cap_warning'").fetchone()
    assert event[0] == detail.split(" detail=", 1)[1]
    assert (int(event[1]), event[2]) == (32769, "implementation")


def test_a_version_cannot_be_updated_or_deleted(conn):
    make_project(conn, "alpha")
    skill = an_approved_skill(conn, "alpha", "retry-lesson", ["implementation"], "body")

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE skill_versions SET body = 'other' WHERE skill_id = %s", (skill,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM skill_versions WHERE skill_id = %s", (skill,))
    conn.rollback()

    assert conn.execute("SELECT body FROM skill_versions WHERE skill_id = %s",
                        (skill,)).fetchone()[0] == "body"


def test_a_second_approval_adds_an_immutable_version_and_supersedes(conn):
    make_project(conn, "alpha")
    first = propose(conn, "alpha", "retry-lesson", ["implementation"], "first body",
                    observation="observation")
    second = propose(conn, "alpha", "retry-lesson", ["implementation"], "second body",
                     observation="observation")
    skill = approve(conn, second)
    # Approving one pending proposal for a name supersedes the other pending one.
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (first,)).fetchone()[0] == "superseded"
    assert conn.execute("SELECT body FROM skill_versions WHERE skill_id = %s AND version = 1",
                        (skill,)).fetchone()[0] == "second body"

    # A proposal for an existing name is an update: the same skill, the next
    # immutable version.
    third = propose(conn, "alpha", "retry-lesson", ["test"], "third body",
                    observation="observation")
    assert conn.execute("SELECT skill_id FROM skill_proposals WHERE id = %s",
                        (third,)).fetchone()[0] == skill
    assert approve(conn, third) == skill
    assert conn.execute("SELECT current_version FROM skills WHERE id = %s",
                        (skill,)).fetchone()[0] == 2
    assert conn.execute("SELECT body FROM skill_versions WHERE skill_id = %s AND version = 2",
                        (skill,)).fetchone()[0] == "third body"


def test_history_reads_the_skills_column_the_migration_adds(conn):
    """The attempts table's new column is read, not faked."""
    project = make_project(conn, "alpha")
    task = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state, claim_epoch)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', 'building', 1) RETURNING id",
        (project,),
    ).fetchone()[0]
    stage = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, 1, 'implementation')"
        " RETURNING id", (task,),
    ).fetchone()[0]
    worker = conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
        " VALUES (%s, 1, 'implementer', '{}') RETURNING id", (stage,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id, attempt_no, outcome, skills)"
        " VALUES (%s, 1, %s, %s, 1, 'pass', %s::jsonb)",
        (task, stage, worker, '[{"skill": 7, "version": 2}]'),
    )
    conn.commit()

    rows = history.timeline(conn, task)
    assert rows[0]["attempts"][0]["skills"] == [{"skill": 7, "version": 2}]


# --- the validator, in Python ("The skill rule") ---------------------------------


WORKER_SKILL = (
    "---\n"
    "name: retry-lesson\n"
    "description: Run the gate before pushing.\n"
    "stages:\n"
    "  - implementation\n"
    "---\n"
    "Run the gate before you push.\n"
)

PLANNER_SKILL = (
    "---\n"
    "name: plan-first\n"
    "description: Plan before acting.\n"
    "whenToUse: When a session starts.\n"
    "---\n"
    "Write the plan down first.\n"
)


def test_validate_accepts_a_clean_worker_and_a_clean_planner_skill():
    worker = skills.validate(WORKER_SKILL, audience="worker",
                             reserved=set(), existing=set(), secrets=[])
    assert worker["name"] == "retry-lesson"
    assert worker["description"] == "Run the gate before pushing."
    assert worker["stages"] == ["implementation"]
    assert worker["body"] == "Run the gate before you push.\n"
    assert worker["sha256"] == hashlib.sha256(WORKER_SKILL.encode("utf-8")).hexdigest()
    assert worker["bytes"] == len(WORKER_SKILL.encode("utf-8"))

    planner = skills.validate(PLANNER_SKILL, audience="planner",
                              reserved=set(), existing=set(), secrets=[])
    assert planner["name"] == "plan-first"
    assert planner["whenToUse"] == "When a session starts."
    assert planner["body"] == "Write the plan down first.\n"
    assert not planner.get("stages")


def skill_text(body="---\nname: retry-lesson\ndescription: d\nstages: [test]\n---\nBody.\n"):
    return body


@pytest.mark.parametrize(
    "text, audience, kwargs, needle",
    [
        (skill_text("---\nname: retry-lesson\ndescription: d\nstages: [test]\nextra: 1\n---\nB\n"),
         "worker", {}, "extra"),
        (skill_text("---\nname: retry-lesson\nstages: [test]\n---\nB\n"),
         "worker", {}, "description"),
        (skill_text("---\ndescription: d\nstages: [test]\n---\nB\n"),
         "worker", {}, "name"),
        (skill_text("---\nname: Retry_Lesson\ndescription: d\nstages: [test]\n---\nB\n"),
         "worker", {}, "kebab"),
        (skill_text("---\nname: " + "a" * 65 + "\ndescription: d\nstages: [test]\n---\nB\n"),
         "worker", {}, "64"),
        (skill_text("---\nname: retry-lesson\ndescription: d\nstages: []\n---\nB\n"),
         "worker", {}, "stages"),
        (skill_text("---\nname: retry-lesson\ndescription: d\nstages: [deployment]\n---\nB\n"),
         "worker", {}, "deployment"),
        (skill_text("---\nname: retry-lesson\ndescription: d\n---\nB\n"),
         "worker", {}, "stages"),
        (skill_text("---\nname: plan-first\ndescription: d\nstages: [test]\n---\nB\n"),
         "planner", {}, "stages"),
        (skill_text(), "worker", {"reserved": {"retry-lesson"}}, "reserved"),
        (skill_text(), "worker", {"existing": {"retry-lesson"}}, "exists"),
        (skill_text("---\nname: retry-lesson\ndescription: d\nstages: [test]\n---\n"
                    "Use Authorization: Bearer abc123 here.\n"),
         "worker", {}, "credential"),
        (skill_text("---\nname: retry-lesson\ndescription: d\nstages: [test]\n---\n"
                    "The value hunter2-secret is never written down.\n"),
         "worker", {"secrets": ["hunter2-secret"]}, "secret"),
        ("no front matter at all\n", "worker", {}, "name"),
        ("---\nname: [unclosed\n---\nB\n", "worker", {}, "front matter"),
    ],
)
def test_validate_refuses_each_rule(text, audience, kwargs, needle):
    arguments = {"reserved": set(), "existing": set(), "secrets": []}
    arguments.update(kwargs)
    with pytest.raises(skills.SkillError) as failure:
        skills.validate(text, audience=audience, **arguments)
    assert needle in str(failure.value)


def test_validate_refuses_an_unknown_audience():
    with pytest.raises(skills.SkillError):
        skills.validate(WORKER_SKILL, audience="everyone",
                        reserved=set(), existing=set(), secrets=[])


def test_reserved_names_reads_every_skill_under_root(tmp_path):
    root = tmp_path / "skills"
    (root / "adr-discipline").mkdir(parents=True)
    (root / "adr-discipline" / "SKILL.md").write_text(
        "---\nname: adr-discipline\ndescription: d\n---\nBody.\n", encoding="utf-8")
    (root / "loose.md").write_text("---\nname: loose-skill\ndescription: d\n---\nBody.\n",
                                   encoding="utf-8")
    (root / "junk").mkdir()
    (root / "junk" / "SKILL.md").write_text("no front matter", encoding="utf-8")

    assert skills.reserved_names(root) == {"adr-discipline", "loose-skill"}
    assert skills.reserved_names(tmp_path / "missing") == set()


def test_sha256_is_hashlibs_hex_digest_of_the_utf8_bytes():
    assert skills.sha256("héllo\n") == hashlib.sha256("héllo\n".encode("utf-8")).hexdigest()


def test_parse_splits_front_matter_from_the_body():
    front, body = skills.parse(WORKER_SKILL)
    assert front["name"] == "retry-lesson"
    assert body == "Run the gate before you push.\n"
    assert skills.parse("just a body\n") == ({}, "just a body\n")
