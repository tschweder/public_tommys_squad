"""agentctl/db.py — connections, the migration runner, the schema-version
check.

Migrations are ``agentctl/migrations/NNNN_<name>.sql``, applied in numeric
order, one transaction per file together with its ``schema_migrations``
row, under a fixed advisory lock so two runners cannot interleave.
Owner only: no other role may create a table or write a migration.
"""

from __future__ import annotations

import re
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import config
from . import debuglog

COMPONENT = "queue"

EXPECTED_SCHEMA_VERSION = 53

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# Fixed key for pg_advisory_xact_lock: migrations never interleave.
MIGRATION_LOCK_KEY = 0x544F4D53  # "TOMS"

_PREFIX = re.compile(r"^(?P<version>\d{4})_[a-z0-9_-]+\.sql$")


class SchemaMismatch(RuntimeError):
    """The schema version a service found is not the version it expects."""


def connect(role: str) -> psycopg.Connection:
    """A connection for ``role`` (owner, builder, panel, planner, client).

    Autocommit off: callers commit.
    """
    return psycopg.connect(config.db_dsn(role))


def connect_dsn(dsn: str) -> psycopg.Connection:
    """A connection by DSN, for tests and administrative tools."""
    return psycopg.connect(dsn)


def jsonb(value) -> Jsonb:
    """``value`` wrapped as a ``jsonb`` parameter for a statement.

    The driver's own wrapper, handed out here so a module that must import the
    standard library and ``agentctl`` only (``agentctl/codegraph_store.py``)
    can bind a ``jsonb`` column without importing
    the driver itself.
    """
    return Jsonb(value)


def sort_migrations(names) -> list[str]:
    """Migration file names in numeric order of their NNNN prefix.

    Raises ValueError on a malformed name or a duplicate prefix, never
    guessing.
    """
    keyed: dict[int, str] = {}
    for name in names:
        match = _PREFIX.match(name)
        if match is None:
            raise ValueError(f"malformed migration name: {name!r}")
        version = int(match.group("version"))
        if version in keyed:
            raise ValueError(f"duplicate migration prefix {version:04d}: {name!r} and {keyed[version]!r}")
        keyed[version] = name
    return [keyed[version] for version in sorted(keyed)]


def migration_files() -> list[Path]:
    """The migration files, in numeric order, prefixes validated."""
    names = [path.name for path in MIGRATIONS_DIR.glob("*.sql")]
    ordered = sort_migrations(names)
    return [MIGRATIONS_DIR / name for name in ordered]


def migrate(conn: psycopg.Connection) -> list[int]:
    """Apply every unapplied migration; returns the versions applied now.

    Each file runs in its own transaction, together with its
    ``schema_migrations`` row, under the advisory lock.
    """
    applied: list[int] = []
    for path in migration_files():
        version = int(_PREFIX.match(path.name).group("version"))
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
            has_table = conn.execute(
                "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
            ).fetchone()[0]
            if has_table:
                already = conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = %s)",
                    (version,),
                ).fetchone()[0]
                if already:
                    continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                (version, path.name),
            )
            applied.append(version)
    if applied:
        debuglog.emit(COMPONENT, "schema.migrated", applied=applied)
    return applied


def schema_version(conn: psycopg.Connection) -> int:
    """The highest applied migration version; 0 when nothing is applied."""
    has_table = conn.execute(
        "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
    ).fetchone()[0]
    if not has_table:
        return 0
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]


def require_schema(conn: psycopg.Connection) -> None:
    """Refuse to run against a schema this code does not know."""
    found = schema_version(conn)
    if found != EXPECTED_SCHEMA_VERSION:
        raise SchemaMismatch(
            f"schema version {found} != expected {EXPECTED_SCHEMA_VERSION}"
            " — apply or write a migration, never work around one"
        )