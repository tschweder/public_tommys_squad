"""tests/test_conftest_truncate.py — the teardown TRUNCATE survives a deadlock.

The browser pass of 2026-12 failed once at a test's teardown:

    psycopg.errors.DeadlockDetected: deadlock detected
    Process A waits for AccessExclusiveLock on relation …; blocked by process B.
    Process B waits for AccessShareLock on relation …; blocked by process A.

A was ``_truncate_public_tables`` (tests/conftest.py), B a panel request the
page was still making: the ``conn`` fixture is torn down before the ``panel``
and ``page`` that depend on the same database. Here the same cycle is built by
hand — a reader holds the last table, the TRUNCATE locks its way up to it, the
reader then asks for the first — and the TRUNCATE, the deadlock's victim, is
tried again and empties the tables.
"""

from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path

import psycopg
import pytest

# The suite's own conftest, by path: ``import conftest`` names whichever
# conftest.py comes first on sys.path, and the fixture trees carry their own.
_SPEC = importlib.util.spec_from_file_location(
    "tests_root_conftest", Path(__file__).resolve().parent / "conftest.py")
conftest = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(conftest)


def _tables(conn) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        " AND tablename <> 'schema_migrations' ORDER BY tablename").fetchall()]


def _truncate_is_waiting(conn) -> bool:
    return conn.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
        " AND wait_event_type = 'Lock' AND query LIKE 'TRUNCATE%'").fetchone()[0] > 0


def _reader_closing_the_cycle(dsn, first, last, errors):
    """Hold ``last``, wait for the TRUNCATE to queue behind it, then ask for
    ``first`` — which the TRUNCATE already holds."""
    def read():
        watcher = psycopg.connect(dsn, autocommit=True)
        reader = psycopg.connect(dsn)
        try:
            reader.execute(f'SELECT 1 FROM "{last}" LIMIT 1')
            deadline = time.monotonic() + 20
            while not _truncate_is_waiting(watcher):
                if time.monotonic() > deadline:
                    raise AssertionError("the TRUNCATE never waited for the reader")
                time.sleep(0.05)
            reader.execute(f'SELECT 1 FROM "{first}" LIMIT 1')
            reader.commit()
        except Exception as error:  # noqa: BLE001 — reported to the test
            errors.append(error)
        finally:
            reader.close()
            watcher.close()

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


def _cycle(fresh_db, conn):
    tables = _tables(conn)
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES ('kept', 'o', 'r')")
    conn.commit()
    errors: list = []
    thread = _reader_closing_the_cycle(fresh_db, tables[0], tables[-1], errors)
    time.sleep(0.3)  # the reader holds the last table before the TRUNCATE starts
    return thread, errors


def test_a_truncate_that_loses_a_deadlock_is_tried_again(fresh_db, conn):
    thread, errors = _cycle(fresh_db, conn)

    conftest._truncate_public_tables(fresh_db)
    thread.join(30)

    assert not errors, errors
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0


def test_without_the_retry_it_is_the_teardown_error_the_pass_saw(
        fresh_db, conn, monkeypatch):
    monkeypatch.setattr(conftest, "TRUNCATE_TRIES", 1)
    thread, errors = _cycle(fresh_db, conn)

    with pytest.raises(psycopg.errors.DeadlockDetected):
        conftest._truncate_public_tables(fresh_db)
    thread.join(30)
    assert not errors, errors
