"""tests/test_docs_index.py — what a documentation unit itself says.

The Docs tab can list a unit and show none of it: ``doc_units`` records a path, a
status and a stamp, and the panel has no checkout of the Target Project to read
the text from (the Queue is the only channel). The Queue
records the unit's own text where the panel already reads — its title, its body,
the targets its Markdown links name, the commit it was read from, and whether the
body was cut at the recording limit.

Three properties are the whole point, and this module is where they are proved:

* the recording rules are **pure functions of the unit's own text** — no file, no
  database, no network, no model — so the same unit always records the same bytes
  and the pass that already parsed the unit needs no second read of the tree;
* the recording **writes nothing into a unit**: it moves no stamp and no front
  matter. Each row carries the stamp and the stale-since Task the unit's own
  front matter declares, and its status is the front matter's, except that a
  unit whose stamp no longer matches the head it was read from is recorded
  ``stale`` — the default branch's truth, which the Docs view shows;
* the record is read from the default branch's head, **every unit it holds**,
  so a project's whole documentation is readable, and it follows that branch:
  no Task's branch writes a row (``outline_refresh.record_docs``).

The Scheduler's own end-to-end pass — the fragment, the flag and the branch the
front matter moves on — is asserted in ``tests/test_pdocs_task.py``, which runs in
the Docker tier; the panel's reads of this text are tested in ``tests/test_docs_page.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import carry, db, outline_refresh, pdocs  # noqa: E402

MIGRATION = ROOT / "agentctl" / "migrations" / "0019_doc_unit_text.sql"

#: The columns the recording adds, and the one the database computes: a stored
#: generated ``tsvector`` is what the panel's search matches against, so no index of
#: the panel's own making exists anywhere.
RECORDED_COLUMNS = {"title", "body", "links", "truncated", "read_commit",
                    "read_at"}
GENERATED_COLUMN = "search"

#: Every key ``recorded()`` returns: the text and the few facts a reader needs,
#: plus what the unit's own front matter already declares.
RECORD_KEYS = {"title", "body", "links", "truncated", "read_commit",
               "status", "stale_since", "stamp"}


def unit(body, *, covers=("src/a.py",), stamp="a" * 64, status="fresh",
         stale_since=None) -> pdocs.Unit:
    """One unit, as ``pdocs.units()`` would have parsed it."""
    return pdocs.Unit(covers=covers, stamp=stamp, status=status,
                      stale_since=stale_since, body=body)


# --- the title --------------------------------------------------------------------


def test_the_title_is_the_first_level_one_heading():
    assert pdocs.title("# The queue\n\nIt holds Tasks.\n", "docs/x.md") == \
        "The queue"
    assert pdocs.title("Intro prose.\n\n# Later\n", "docs/x.md") == "Later"


def test_a_unit_with_no_level_one_heading_is_titled_by_its_path():
    assert pdocs.title("## Only a level two\n", "docs/x.md") == "docs/x.md"
    assert pdocs.title("", "docs/x.md") == "docs/x.md"
    assert pdocs.title(None, "docs/x.md") == "docs/x.md"


def test_a_hash_inside_fenced_code_is_not_a_heading():
    """A shell comment is not the unit's title, and neither is its prose."""
    body = "```sh\n# not the title\n```\n\n# The real one\n"

    assert pdocs.title(body, "docs/x.md") == "The real one"
    assert pdocs.title("~~~\n# still not\n~~~\n", "docs/x.md") == "docs/x.md"


# --- the link targets -------------------------------------------------------------


def test_the_targets_are_in_order_deduplicated_and_stripped():
    body = ("See [the queue](../tasks.md), then [again](../tasks.md#claims),"
            " and [search](search.md?q=arch).\n")

    assert pdocs.link_targets(body) == ["../tasks.md", "search.md"]


def test_an_anchor_stripping_to_nothing_is_no_target():
    assert pdocs.link_targets("[top](#top)\n") == []


def test_a_bare_url_a_reference_definition_and_code_contribute_nothing():
    body = ("A bare https://example.test/x is prose, <https://example.test/y> is"
            " an autolink, and [the reference][ref] is defined below.\n\n"
            "A link in code stays code: `[x](inside.md)`.\n\n"
            "```\n[a](fenced.md)\n```\n\n"
            "[ref]: https://example.test/ref\n")

    assert pdocs.link_targets(body) == []


def test_a_reference_link_and_its_definition_contribute_nothing():
    """Only an inline link is a target: a reference is a label and a definition."""
    body = ("[the reference][ref] and [a shortcut], defined below.\n\n"
            "[ref]: ../queue.md \"The Queue\"\n"
            "[a shortcut]: ../board.md\n")

    assert pdocs.link_targets(body) == []


# --- the recording ----------------------------------------------------------------


def test_the_recording_carries_the_units_own_text_and_its_own_declaration():
    record = pdocs.recorded(unit("# A module\n\nSee [b](../b.md).\n"),
                            "docs/a.md", "a1b2c3")

    assert set(record) == RECORD_KEYS
    assert record["title"] == "A module"
    assert record["body"] == "# A module\n\nSee [b](../b.md).\n"
    assert record["links"] == ["../b.md"]
    assert record["truncated"] is False
    assert record["read_commit"] == "a1b2c3"


def test_the_recording_decides_nothing_a_stamp_owns():
    """The status, the stamp and the stale-since Task are the unit's own words."""
    loaded = unit("body\n", status="stale", stale_since=7, stamp="b" * 64)
    record = pdocs.recorded(loaded, "docs/a.md", "a1b2c3")

    assert (record["status"], record["stale_since"], record["stamp"]) == \
        ("stale", 7, "b" * 64)
    # ... and the unit itself is untouched: a frozen value, not a rewritten one.
    assert (loaded.status, loaded.stale_since, loaded.stamp) == \
        ("stale", 7, "b" * 64)


def test_a_body_over_the_limit_is_cut_and_the_cut_is_declared():
    body = "x" * (pdocs.BODY_LIMIT + 10)
    record = pdocs.recorded(unit(body), "docs/a.md", "a1b2c3")

    assert record["truncated"] is True
    assert len(record["body"]) == pdocs.BODY_LIMIT
    assert record["body"] == body[:pdocs.BODY_LIMIT]


def test_a_body_under_the_limit_is_recorded_byte_for_byte():
    body = "# small\n\n" + "x" * 10
    record = pdocs.recorded(unit(body), "docs/a.md", "a1b2c3")

    assert record["truncated"] is False
    assert record["body"] == body


def test_a_unit_with_no_body_records_an_empty_one_and_its_path_as_title():
    record = pdocs.recorded(unit(""), "docs/a.md", None)

    assert record["body"] == "" and record["title"] == "docs/a.md"
    assert record["links"] == [] and record["read_commit"] is None


def test_the_rules_read_no_file_and_no_database():
    """Pure: the same unit records the same bytes, twice, with nothing opened.

    The functions take the text they judge, so a body is judged with no tree on
    disk to read — which is what lets the pass record what it already parsed.
    """
    loaded = unit("# A module\n\nSee [b](../b.md).\n")
    first = pdocs.recorded(loaded, "docs/a.md", "a1b2c3")
    second = pdocs.recorded(loaded, "docs/a.md", "a1b2c3")

    assert first == second
    for name in ("title", "link_targets", "recorded"):
        assert callable(getattr(pdocs, name))


# --- the migration ----------------------------------------------------------------


def test_the_migration_adds_the_columns_and_the_generated_search_column():
    sql = MIGRATION.read_text(encoding="utf-8")

    for column in RECORDED_COLUMNS:
        assert f"ADD COLUMN {column} " in sql, column
    assert GENERATED_COLUMN in sql
    assert "GENERATED ALWAYS AS" in sql and "STORED" in sql
    assert "to_tsvector('simple'" in sql, "the index's configuration is pinned"
    assert "USING gin" in sql


def test_the_migration_grants_nothing():
    """The grants stay ``0006_docs.sql``'s: no role gains anything here."""
    sql = MIGRATION.read_text(encoding="utf-8")

    assert "GRANT" not in sql
    assert "REVOKE" not in sql


def test_the_schema_version_moves_with_the_migration():
    # Later migrations keep raising the constant, so what this asserts is the
    # property and not the number: the migration is present and the constant
    # still names the newest one.
    assert db.EXPECTED_SCHEMA_VERSION == 72
    versions = sorted(p.name for p in db.MIGRATIONS_DIR.glob("*.sql"))
    assert MIGRATION.name in versions
    assert versions[-1].startswith(f"{db.EXPECTED_SCHEMA_VERSION:04d}_")


def test_the_queue_carries_the_columns_and_the_index(conn):
    columns = {
        name: (data_type, generated)
        for name, data_type, generated in conn.execute(
            "SELECT column_name, data_type, is_generated"
            " FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'doc_units'"
        ).fetchall()
    }

    assert RECORDED_COLUMNS <= set(columns)
    assert columns["title"][0] == "text" and columns["body"][0] == "text"
    assert columns["links"][0] == "jsonb"
    assert columns["truncated"][0] == "boolean"
    assert columns["read_at"][0] == "timestamp with time zone"
    assert columns[GENERATED_COLUMN] == ("tsvector", "ALWAYS"), columns

    definitions = [row[0] for row in conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'"
        " AND tablename = 'doc_units'").fetchall()]
    assert any("gin" in definition and GENERATED_COLUMN in definition
               for definition in definitions), definitions


def test_the_schema_the_tests_run_against_is_the_expected_version(conn):
    assert db.schema_version(conn) == db.EXPECTED_SCHEMA_VERSION == 72


# --- the record read from the default branch's head ------------------------------
#
# ``outline_refresh.record_docs`` writes one row per unit of a clean export of a
# default-branch head; these tests hand it a tree of their own.


def _project(conn, slug="docs") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, docs_enabled, docs_dir)"
        " VALUES (%s, %s, %s, true, 'docs') RETURNING id",
        (slug, "tommy", f"{slug}-repo")).fetchone()[0]


def _task(conn, project_id) -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]


def _row(conn, project_id, path) -> dict:
    row = conn.execute(
        "SELECT path, status, stale_since_task, stamp, title, body, links,"
        " truncated, read_commit FROM doc_units"
        " WHERE project_id = %s AND path = %s", (project_id, path)).fetchone()
    names = ("path", "status", "stale_since_task", "stamp", "title", "body",
             "links", "truncated", "read_commit")
    return dict(zip(names, row)) if row is not None else {}


def _tree(root: Path, units: dict, sources=None) -> Path:
    """A tree holding ``units`` (path -> Unit) and the files they cover."""
    for path, text in (sources or {"src/a.py": "a\n", "src/b.py": "b\n"}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    for path, loaded in units.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(pdocs.render_unit(loaded), encoding="utf-8")
    return root


def _fresh(tree_root: Path, body: str, covers=("src/a.py",)) -> pdocs.Unit:
    """A unit whose stamp is the one of what it covers in ``tree_root``."""
    _tree(tree_root, {})
    return unit(body, covers=covers, stamp=pdocs.stamp(tree_root, covers))


def test_the_record_holds_every_unit_of_the_head_with_its_own_declaration(conn, tmp_path):
    """A unit the front matter calls stale stays stale with the Task it names;
    a fresh one is recorded fresh with its own stamp."""
    project_id = _project(conn)
    earlier = _task(conn, project_id)
    conn.commit()
    current = _fresh(tmp_path, "# Current\n\nIt adds.\n")
    flagged = unit("# Moved\n\nThe code it covers changed.\n", covers=("src/b.py",),
                   stamp="f" * 64, status="stale", stale_since=earlier)
    tree = _tree(tmp_path, {"docs/a.md": current, "docs/b.md": flagged})

    assert outline_refresh.record_docs(conn, project_id, tree, "docs", "c0ffee") == \
        ["docs/a.md", "docs/b.md"]

    kept = _row(conn, project_id, "docs/a.md")
    assert kept["status"] == "fresh" and kept["stale_since_task"] is None
    assert kept["stamp"] == current.stamp and kept["title"] == "Current"
    assert kept["read_commit"] == "c0ffee" and kept["truncated"] is False
    moved = _row(conn, project_id, "docs/b.md")
    assert moved["status"] == "stale" and moved["stale_since_task"] == earlier
    assert moved["stamp"] == flagged.stamp and moved["body"] == flagged.body


def test_the_record_holds_the_globs_each_unit_covers(conn, tmp_path):
    """The Planner's filing tools read which new paths no unit covers from
    this column; it is written from the unit's own front matter."""
    project_id = _project(conn)
    conn.commit()
    both = _fresh(tmp_path, "# Both\n", covers=("src/a.py", "src/b.py"))
    tree = _tree(tmp_path, {"docs/both.md": both})

    outline_refresh.record_docs(conn, project_id, tree, "docs", "c0ffee")

    covers = conn.execute(
        "SELECT covers FROM doc_units WHERE project_id = %s AND path = %s",
        (project_id, "docs/both.md")).fetchone()[0]
    assert covers == ["src/a.py", "src/b.py"]


def test_the_covers_column_is_text_and_empty_until_a_unit_is_read(conn):
    sql = (db.MIGRATIONS_DIR / "0072_doc_unit_covers.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN covers text[]" in sql
    assert "GRANT" not in sql
    column = conn.execute(
        "SELECT data_type, is_nullable FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'doc_units'"
        " AND column_name = 'covers'").fetchone()
    assert column == ("ARRAY", "YES")


def test_a_task_the_queue_does_not_hold_is_not_named_by_a_row(conn, tmp_path):
    project_id = _project(conn)
    conn.commit()
    loaded = unit("# x\n", stamp="f" * 64, status="stale", stale_since=999999)
    tree = _tree(tmp_path, {"docs/a.md": loaded})

    outline_refresh.record_docs(conn, project_id, tree, "docs", "c0ffee")

    row = _row(conn, project_id, "docs/a.md")
    assert row["status"] == "stale" and row["stale_since_task"] is None


def test_the_recording_carries_no_front_matter(conn, tmp_path):
    """What is recorded is the unit's body, never its front matter."""
    project_id = _project(conn)
    conn.commit()
    tree = _tree(tmp_path, {"docs/a.md": _fresh(tmp_path, "# Title\n\nBody only.\n")})

    outline_refresh.record_docs(conn, project_id, tree, "docs", "c0ffee")

    row = _row(conn, project_id, "docs/a.md")
    assert row["body"] == "# Title\n\nBody only.\n"
    assert "covers:" not in row["body"] and "stamp:" not in row["body"]
    assert row["status"] == "fresh" and row["stale_since_task"] is None


def test_the_recorded_text_is_what_the_database_s_own_search_matches(conn, tmp_path):
    """The panel's search reads this column; the matching is PostgreSQL's, not ours."""
    project_id = _project(conn)
    conn.commit()
    tree = _tree(tmp_path, {
        "docs/a.md": unit("# Claims and leases\n\nThe claim is one statement.\n"),
        "docs/b.md": unit("# The board\n\nEvery Task with its state.\n")})
    outline_refresh.record_docs(conn, project_id, tree, "docs", "c0ffee")

    found = [row[0] for row in conn.execute(
        "SELECT path FROM doc_units WHERE project_id = %s"
        " AND search @@ websearch_to_tsquery('simple', %s) ORDER BY path",
        (project_id, "statement")).fetchall()]

    assert found == ["docs/a.md"]


def test_the_upserts_update_a_row_instead_of_duplicating_it(conn, tmp_path):
    """One row per (project, path): a second head moves the text, never the count."""
    project_id = _project(conn)
    conn.commit()
    first = _tree(tmp_path / "one", {"docs/a.md": unit("# Before\n\nOld text.\n")})
    second = _tree(tmp_path / "two", {"docs/a.md": unit("# After\n\nNew text.\n")})

    outline_refresh.record_docs(conn, project_id, first, "docs", "c1")
    outline_refresh.record_docs(conn, project_id, second, "docs", "c2")

    rows = conn.execute("SELECT path FROM doc_units WHERE project_id = %s",
                        (project_id,)).fetchall()
    assert [row[0] for row in rows] == ["docs/a.md"]
    assert _row(conn, project_id, "docs/a.md")["body"] == "# After\n\nNew text.\n"
    assert _row(conn, project_id, "docs/a.md")["read_commit"] == "c2"


def test_no_task_writes_a_row():
    """The Scheduler's pass and a docs Task write no row: the record is the
    default branch's."""
    source = Path(carry.__file__).read_text(encoding="utf-8")
    assert "INSERT INTO doc_units" not in source
