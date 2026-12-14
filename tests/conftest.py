"""tests/conftest.py — fresh, migrated databases for every test.

Reads POSTGRES_HOST/USER/PASSWORD/DB from the environment (the check
service provides them). When they are unset, database tests skip with a
clear reason. Tests never touch the database named in POSTGRES_DB: each
session migrates a throwaway ``tomsquad_test_<8 hex>`` database and drops
it at the end, and each test starts from truncated tables.
"""

import os
import secrets
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# tests/_support.py, importable from tests/e2e as well.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import db, debuglog  # noqa: E402


# --- tiers ---------------------------------------------------------
# A test marked with a tier runs only when that tier's switch is "1"; the
# check service sets TOMSQUAD_DOCKER=1. Unmarked tests are the fast tier.
TIERS = {
    "docker": ("TOMSQUAD_DOCKER", "Docker tests need the Docker socket (the check service sets TOMSQUAD_DOCKER=1)"),
    "stack": ("TOMSQUAD_STACK", "needs the running stack (run with TOMSQUAD_STACK=1)"),
    "e2e": ("TOMSQUAD_E2E", "the end-to-end tracer needs the running stack (run with TOMSQUAD_E2E=1)"),
    # A fourth switch, not a fourth tier. A browser test
    # also carries `stack` or `e2e`, so it is a live test; this one keeps it out
    # of the `check` service, whose image has no browser at all.
    "browser": ("TOMSQUAD_BROWSER", "needs a real browser: run it in the browser service with TOMSQUAD_BROWSER=1"),
    # The live workflow suite spends money, talks to a real model and
    # creates a Forgejo repository, so its switch is its own and no tier turns it
    # on — not `--full`, not `--browser`.
    "live": ("TOMSQUAD_WORKFLOW", "the live workflow suite spends money and creates a Forgejo repository: run it with TOMSQUAD_WORKFLOW=1"),
    # The public-source pass spends money on a real model and imports
    # a repository into this deployment's own Forgejo, so its switch is
    # its own too — no tier, no `--full`, no `--browser`, no `--workflow` turns it
    # on. A gate that runs a paid tier by surprise is a gate that stops being
    # trusted.
    "public": ("TOMSQUAD_PUBLIC", "the public-source pass spends money on a real model and imports a repository: run it with TOMSQUAD_PUBLIC=1"),
}


def pytest_ignore_collect(collection_path, config):
    """A directory that costs money is not collected at all unless the human
    switched it on.

    ``tests/workflow/`` and ``tests/public/`` each hold a suite that spends money.
    The marker below already skips every test in them, and
    the gate's marker expression already excludes both; this is the layer that
    survives a change to either of those, because a suite that costs money must
    not be reachable by an argument. Each switch is the only door to its own
    directory, and neither switch opens the other's.
    """
    import os as _os
    from pathlib import Path as _Path

    here = _Path(__file__).resolve().parent
    # `target` is the directory itself while pytest walks into it, and a path
    # inside it once it is collecting: both are the same door. Resolving both
    # sides means a relative or a differently-spelled path cannot slip past.
    target = _Path(collection_path).resolve()
    for name, switch in (("workflow", "TOMSQUAD_WORKFLOW"),
                         ("public", "TOMSQUAD_PUBLIC")):
        if _os.environ.get(switch) == "1":
            continue
        directory = here / name
        if target == directory or directory in target.parents:
            return True
    return None


def pytest_configure(config):
    # Every connection this test process opens — and every process it starts,
    # which inherits the environment — names itself to PostgreSQL, with the
    # xdist worker it belongs to. When a throwaway database cannot be dropped,
    # the session still holding it is then named in ``pg_stat_activity``
    # rather than being "1 other session" (``_drop_database``).
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    os.environ.setdefault("PGAPPNAME", f"tomsquad-tests-{worker}")
    for name, (switch, _) in TIERS.items():
        config.addinivalue_line("markers", f"{name}: runs only when {switch}=1")


def pytest_collection_modifyitems(config, items):
    for item in items:
        for name, (switch, reason) in TIERS.items():
            if item.get_closest_marker(name) and os.environ.get(switch) != "1":
                item.add_marker(pytest.mark.skip(reason=reason))


def _postgres_env():
    values = {name: os.environ.get(name) for name in ("POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")}
    missing = [name for name, value in values.items() if not value]
    if missing:
        pytest.skip(f"database tests need {', '.join(missing)} set (the check service provides them)")
    return values


@pytest.fixture(scope="session")
def fresh_db():
    """A fresh, migrated throwaway database; its DSN. Dropped at the end."""
    env = _postgres_env()
    owner_dsn = (
        f"postgresql://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        f"@{env['POSTGRES_HOST']}:5432/postgres"
    )
    test_db = f"tomsquad_test_{secrets.token_hex(4)}"
    admin = psycopg.connect(owner_dsn, autocommit=True)
    try:
        admin.execute(f'CREATE DATABASE "{test_db}"')
    finally:
        admin.close()

    test_dsn = (
        f"postgresql://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        f"@{env['POSTGRES_HOST']}:5432/{test_db}"
    )
    conn = psycopg.connect(test_dsn)
    try:
        db.migrate(conn)
        conn.commit()
    except Exception:
        conn.close()
        _drop_database(owner_dsn, test_db)
        raise
    conn.close()

    yield test_dsn

    _drop_database(owner_dsn, test_db)


def _drop_database(owner_dsn, test_db):
    """Drop this session's throwaway database, whoever still holds it.

    A card gate once failed here, after every test had passed, with "database
    … is being accessed by other users — 1 other session". The database is
    this session's alone (its name is random), so a session still on it at the
    end is a leftover of this process: the event writer's connection
    (``debuglog``; ``_reset_state`` waits at most two seconds for it to let go,
    and a gate under load can take longer), or a connection a test, a thread or
    a subprocess it started has not closed yet. ``DROP DATABASE`` itself waits
    five seconds for such a session and then refuses.

    So: release the writer, name every session that is still there — on
    stderr, with the ``application_name`` each one carries (``PGAPPNAME``
    above), so the next occurrence says which process it was — and drop with
    ``FORCE``, which ends them. A suite that passed is not failed by its own
    cleanup, and the holder is still reported.
    """
    debuglog._reset_state()
    drop = psycopg.connect(owner_dsn, autocommit=True)
    try:
        others = drop.execute(
            "SELECT pid, application_name, state, backend_start, left(query, 160)"
            " FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (test_db,)).fetchall()
        for pid, name, state, started, query in others:
            print(f"conftest: {test_db} still held at the end of the session by pid"
                  f" {pid} ({name or 'no application_name'}, {state}, since"
                  f" {started}): {query!r} — dropped WITH (FORCE)",
                  file=sys.stderr, flush=True)
        drop.execute(f'DROP DATABASE IF EXISTS "{test_db}" WITH (FORCE)')
    finally:
        drop.close()


def _truncate_public_tables(dsn):
    """Empty the throwaway database: every public table but the migration ledger,
    identity reset, with the debug sink stopped first.

    ``fresh_db`` is session-scoped, so every test one worker runs shares the same
    database. A row a test planted must not decide a later test's verdict, so the
    tables are emptied after the test however the row was written — through
    ``conn`` or through a bare connection from ``db_connect``.
    """
    # Stop the sink before truncating. It writes asynchronously, and this
    # session's database is shared by every test this worker runs, so a
    # record this test emitted can land after the TRUNCATE and be read by
    # the next test's "nothing was written" assertion.
    debuglog._reset_state()
    truncation = psycopg.connect(dsn)
    try:
        tables = [
            row[0]
            for row in truncation.execute(
                "SELECT tablename FROM pg_tables"
                " WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
                " ORDER BY tablename"
            ).fetchall()
        ]
        truncation.commit()
        if tables:
            quoted = ", ".join(f'"{name}"' for name in tables)
            _truncate_with_retry(truncation, quoted)
    finally:
        truncation.close()


#: How often a TRUNCATE that lost a deadlock is tried again.
TRUNCATE_TRIES = 5


def _truncate_with_retry(truncation, quoted):
    """``TRUNCATE`` every table, again when PostgreSQL chose it as a deadlock's victim.

    The browser pass once failed at a test's teardown with ``DeadlockDetected``:
    the TRUNCATE held ACCESS EXCLUSIVE on some tables and waited for one a
    panel request was reading, while that request, in the same transaction,
    waited for a table the TRUNCATE already held. The ``conn`` fixture is
    finalised before the ``panel`` and the ``page`` that use it (pytest tears
    fixtures down in reverse order), so the panel is still serving the page's
    requests while the tables are emptied. TRUNCATE takes its locks one table at
    a time, and any reader that touches two tables in another order can close
    the cycle; PostgreSQL then aborts the waiter whose ``deadlock_timeout``
    fires first — the TRUNCATE, which started waiting first.

    The other transaction is a request that finishes on its own, so the
    TRUNCATE is simply tried again (``tests/test_conftest_truncate.py``
    reproduces the cycle). Any other error, or a fifth deadlock, still fails.
    """
    import time

    for attempt in range(1, TRUNCATE_TRIES + 1):
        try:
            truncation.execute(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")
            truncation.commit()
            return
        except psycopg.errors.DeadlockDetected:
            truncation.rollback()
            if attempt == TRUNCATE_TRIES:
                raise
            time.sleep(0.2 * attempt)


@pytest.fixture(scope="session")
def _evidence_base(tmp_path_factory):
    return tmp_path_factory.mktemp("evidence")


@pytest.fixture(autouse=True)
def _evidence_root(_evidence_base, monkeypatch):
    """Every test's Evidence Packages go to a directory of its own.

    A Task Execution opens its package under ``AGENTCTL_EVIDENCE_ROOT``, named
    by its project, Task and epoch — and the throwaway database restarts its ids
    for every test, so two tests would otherwise claim the same directory. The
    directory is only named here; a test that opens no package creates nothing.
    """
    root = _evidence_base / secrets.token_hex(6)
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(root))
    yield root
    debuglog._taps.clear()


@pytest.fixture
def conn(fresh_db):
    """A connection to the fresh database, truncated after each test."""
    connection = psycopg.connect(fresh_db)
    try:
        yield connection
    finally:
        connection.close()
        _truncate_public_tables(fresh_db)


@pytest.fixture
def db_connect(fresh_db):
    """A connection factory into the throwaway database: ``lambda: psycopg.connect(fresh_db)``.

    The DSN is the suite's ``fresh_db`` — session-scoped, migrated, and dropped at
    the session's end. The connection it hands out is the test's own, so the
    fixture truncates the public tables after the test: a test that plants a row
    through this factory and never requests ``conn`` must not decide a later
    test's verdict.
    """
    yield lambda: psycopg.connect(fresh_db)
    _truncate_public_tables(fresh_db)