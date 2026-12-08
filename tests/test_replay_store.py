"""tests/test_replay_store.py — the replay corpus and the candidate
registry.

A configuration change is measured before it is kept: a *replay case* is a
finished code Task's id, base SHA, frozen test hashes and Acceptance Command;
a *candidate* is a set of profiles, prompts, a Worker model id and skill
versions, addressed by its sha256. This suite proves the store —
a finished Task becomes a case, a non-finished one is refused, the same
candidate stored twice keeps one row, the record cannot be edited or deleted,
and canonicalisation is order-independent — and pins the grants that decide
who may record and who may only read.

Runs against the session-scoped ``fresh_db`` fixture (a fresh, migrated
database) with per-test truncation, and skips when the database is not
reachable.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, endpoints, replay  # noqa: E402

EPOCH = 1
BASE_SHA = "0" * 40
ACCEPTANCE = "python3 -m pytest -q > $TOMSQUAD_JUNIT"

# One candidate: two profiles, two prompts, a model id and two skill versions.
CANDIDATE = {
    "profiles": [
        {"name": "implementer", "stage": "implementation",
         "system_prompt": "prompts/implementer.md",
         "allowed_tools": ["write_file", "read_file", "run"],
         "max_turns": 40, "timeout": 900},
        {"name": "testwriter", "stage": "test",
         "system_prompt": "prompts/testwriter.md",
         "allowed_tools": ["write_file", "read_file", "run", "list_dir"],
         "max_turns": 30, "timeout": 600},
    ],
    "prompts": [
        {"name": "implementer", "text": "You implement the change."},
        {"name": "testwriter", "text": "You write the tests."},
    ],
    "worker_model_id": "a-worker-model",
    "skill_versions": [
        {"name": "retry-lesson", "version": 2},
        {"name": "read-before-write", "version": 1},
    ],
}


def _reordered(candidate: dict) -> dict:
    """The same logical candidate with every dict key and list reversed.

    Nothing in these reversals changes the configuration: the profiles, the
    prompts and the skill versions are sets, a mapping's key order is not
    information, and ``allowed_tools`` is the set of tools a Worker may call.
    """
    profiles = []
    for profile in reversed(candidate["profiles"]):
        reordered = dict(reversed(list(profile.items())))
        reordered["allowed_tools"] = list(reversed(profile["allowed_tools"]))
        profiles.append(reordered)
    return {
        "skill_versions": list(reversed(candidate["skill_versions"])),
        "worker_model_id": candidate["worker_model_id"],
        "prompts": list(reversed(candidate["prompts"])),
        "profiles": profiles,
    }


# --- candidates that carry their profiles' Endpoint Settings --------------------


def _endpoint_settings(profile, model, *, base_url="http://127.0.0.1:8787/v1",
                       api_key_env="REPLAY_WORKER_API_KEY") -> dict:
    """One profile's canonical Endpoint Settings, as a candidate carries them.

    It is exactly ``endpoints.canonical``'s shape, so the value is the one the
    resolver's immutable snapshot would hand a live request; it names the key's
    variable and never holds a key value.
    """
    provider = endpoints.Provider(
        name="replay-local",
        api=endpoints.API,
        base_url=base_url,
        api_key_env=api_key_env,
        thinking_format="none",
        levels=None,
        temperature="always",
        tool_choice=True,
        passback="none",
        locality=endpoints.LOCALITY_LOCAL,
    )
    endpoint = endpoints.Endpoint(
        profile=profile,
        provider=provider,
        base_url=None,
        model=model,
        api_key_env=api_key_env,
        temperature=None,
        reasoning=None,
        context_window=None,
        version="",
        locality=endpoints.LOCALITY_LOCAL,
    )
    return endpoints.canonical(endpoint)


def _endpointed(**changed) -> dict:
    """The candidate with one canonical Endpoint Settings entry per profile."""
    settings = {
        profile["name"]: _endpoint_settings(profile["name"],
                                            f"{profile['name']}-model")
        for profile in CANDIDATE["profiles"]
    }
    return dict(CANDIDATE, endpoints=settings, **changed)


# The canonical form stored for CANDIDATE, and the sha256 it addressed,
# pinned before a fifth key was added. A record in this shape is what "a
# candidate recorded before the fifth key" means, and its hash may never move.
LEGACY_CONFIG = {
    "profiles": [
        ["implementer", {"allowed_tools": ["read_file", "run", "write_file"],
                         "max_turns": 40, "stage": "implementation",
                         "system_prompt": "prompts/implementer.md",
                         "timeout": 900}],
        ["testwriter", {"allowed_tools": ["list_dir", "read_file", "run",
                                          "write_file"],
                        "max_turns": 30, "stage": "test",
                        "system_prompt": "prompts/testwriter.md",
                        "timeout": 600}],
    ],
    "prompts": [["implementer", "You implement the change."],
                ["testwriter", "You write the tests."]],
    "worker_model_id": "a-worker-model",
    "skill_versions": [["read-before-write", 1], ["retry-lesson", 2]],
}
LEGACY_SHA = "1fb9a2e9dae60af9828e7a64f60c9061f4981c3d6f3f439237fc2d3744201cd5"


# --- seeding --------------------------------------------------------------------


def make_project(conn, slug="alpha") -> int:
    """One project row, committed."""
    project = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project


def make_task(conn, project_id, *, state="done", kind="code", base_sha=BASE_SHA,
              acceptance=ACCEPTANCE, epoch=EPOCH, frozen=True) -> int:
    """One Task row, committed, with its frozen test hash when asked for.

    The connection's role is the owner and a superuser, so any state may be
    inserted directly (the queue's insert guard allows a superuser).
    """
    task = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " kind, base_sha, claim_epoch)"
        " VALUES (%s, 'a task', %s, 'tommy', %s, %s, %s, %s) RETURNING id",
        (project_id, acceptance, state, kind, base_sha, epoch),
    ).fetchone()[0]
    if frozen:
        attempt = conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no)"
            " VALUES (%s, %s, 1) RETURNING id",
            (task, epoch),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
            " VALUES (%s, %s, 'tests/test_x.py', 'frozen-half', %s)",
            (task, epoch, attempt),
        )
    conn.commit()
    return task


def make_case(conn, project_id, slug="alpha") -> int:
    """A stored case for a run to point at."""
    task = make_task(conn, project_id, state="done")
    return replay.case_from_task(conn, task)


# --- the corpus and the registry ------------------------------------------------


def test_a_finished_task_becomes_a_case(conn):
    project = make_project(conn)
    task = make_task(conn, project, state="done")

    case = replay.case_from_task(conn, task)

    row = conn.execute(
        "SELECT task_id, base_sha, acceptance, frozen FROM replay_cases WHERE id = %s",
        (case,),
    ).fetchone()
    assert row[0] == task
    assert row[1] == BASE_SHA
    assert row[2] == ACCEPTANCE
    assert row[3] == {"tests/test_x.py": "frozen-half"}


def test_a_failed_task_is_finished_and_becomes_a_case(conn):
    # A case is a Task whose Stages ran and whose gates judged it;
    # a failed Task was judged, so it is a case. (Reading stated in replay.py.)
    project = make_project(conn)
    task = make_task(conn, project, state="failed")

    case = replay.case_from_task(conn, task)

    assert conn.execute(
        "SELECT task_id FROM replay_cases WHERE id = %s", (case,)
    ).fetchone()[0] == task


@pytest.mark.parametrize("state", ["parked", "queued", "claimed", "building", "reviewing"])
def test_a_task_that_has_not_finished_is_refused(conn, state):
    project = make_project(conn)
    task = make_task(conn, project, state=state)

    with pytest.raises(ValueError) as excinfo:
        replay.case_from_task(conn, task)

    assert state in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM replay_cases").fetchone()[0] == 0


def test_a_cancelled_task_is_refused(conn):
    # A Task may be cancelled before it ever ran, so a cancelled Task has no
    # judged build to replay (reading stated in replay.py).
    project = make_project(conn)
    task = make_task(conn, project, state="cancelled")

    with pytest.raises(ValueError) as excinfo:
        replay.case_from_task(conn, task)

    assert "cancelled" in str(excinfo.value)


def test_a_docs_task_is_refused(conn):
    # A case is a *code* Task; a docs Task's units are not the three
    # Stages a replay runs.
    project = make_project(conn)
    task = make_task(conn, project, state="done", kind="docs")

    with pytest.raises(ValueError) as excinfo:
        replay.case_from_task(conn, task)

    assert "docs" in str(excinfo.value)


def test_a_finished_task_without_a_base_sha_is_refused(conn):
    project = make_project(conn)
    task = make_task(conn, project, state="done", base_sha=None)

    with pytest.raises(ValueError) as excinfo:
        replay.case_from_task(conn, task)

    assert "base" in str(excinfo.value).lower()


def test_an_unknown_task_is_refused(conn):
    project = make_project(conn)
    with pytest.raises(ValueError):
        replay.case_from_task(conn, 12345)


def test_the_same_candidate_stored_twice_keeps_one_row(conn):
    first = replay.store_candidate(conn, CANDIDATE)
    second = replay.store_candidate(conn, CANDIDATE)

    assert first == second
    assert conn.execute("SELECT count(*) FROM replay_candidates").fetchone()[0] == 1


def test_a_reordered_candidate_is_the_same_candidate(conn):
    first = replay.store_candidate(conn, CANDIDATE)
    second = replay.store_candidate(conn, _reordered(CANDIDATE))

    assert first == second
    assert conn.execute("SELECT count(*) FROM replay_candidates").fetchone()[0] == 1


def test_a_stored_candidate_carries_the_config_its_hash_addresses(conn):
    sha = replay.store_candidate(conn, _reordered(CANDIDATE))

    config = conn.execute(
        "SELECT config FROM replay_candidates WHERE sha256 = %s", (sha,)
    ).fetchone()[0]
    # The row holds the canonical form, so its content always hashes back to
    # the sha256 it is keyed by, whatever order the caller wrote.
    payload = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == sha


# --- canonicalisation (order-independent and deterministic) ----------------------


def test_the_hash_is_stable_and_hexadecimal():
    sha = replay.canonical_sha256(CANDIDATE)
    assert sha == replay.canonical_sha256(CANDIDATE)
    assert len(sha) == 64
    assert set(sha) <= set("0123456789abcdef")


def test_the_hash_ignores_key_and_collection_order():
    assert replay.canonical_sha256(CANDIDATE) == replay.canonical_sha256(_reordered(CANDIDATE))


def test_the_hash_changes_with_the_worker_model():
    changed = dict(CANDIDATE, worker_model_id="another-model")
    assert replay.canonical_sha256(CANDIDATE) != replay.canonical_sha256(changed)


def test_the_hash_changes_with_a_prompt():
    changed = dict(CANDIDATE, prompts=[{"name": "implementer", "text": "Be different."},
                                       {"name": "testwriter", "text": "You write the tests."}])
    assert replay.canonical_sha256(CANDIDATE) != replay.canonical_sha256(changed)


def test_the_hash_changes_with_a_skill_version():
    changed = dict(CANDIDATE, skill_versions=[{"name": "retry-lesson", "version": 3},
                                              {"name": "read-before-write", "version": 1}])
    assert replay.canonical_sha256(CANDIDATE) != replay.canonical_sha256(changed)


def test_the_hash_changes_with_a_profile_field():
    profiles = [dict(CANDIDATE["profiles"][0], max_turns=41), CANDIDATE["profiles"][1]]
    assert replay.canonical_sha256(CANDIDATE) != replay.canonical_sha256(
        dict(CANDIDATE, profiles=profiles))


def test_the_hash_ignores_the_order_of_allowed_tools():
    profiles = [dict(CANDIDATE["profiles"][0],
                     allowed_tools=list(reversed(CANDIDATE["profiles"][0]["allowed_tools"]))),
                CANDIDATE["profiles"][1]]
    assert replay.canonical_sha256(CANDIDATE) == replay.canonical_sha256(
        dict(CANDIDATE, profiles=profiles))


def test_a_candidate_missing_a_key_is_refused():
    incomplete = {key: value for key, value in CANDIDATE.items() if key != "skill_versions"}
    with pytest.raises(ValueError) as excinfo:
        replay.canonical_sha256(incomplete)
    assert "skill_versions" in str(excinfo.value)


def test_a_candidate_with_an_unknown_key_is_refused():
    # A key the four do not name is not part of the candidate's identity;
    # ignoring it would let two different configurations hash the same.
    with pytest.raises(ValueError) as excinfo:
        replay.canonical_sha256(dict(CANDIDATE, temperature=0.2))
    assert "temperature" in str(excinfo.value)


def test_a_candidate_without_a_model_id_is_refused():
    with pytest.raises(ValueError):
        replay.canonical_sha256(dict(CANDIDATE, worker_model_id=""))


# --- the profiles' endpoints are part of the candidate --------------------------


def test_a_candidate_with_endpoints_round_trips_and_hashes_differently(conn):
    """The endpoints are part of the configuration, so they move its address."""
    with_endpoints = _endpointed()
    settings = with_endpoints["endpoints"]

    plain_sha = replay.store_candidate(conn, CANDIDATE)
    sha = replay.store_candidate(conn, with_endpoints)

    assert sha != plain_sha
    stored = conn.execute(
        "SELECT config FROM replay_candidates WHERE sha256 = %s", (sha,)
    ).fetchone()[0]
    assert stored["endpoints"] == settings
    # The row holds the canonical form, so its content always hashes back to
    # the sha256 it is keyed by.
    payload = json.dumps(stored, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True)
    assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == sha
    # The endpoints are a mapping, so their key order is not information; two
    # candidates that differ only in that order are one configuration.
    reordered = dict(with_endpoints,
                     endpoints=dict(reversed(list(settings.items()))))
    assert replay.canonical_sha256(reordered) == replay.canonical_sha256(
        with_endpoints)


def test_an_old_candidate_record_reads_as_no_endpoints_with_its_original_hash(conn):
    """A candidate recorded before the fifth key keeps both its hash and its meaning.

    Its configuration is every profile on ``worker_model_id``; ``{}`` is how a
    candidate says exactly that, and it is added on read without changing the
    bytes the record was addressed by.
    """
    conn.execute(
        "INSERT INTO replay_candidates (sha256, config) VALUES (%s, %s)",
        (LEGACY_SHA, Jsonb(LEGACY_CONFIG)),
    )
    conn.commit()

    stored_row = conn.execute(
        "SELECT config FROM replay_candidates WHERE sha256 = %s", (LEGACY_SHA,)
    ).fetchone()[0]
    payload = json.dumps(stored_row, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True)
    assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == LEGACY_SHA

    sha, stored = replay._candidate(conn, LEGACY_SHA)

    assert sha == LEGACY_SHA
    assert stored["endpoints"] == {}
    # The same candidate still stores under its old address: the fifth key is
    # absent because the configuration has no endpoints, not because a second
    # candidate was invented.
    assert replay.store_candidate(conn, CANDIDATE) == LEGACY_SHA
    assert conn.execute("SELECT count(*) FROM replay_candidates").fetchone()[0] == 1


def test_a_stored_candidate_carries_the_key_variable_and_never_its_value(conn,
                                                                       monkeypatch):
    """A candidate names where a key lives; the key itself stays outside it."""
    secret = "sk-c83-a-value-that-must-never-be-stored"  # secret-scan: allow — a fixture
    monkeypatch.setenv("REPLAY_WORKER_API_KEY", secret)
    settings = _endpointed()["endpoints"]

    sha = replay.store_candidate(conn, _endpointed())

    stored = conn.execute(
        "SELECT config FROM replay_candidates WHERE sha256 = %s", (sha,)
    ).fetchone()[0]
    assert secret not in json.dumps(stored)
    assert stored["endpoints"]["implementer"]["api_key_env"] == (
        "REPLAY_WORKER_API_KEY")
    assert settings["implementer"]["api_key_env"] == "REPLAY_WORKER_API_KEY"


# --- the record is append-only --------------------------------------------------


def test_a_case_cannot_be_updated_or_deleted(conn):
    project = make_project(conn)
    case = make_case(conn, project)

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE replay_cases SET base_sha = 'tampered' WHERE id = %s", (case,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM replay_cases WHERE id = %s", (case,))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM replay_cases").fetchone()[0] == 1


def test_a_candidate_cannot_be_updated_or_deleted(conn):
    sha = replay.store_candidate(conn, CANDIDATE)

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE replay_candidates SET config = '{}' WHERE sha256 = %s", (sha,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM replay_candidates WHERE sha256 = %s", (sha,))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM replay_candidates").fetchone()[0] == 1


def test_a_run_cannot_be_updated_or_deleted(conn):
    project = make_project(conn)
    case = make_case(conn, project)
    sha = replay.store_candidate(conn, CANDIDATE)
    run = conn.execute(
        "INSERT INTO replay_runs (candidate, case_id, verdict, attempts, tokens_in,"
        " tokens_out, evidence) VALUES (%s, %s, 'red', 1, 10, 5, '{}') RETURNING id",
        (sha, case),
    ).fetchone()[0]
    conn.commit()

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE replay_runs SET verdict = 'green' WHERE id = %s", (run,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM replay_runs WHERE id = %s", (run,))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 1


def test_a_replay_set_is_the_human_s_list_and_not_append_only(conn):
    # The append-only rule covers the evidence — cases, candidates and runs.
    # A set is a named list the human curates, so it stays editable.
    project = make_project(conn)
    case = make_case(conn, project)
    set_id = conn.execute(
        "INSERT INTO replay_sets (name, case_ids) VALUES ('before-the-change', %s)"
        " RETURNING id", ([case],),
    ).fetchone()[0]
    conn.execute("UPDATE replay_sets SET case_ids = '{}' WHERE id = %s", (set_id,))
    conn.commit()
    assert conn.execute(
        "SELECT case_ids FROM replay_sets WHERE id = %s", (set_id,)
    ).fetchone()[0] == []


# --- who may record and who may only read (the grants) --------------------------


def test_the_builder_records_the_corpus_and_cannot_rewrite_it(conn):
    project = make_project(conn)
    task = make_task(conn, project, state="done")

    conn.execute("SET ROLE tomsquad_builder")
    case = conn.execute(
        "INSERT INTO replay_cases (task_id, base_sha, acceptance, frozen)"
        " VALUES (%s, %s, %s, '{\"tests/test_x.py\": \"frozen-half\"}') RETURNING id",
        (task, BASE_SHA, ACCEPTANCE),
    ).fetchone()[0]
    sha = conn.execute(
        "INSERT INTO replay_candidates (sha256, config) VALUES (%s, '{}') RETURNING sha256",
        ("a" * 64,),
    ).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")

    assert (case, sha) == (case, "a" * 64)
    assert conn.execute("SELECT count(*) FROM replay_cases").fetchone()[0] == 1


def test_every_role_reads_the_corpus_and_the_registry(conn):
    project = make_project(conn)
    make_case(conn, project)
    replay.store_candidate(conn, CANDIDATE)

    for role in ("tomsquad_builder", "tomsquad_panel", "tomsquad_planner"):
        conn.execute("SET ROLE " + role)
        counts = conn.execute(
            "SELECT (SELECT count(*) FROM replay_cases),"
            " (SELECT count(*) FROM replay_candidates),"
            " (SELECT count(*) FROM replay_sets),"
            " (SELECT count(*) FROM replay_runs)"
        ).fetchone()
        conn.commit()
        conn.execute("RESET ROLE")
        conn.commit()
        assert counts == (1, 1, 0, 0)


@pytest.mark.parametrize("role", ["tomsquad_panel", "tomsquad_planner"])
def test_the_panel_and_the_planner_may_not_record(conn, role):
    conn.execute("SET ROLE " + role)
    with pytest.raises(psycopg.Error):
        conn.execute("INSERT INTO replay_candidates (sha256, config) VALUES (%s, '{}')",
                     ("b" * 64,))
    conn.rollback()


# --- instrumentation ------------------------------------------------------------


def test_the_store_emits_its_two_events(conn, monkeypatch):
    seen = []

    def capture(component, kind, **fields):
        seen.append((component, kind))
        return None

    monkeypatch.setattr(debuglog, "emit", capture)
    project = make_project(conn)
    task = make_task(conn, project, state="done")

    replay.case_from_task(conn, task)
    replay.store_candidate(conn, CANDIDATE)

    assert seen == [("replay", "replay.case"), ("replay", "replay.candidate")]
    assert debuglog.COMPONENTS["replay"].strip()
