"""tests/test_agent_checks.py — the Agent Message checker.

``scripts/check_agent_messages.py`` is a new
``scripts/check_*.py``, so it joins the gate by existing (``run_checks.py``
globs that pattern). It reads the stored Agent Messages and fails, one line
each, on:

- a ``claim_kind='fact'`` whose ``source_ref`` does not resolve (through
  ``agentctl.claims.resolve`` — the resolvers are reused, never reimplemented);
- a ``state`` outside ``agent_messages.STATES``;
- a body over ``agent_messages.MAX_BODY_BYTES``;
- a Worker-authored ``report`` naming a Task or an attempt that is not its own
  (its ``target_owner_id`` must be its ``owner_id``, and its ``reason`` — the
  report's attempt reference — must be an attempt of that Task).

It prints ``check_agent_messages OK`` and exits 0, or one line per problem and
exits 1. With ``POSTGRES_*`` unset it says so, once, and exits 0: a checker
that crashed the gate on a developer laptop would be a nuisance, and
``tests/conftest.py`` already treats an unset ``POSTGRES_*`` the same way. When
the variables ARE set it never passes silently: a database it cannot reach, an
answer it cannot read, or a row it found is a line and exit 1.

Where it reads from:

1. ``TOMSQUAD_AGENT_MESSAGES_CHECK_DSN`` — an explicit override a test or an
   operator sets; nothing else reads it.
2. ``POSTGRES_*`` — the check service's variables — through
   ``agentctl.config.db_dsn("panel")`` and then ``("owner")``, the two roles
   this repository grants SELECT on ``agent_messages`` to.

It never builds a connection from ``conn.info.dsn``: the check service's
PostgreSQL is password-authenticated and that string omits the password.

The database tests use ``fresh_db`` (a throwaway migrated database) and skip
when ``POSTGRES_*`` is unset. Rows the store would refuse are inserted with raw
SQL on purpose: the checker's job is to catch what is already stored.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import queue  # noqa: E402  (the queue's own human release)

CHECKER = ROOT / "scripts" / "check_agent_messages.py"
ENV_DSN = "TOMSQUAD_AGENT_MESSAGES_CHECK_DSN"


def load_checker():
    """The checker as a module, so its constants can be read directly."""
    spec = importlib.util.spec_from_file_location("check_agent_messages", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _blank_env(**extra):
    """A process environment with every POSTGRES_* variable removed."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("POSTGRES_")}
    env.pop(ENV_DSN, None)
    env.update(extra)
    return env


def run_checker(env, cwd=ROOT):
    return subprocess.run([sys.executable, str(CHECKER)], env=env,
                          capture_output=True, text=True, cwd=cwd)


# ---------------------------------------------------------------------------
# The checker itself, without a database
# ---------------------------------------------------------------------------


def test_it_reuses_the_one_claim_resolver_and_the_stores_own_constants():
    """The pointer decision is ``agentctl.claims``', and the sets are the store's."""
    module = load_checker()
    source = CHECKER.read_text(encoding="utf-8")
    assert "claims.resolve(" in source
    from agentctl import agent_messages
    assert module.MAX_BODY_BYTES == agent_messages.MAX_BODY_BYTES
    assert tuple(module.STATES) == tuple(agent_messages.STATES)


def test_with_no_database_variables_it_says_so_and_exits_zero():
    """Unset POSTGRES_* is a named non-answer: one line, exit 0, no traceback."""
    done = run_checker(_blank_env())
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Traceback" not in done.stderr
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, done.stdout
    assert lines[0].startswith("check_agent_messages: skipped")
    for name in ("POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
        assert name in lines[0]


def test_with_some_variables_set_it_is_not_silent():
    """Half the variables is an answer it could not read, and never a pass."""
    done = run_checker(_blank_env(POSTGRES_HOST="postgres", POSTGRES_DB="tomsquad"))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "FAIL  check_agent_messages:" in done.stdout
    assert "missing: POSTGRES_USER, POSTGRES_PASSWORD" in done.stdout


# ---------------------------------------------------------------------------
# With a throwaway database: good rows pass, each lie is one line
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded(fresh_db):
    """A throwaway database holding TWO Tasks of one project, and nothing after.

    The slug and the Forgejo owner carry a uuid: ``projects`` is unique on both
    across the whole database, and every test an xdist worker runs shares it,
    so a literal ``tsq`` is a collision waiting for a second test.

    Teardown deletes exactly the rows this fixture made, by id, deepest first,
    each statement its own: ``tasks.project_id`` has no CASCADE, so deleting the
    project first is a foreign-key refusal — and a teardown that raises turns a
    passing test into an ERROR. A refusal is swallowed, and the client's own
    rows are what a failing statement leaves behind at worst.
    """
    tag = uuid.uuid4().hex[:12]
    conn = psycopg.connect(fresh_db)
    try:
        project_id = conn.execute(
            "INSERT INTO projects (slug, owner, repo, default_branch)"
            " VALUES (%s, %s, 'tsq-target', 'main') RETURNING id",
            (f"tsq-checks-{tag}", f"ck-org-{tag}"),
        ).fetchone()[0]
        first = conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, created_by)"
            " VALUES (%s, 'mine', 'true', 'planner') RETURNING id",
            (project_id,)).fetchone()[0]
        second = conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, created_by)"
            " VALUES (%s, 'theirs', 'true', 'planner') RETURNING id",
            (project_id,)).fetchone()[0]
        attempt = conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, 0, 1)"
            " RETURNING id", (first,)).fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    try:
        yield {"dsn": fresh_db, "project": project_id, "mine": first,
               "theirs": second, "attempt": attempt,
               "env": _blank_env(**{ENV_DSN: fresh_db})}
    finally:
        cleanup = psycopg.connect(fresh_db)
        try:
            # Every Agent Message of these Tasks is a row this test wrote with
            # raw SQL (the store's own CHECKs are dropped to prove the checker
            # catches them), so the messages go first and the Tasks after.
            statements = [
                ("DELETE FROM agent_messages WHERE owner_id = ANY(%s)"
                 " OR target_owner_id = ANY(%s)", ([first, second], [first, second])),
                ("DELETE FROM attempts WHERE task_id = ANY(%s)", ([first, second],)),
                ("DELETE FROM task_dependencies WHERE blocked_id = ANY(%s)"
                 " OR blocker_id = ANY(%s)", ([first, second], [first, second])),
                ("DELETE FROM task_workers WHERE stage_id IN (SELECT id FROM"
                 " task_stages WHERE task_id = ANY(%s))", ([first, second],)),
                ("DELETE FROM task_stages WHERE task_id = ANY(%s)", ([first, second],)),
                ("DELETE FROM tasks WHERE id = ANY(%s)", ([first, second],)),
                ("DELETE FROM projects WHERE id = %s", (project_id,)),
            ]
            for written, params in statements:
                try:
                    cleanup.rollback()
                    cleanup.execute(written, params)
                    cleanup.commit()
                except Exception:  # noqa: BLE001 - best effort; never raise from teardown
                    try:
                        cleanup.rollback()
                    except Exception:  # noqa: BLE001
                        break
            # Restore the CHECK constraints a test may have dropped to prove the
            # checker catches what the database would refuse. The drops are
            # committed on purpose, so without this they persist in the xdist
            # worker's session database and a later test's INSERT succeeds where
            # it should raise. "Already present" is the normal case and is
            # swallowed; a drop from an earlier test is repaired here.
            for constraint, definition in (
                ("agent_messages_state_check",
                 "CHECK (state IN ('recorded', 'acknowledged', 'superseded'))"),
                ("agent_messages_body_check",
                 "CHECK (octet_length(body) <= 65536)"),
            ):
                try:
                    cleanup.rollback()
                    cleanup.execute(
                        "ALTER TABLE agent_messages ADD CONSTRAINT"
                        f" {constraint} {definition}")
                    cleanup.commit()
                except Exception:  # noqa: BLE001 - already present, or no table
                    try:
                        cleanup.rollback()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            try:
                cleanup.close()
            except Exception:  # noqa: BLE001
                pass


def insert(conn, owner_id, *, kind="note", state="recorded", body="ok",
           source_sha, claim_kind=None, source_ref=None,
           target_owner_id=None, reason=None):
    """One row, inserted with raw SQL (the store would refuse some of these)."""
    message_id = conn.execute(
        "INSERT INTO agent_messages (kind, state, owner_id, target_owner_id,"
        " reason, body, source_kind, source_sha, claim_kind, source_ref)"
        " VALUES (%s, %s, %s, %s, %s, %s, 'worker', %s, %s, %s) RETURNING id",
        (kind, state, owner_id, target_owner_id, reason, body, source_sha,
         claim_kind, source_ref)).fetchone()[0]
    conn.commit()
    return message_id


def _git_repo(tmp_path, files: dict[str, str]) -> str:
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args],
                              check=True, capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "-m", "seed")
    return git("rev-parse", "HEAD").stdout.strip()


def test_an_empty_database_is_ok(seeded):
    """A fresh CI database has no rows, and no rows is OK, not a failure."""
    done = run_checker(seeded["env"])
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.strip() == "check_agent_messages OK"


def test_good_rows_are_ok(seeded, tmp_path):
    """A resolvable queue fact, a git fact, a judgement, a note, a Worker's own report: OK.

    The queue fact names a Task the fixture RELEASED into `queued`, so it is in
    `workable_tasks` and resolves under `agentctl.claims` — the meaning the
    resolver really has (the parked case is pinned by
    ``test_the_queue_fact_meaning_is_the_resolvers_and_it_judges_workability``).
    """
    head = _git_repo(tmp_path, {"a.py": "x = 1\n"})
    mine = seeded["mine"]
    conn = psycopg.connect(seeded["dsn"])
    try:
        queue.approve(conn, mine, "panel")
        assert queue.release(conn, mine, "panel") is True
        # `mine` was released into `queued` above through the queue's own human
        # function, so it is in `workable_tasks` and the fact genuinely
        # resolves under the roles that hold SELECT on that view.
        insert(conn, mine, source_sha="good-queue", claim_kind="fact",
               source_ref=f"queue:{mine}")
        insert(conn, mine, source_sha="good-git", claim_kind="fact",
               source_ref=f"git:{head}:a.py")
        insert(conn, mine, source_sha="judgement", claim_kind="judgement",
               body="The code reads well.")
        insert(conn, mine, source_sha="no-claim")
        # The attempt the fixture recorded for `mine`: the report names it,
        # and it is that Task's own.
        insert(conn, mine, kind="report", source_sha="own-report",
               target_owner_id=mine, reason=f"attempt {seeded['attempt']}")
    finally:
        conn.close()

    done = run_checker(_blank_env(**{ENV_DSN: seeded["dsn"],
                                     "TOMSQUAD_AGENT_MESSAGES_REPO": str(tmp_path / "repo")}))
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.strip() == "check_agent_messages OK"


def test_a_fact_that_does_not_resolve_fails(seeded):
    """The lie: a fact whose pointer names nothing. One line, naming the row."""
    conn = psycopg.connect(seeded["dsn"])
    try:
        insert(conn, seeded["mine"], source_sha="bad-fact", claim_kind="fact",
               source_ref="queue:999999")
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    assert len(failures) == 1, done.stdout
    assert "source_sha='bad-fact'" in failures[0]
    assert "queue:999999" in failures[0]
    assert "does not resolve" in failures[0]
    assert "OK" not in done.stdout


def seeded_state(dsn, task_id):
    conn = psycopg.connect(dsn)
    try:
        return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    finally:
        conn.close()


def test_the_queue_fact_meaning_is_the_resolvers_and_it_judges_workability(seeded):
    """The resolver's meaning, recorded as the truth rather than decided by a test.

    ``agentctl.claims.resolve`` answers ``queue:<id>`` from ``workable_tasks`` —
    the Tasks the queue may hand out — not from ``tasks``. So a fact pointing
    at a Task that EXISTS but is not workable (parked, done, running, blocked)
    does not resolve, and the checker refuses it. That is the resolver's
    meaning and this checker reuses it rather than reimplementing it;
    whether a fact about a finished Task should resolve is a
    change to ``claims.py``, outside this checker. Also recorded: the builder and
    Planner roles hold SELECT on that view and NOT on ``tasks``, so a
    ``SELECT 1 FROM tasks`` resolver would not work under those roles.
    """
    from agentctl import claims

    conn = psycopg.connect(seeded["dsn"])
    try:
        insert(conn, seeded["mine"], source_sha="finished-task-claim",
               claim_kind="fact", source_ref=f"queue:{seeded['mine']}")
    finally:
        conn.close()
    state = seeded_state(seeded["dsn"], seeded["mine"])
    assert state == "parked"
    probe = psycopg.connect(seeded["dsn"])
    try:
        with pytest.raises(claims.ClaimError) as caught:
            claims.resolve(f"queue:{seeded['mine']}", conn=probe)
    finally:
        probe.close()
    assert "workable" in str(caught.value)

    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    assert "does not resolve" in done.stdout
    assert f"queue:{seeded['mine']}" in done.stdout


def test_a_state_outside_the_closed_set_fails(seeded):
    """The lie: a row whose ``state`` is not the store's closed set."""
    conn = psycopg.connect(seeded["dsn"])
    try:
        # The column's CHECK is collapsed first: this row is what a database
        # older than, or different from, the CHECK would hold, and the checker
        # must not be the second place that trusts the CHECK.
        conn.execute("ALTER TABLE agent_messages DROP CONSTRAINT"
                     " agent_messages_state_check")
        conn.execute(
            "INSERT INTO agent_messages (kind, state, owner_id, body,"
            " source_kind, source_sha) VALUES ('note', 'done', %s, 'x',"
            " 'worker', 'bad-state')", (seeded["mine"],))
        conn.commit()
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    assert len(failures) == 1, done.stdout
    assert "source_sha='bad-state'" in failures[0]
    assert "state" in failures[0] and "'done'" in failures[0]


def test_a_body_over_the_cap_fails(seeded):
    """The lie: a body over ``MAX_BODY_BYTES``. One line, naming both sizes."""
    module = load_checker()
    conn = psycopg.connect(seeded["dsn"])
    try:
        conn.execute("ALTER TABLE agent_messages DROP CONSTRAINT"
                     " agent_messages_body_check")
        insert(conn, seeded["mine"], source_sha="big-body",
               body="x" * (module.MAX_BODY_BYTES + 1))
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    assert len(failures) == 1, done.stdout
    assert "source_sha='big-body'" in failures[0]
    assert str(module.MAX_BODY_BYTES) in failures[0]
    assert str(module.MAX_BODY_BYTES + 1) in failures[0]


def test_a_body_exactly_at_the_cap_is_ok(seeded):
    """The cap is a cap, not an off-by-one."""
    module = load_checker()
    conn = psycopg.connect(seeded["dsn"])
    try:
        insert(conn, seeded["mine"], source_sha="exactly-full",
               body="x" * module.MAX_BODY_BYTES)
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_worker_report_naming_another_task_fails(seeded):
    """The lie: a Worker's report whose target Task is not its own."""
    conn = psycopg.connect(seeded["dsn"])
    try:
        not_mine = insert(
            conn, seeded["mine"], kind="report", source_sha="not-mine",
            target_owner_id=seeded["theirs"],
            reason=f"attempt {seeded['attempt']}")
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    # ONE line, and exactly this row's line: the row's attempt (the fixture's
    # own) belongs to its owner, so only the Task is foreign. The foreign
    # attempt is its own lie, with its own test below. The line is pinned in
    # full — the id the store assigned, the sha, the Task named and the owner
    # — never a count this test has not seen the checker emit.
    assert len(failures) == 1, done.stdout
    assert failures[0] == (
        f"FAIL  agent_messages id={not_mine} source_sha='not-mine':"
        f" a Worker's report names Task {seeded['theirs']}, which is not its own"
        f" (its owner is Task {seeded['mine']})")


def test_a_worker_report_naming_another_tasks_attempt_fails(seeded):
    """The same lie one field over: the Task is right, the attempt is not its own."""
    conn = psycopg.connect(seeded["dsn"])
    try:
        other = conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, 0, 1)"
            " RETURNING id", (seeded["theirs"],)).fetchone()[0]
        conn.commit()
        insert(conn, seeded["mine"], kind="report", source_sha="foreign-attempt",
               target_owner_id=seeded["mine"], reason=f"attempt {other}")
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    # One line: the Task is the row's own, so only the attempt is foreign.
    assert len(failures) == 1, done.stdout
    assert "source_sha='foreign-attempt'" in failures[0]
    assert f"names attempt {other}, which is not its own" in failures[0]


def test_every_lie_is_its_own_line(seeded):
    """Three lies, three lines: the checker does not stop at the first."""
    conn = psycopg.connect(seeded["dsn"])
    try:
        insert(conn, seeded["mine"], source_sha="bad-fact-1", claim_kind="fact",
               source_ref="blob:no/such/blob")
        insert(conn, seeded["mine"], kind="report", source_sha="not-mine-1",
               target_owner_id=seeded["theirs"], reason=f"attempt {seeded['attempt']}")
        insert(conn, seeded["mine"], source_sha="bad-fact-2", claim_kind="fact",
               source_ref="not-a-pointer")
    finally:
        conn.close()
    done = run_checker(seeded["env"])
    assert done.returncode == 1, done.stdout + done.stderr
    failures = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
    assert len(failures) == 3, done.stdout
    assert "OK" not in done.stdout


def test_an_unmigrated_database_is_a_skip_and_a_broken_one_is_a_failure(fresh_db):
    """The pair: no table is "nothing to read"; a broken DSN is a failure.

    The unmigrated database is real and throwaway: it is created by this test
    beside ``fresh_db`` (the same pattern, from ``fresh_db``'s own DSN) and
    never migrated: it has no ``agent_messages`` table — exactly the deployment
    database a checker one schema version behind would meet. It is dropped in the ``finally``.
    """
    owner = psycopg.connect(fresh_db, autocommit=True)
    name = f"tomsquad_unmigrated_{uuid.uuid4().hex[:8]}"
    try:
        owner.execute(f'CREATE DATABASE "{name}"')
    finally:
        owner.close()
    try:
        unmigrated = _database_dsn(fresh_db, name)
        # The table really is absent — the condition under test, not inherited
        # from the schema passed in.
        check = psycopg.connect(unmigrated)
        try:
            assert check.execute("SELECT to_regclass('public.agent_messages')"
                                 ).fetchone()[0] is None
        finally:
            check.close()

        skipped = run_checker(_blank_env(**{ENV_DSN: unmigrated}))
        assert skipped.returncode == 0, skipped.stdout + skipped.stderr
        lines = [line for line in skipped.stdout.splitlines() if line.strip()]
        assert lines == [
            "check_agent_messages: skipped — the database at "
            f"{name} has no agent_messages table (schema version < 33);"
            " nothing to read"], skipped.stdout
        assert "Traceback" not in skipped.stderr

        broken = run_checker(_blank_env(**{
            ENV_DSN: "postgresql://nobody:nobody@127.0.0.1:1/none",  # secret-scan: allow — a fixture
            "PGCONNECT_TIMEOUT": "3"}))
        assert broken.returncode == 1, broken.stdout + broken.stderr
        assert "FAIL  check_agent_messages:" in broken.stdout
        assert "skipped" not in broken.stdout
    finally:
        drop = psycopg.connect(fresh_db, autocommit=True)
        try:
            drop.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            drop.close()


def _database_dsn(fresh_db: str, name: str) -> str:
    """``name`` on the same server as ``fresh_db``, built from ``fresh_db`` itself.

    ``fresh_db`` is the fixture's own DSN (it carries the password, which a
    check service requires and ``conn.info.dsn`` would drop); the database
    name at its end is the only part replaced.
    """
    head, _slash, _db = fresh_db.rpartition("/")
    return f"{head}/{name}"


def test_a_database_it_cannot_reach_fails_the_gate(seeded):
    """The override is set, the database is not there: a line and exit 1."""
    env = _blank_env(**{ENV_DSN: "postgresql://nobody:nobody@127.0.0.1:1/none",  # secret-scan: allow — a fixture
                        "PGCONNECT_TIMEOUT": "3"})
    done = run_checker(env)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "FAIL  check_agent_messages:" in done.stdout
    assert "Traceback" not in done.stderr
