#!/usr/bin/env python3
"""check_agent_messages.py — the Agent Message store's rows are not lies.

A new ``scripts/check_*.py``, so it joins the gate by existing
(``run_checks.py`` globs that pattern). It reads the stored Agent Messages —
including the ones written outside the store, by a migration or by hand, which
is what a check is for — and fails, **one line per problem**, on:

1. a ``claim_kind='fact'`` whose ``source_ref`` does not resolve. The pointer
   is handed to ``agentctl.claims.resolve``; the resolvers are reused and never
   reimplemented here. A ``git:<sha>:<path>`` pointer is resolved against
   ``TOMSQUAD_AGENT_MESSAGES_REPO`` (default: this repository) when it is set,
   and against the row's own project only through that variable: a check runs
   on one host and has one repository.
2. a ``state`` outside ``agent_messages.STATES``. The column carries a CHECK;
   this check does not assume the CHECK still does, because a constraint that
   was dropped, and never restored, is exactly how a bad row survives.
3. a body over ``agent_messages.MAX_BODY_BYTES`` (``octet_length``, the
   database's own counting).
4. a Worker-authored ``report`` naming a Task or an attempt that is not its
   own: its ``target_owner_id`` must equal its ``owner_id``, and its ``reason``
   — the report's attempt reference, ``attempt <id>`` — must be an attempt of
   that Task. A reason the check cannot read as an attempt reference is a
   problem too: an unreadable reference is not an attempt of its own.

It prints ``check_agent_messages OK`` and exits 0, or one ``FAIL`` line per
problem and exits 1.

**Where the rows come from.** In order:

1. ``TOMSQUAD_AGENT_MESSAGES_CHECK_DSN`` — an explicit override, for a test or
   an operator; nothing else in the repository reads it.
2. ``POSTGRES_*`` — the check service's variables — through
   ``agentctl.config.db_dsn("panel")`` and then ``("owner")``: the two roles
   this repository grants SELECT on ``agent_messages`` to (0033's GRANTs).
   ``panel`` first, because a check reads and never writes, and the panel's
   role is the least it needs. A role whose password is not set is tried and
   left; the next is.

Nothing here builds a connection from ``conn.info.dsn``: the check service's
PostgreSQL is password-authenticated and that string omits the password.

**When the variables are unset** — a developer laptop, a checkout with no
database — the check prints one line, ``check_agent_messages: skipped — POSTGRES_* is
not set (…names…)``, and exits 0. That is the deliberate choice, and the same
one ``tests/conftest.py`` makes when it skips database tests; a checker that
crashed the gate with a traceback on every laptop would be a nuisance nobody
would keep.

**When the variables ARE set** it never passes silently. A database it cannot
reach, a role whose password is missing, a query it cannot run, or a row it
found: every one of those is a ``FAIL`` line and exit 1.

**One set-but-unreadable condition is not a failure.** A database that exists
and is reachable but has no ``agent_messages`` table has not been migrated to
0033 (SQLSTATE ``42P01``). That is one line —
``check_agent_messages: skipped — the database at POSTGRES_DB has no
agent_messages table (schema version < 33); nothing to read`` — and exit 0.
The migration is ``db.migrate()``'s to apply and the checker creates no table,
runs no migration and widens no grant; a gate that went red on every machine
one migration behind would be a gate people switch off. Every OTHER database
error stays a ``FAIL`` line and exit 1, which is the distinction this file
keeps. A half-set
environment — some of the four set and some missing — is a ``FAIL`` line and
exit 1 as well, naming what is missing, so a CI that lost one variable is
told, not passed. The skip is only ever *all four unset*, which is a laptop.

Standard library and the application image's own dependencies (``psycopg`` 3);
``psycopg`` is imported only when a database is actually read, so a
laptop without it gets the skip line, not an ImportError traceback.

Exit code 0 when every row is honest (or there is no database to read), 1
otherwise.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# debug: exempt — a gate checker; it reports through its exit status, and its
# one line per problem is the report.

ENV_DSN = "TOMSQUAD_AGENT_MESSAGES_CHECK_DSN"
ENV_REPO = "TOMSQUAD_AGENT_MESSAGES_REPO"
POSTGRES_VARIABLES = ("POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD",
                      "POSTGRES_DB")
#: The roles this repository grants SELECT on ``agent_messages`` to, in the
#: order a reader tries them: the least first.
READER_ROLES = ("panel", "owner")


def _constants():
    """The store's own constants — never a second copy of them."""
    from agentctl import agent_messages
    return agent_messages.STATES, agent_messages.MAX_BODY_BYTES


STATES, MAX_BODY_BYTES = _constants()


# ---------------------------------------------------------------------------
# Where the rows are
# ---------------------------------------------------------------------------


class Refusal(str):
    """A reason no connection was made: printed as a FAIL line and exit 1."""


def _dsn():
    """A DSN to read with, ``None`` when there is nothing to read, or a ``Refusal``.

    ``None`` is only ever "no database configured"; a database that is
    configured but unreadable is a ``Refusal``, which is a failure.
    """
    override = os.environ.get(ENV_DSN, "").strip()
    if override:
        return override
    set_names = [name for name in POSTGRES_VARIABLES if os.environ.get(name)]
    missing = [name for name in POSTGRES_VARIABLES if not os.environ.get(name)]
    if not set_names:
        return None
    if missing:
        # Half a configuration is the worst of both: a service that lost a
        # variable passes silently if this reads as "nothing to read".
        return Refusal("POSTGRES_* is incompletely set — it needs "
                       + ", ".join(POSTGRES_VARIABLES) + "; missing: "
                       + ", ".join(missing))
    from agentctl import config
    tried = []
    for role in READER_ROLES:
        try:
            return config.db_dsn(role)
        except config.ConfigError as error:
            tried.append(f"{role}: {error}")
    return Refusal("POSTGRES_* is set but no reader role could be built — "
                   + "; ".join(tried))


def _skip_line(missing) -> str:
    return ("check_agent_messages: skipped — POSTGRES_* is not set ("
            + ", ".join(missing) + "); nothing to read")


#: SQLSTATE 42P01, ``undefined_table``: the database exists and is reachable
#: but has not been migrated to the version this checker reads (0033).
UNDEFINED_TABLE = "42P01"


def _unmigrated_line(database: str) -> str:
    """The one line for a database that predates 0033 — a skip, never a FAIL."""
    return (f"check_agent_messages: skipped — the database at {database} has no"
            f" agent_messages table (schema version < 33); nothing to read")


def _is_undefined_table(error) -> bool:
    """Whether ``error`` is "no such table" — and not any other database error."""
    state = getattr(error, "sqlstate", None)
    if state is None:
        state = getattr(getattr(error, "diag", None), "sqlstate", None)
    return state == UNDEFINED_TABLE


def _database_name(dsn: str) -> str:
    """The database named POSTGRES_DB, for the skip line — never a credential."""
    return os.environ.get("POSTGRES_DB") or _dsn_database(dsn)


def _dsn_database(dsn: str) -> str:
    tail = str(dsn).rsplit("/", 1)[-1]
    return tail.split("?", 1)[0] or "(the configured database)"


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


_FIELDS = ("id", "kind", "state", "owner_id", "target_owner_id", "reason",
           "source_kind", "source_sha", "claim_kind", "source_ref", "body_bytes")


def rows(conn):
    """Every Agent Message, as plain tuples, with the body's size not its text."""
    cur = conn.execute(
        "SELECT " + ", ".join(_FIELDS[:-1])
        + ", octet_length(body) AS body_bytes FROM agent_messages ORDER BY id")
    return cur.fetchall()


def attempt_ids(conn, task_id) -> set[int]:
    """The attempts one Task holds.

    ``attempts.id`` is a bigserial, so an attempt's id is unique across the
    queue; narrowing by the Task is what makes it *that Task's* attempt.
    """
    found = conn.execute("SELECT id FROM attempts WHERE task_id = %s",
                         (task_id,)).fetchall()
    return {row[0] for row in found}


def _attempt_named(reason):
    """The attempt id a report's ``reason`` names, or None when it names none."""
    if not isinstance(reason, str):
        return None
    parts = reason.split()
    if len(parts) == 2 and parts[0].lower() == "attempt":
        try:
            return int(parts[1])
        except ValueError:
            return None
    return None


def check_row(row, conn, *, repo) -> list[str]:
    """Every problem with one row, one line each."""
    from agentctl import claims

    fields = dict(zip(_FIELDS, row))
    where = (f"agent_messages id={fields['id']} source_sha={fields['source_sha']!r}")
    problems = []

    state = fields["state"]
    if state not in STATES:
        problems.append(f"{where}: state {state!r} is outside the closed set"
                        f" {'/'.join(STATES)}")

    if fields["body_bytes"] is not None and fields["body_bytes"] > MAX_BODY_BYTES:
        problems.append(
            f"{where}: the body is {fields['body_bytes']} bytes, over the ceiling"
            f" of {MAX_BODY_BYTES} bytes (MAX_BODY_BYTES)")

    if fields["claim_kind"] == "fact":
        try:
            claims.resolve(fields["source_ref"], conn=conn, repo=repo)
        except claims.ClaimError as error:
            problems.append(f"{where}: the fact's source_ref does not resolve:"
                            f" {error}")

    if fields["kind"] == "report":
        owner = fields["owner_id"]
        target = fields["target_owner_id"]
        if target is not None and target != owner:
            problems.append(
                f"{where}: a Worker's report names Task {target}, which is not its"
                f" own (its owner is Task {owner})")
        attempt = _attempt_named(fields["reason"])
        if attempt is None:
            problems.append(
                f"{where}: a Worker's report names no attempt it can read"
                f" (reason {fields['reason']!r}), so the attempt is not its own")
        elif owner is not None and attempt not in attempt_ids(conn, owner):
            problems.append(
                f"{where}: a Worker's report names attempt {attempt}, which is not"
                f" its own (Task {owner} holds other attempts)")

    return problems


def scan(conn, *, repo=None) -> list[str]:
    """Every problem in the stored messages, one line each."""
    found = rows(conn)
    problems = []
    for row in found:
        problems += check_row(row, conn, repo=repo)
    return problems


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> int:
    dsn = _dsn()
    if dsn is None:
        print(_skip_line(POSTGRES_VARIABLES))
        return 0
    if isinstance(dsn, Refusal):
        print(f"FAIL  check_agent_messages: {dsn}")
        return 1

    try:
        import psycopg
    except ImportError as error:
        print(f"FAIL  check_agent_messages: no database driver to read with: {error}")
        return 1

    repo = os.environ.get(ENV_REPO, "").strip() or str(ROOT)
    try:
        conn = psycopg.connect(dsn, connect_timeout=10)
    except Exception as error:  # noqa: BLE001 — any refusal is a line
        print(f"FAIL  check_agent_messages: could not reach the database:"
              f" {type(error).__name__}: {error}")
        return 1
    try:
        problems = scan(conn, repo=repo)
    except Exception as error:  # noqa: BLE001 — any refusal is a line
        # An unmigrated database is a different condition from a broken one: the
        # table is simply not there yet (0033), and the migration is
        # `db.migrate()`'s to apply, never this checker's. A checker that
        # reddened the gate on every machine one migration behind is a checker
        # nobody keeps; "read what is there" is the `check` service's contract.
        if _is_undefined_table(error):
            print(_unmigrated_line(_database_name(dsn)))
            return 0
        print(f"FAIL  check_agent_messages: could not read the messages:"
              f" {type(error).__name__}: {error}")
        return 1
    finally:
        conn.close()

    if problems:
        for problem in problems:
            print(f"FAIL  {problem}")
        return 1
    print("check_agent_messages OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
