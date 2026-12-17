"""tests/test_starter_planner.py — the Planner while a starter pull request waits.

A project whose starter pull request is not merged works as one without the
sections whose files are missing, and the Planner sees it that way: it cannot
file a Docs Task or name a new Documentation Unit while documentation waits —
refused with the reason, as for a project without documentation — and
``list_projects`` says that the section waits rather than that it is on. Once
the builder has read the files on the default branch, both work as before. A
project that never asked is not touched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import planner_tools, starter  # noqa: E402
from test_planner_tools import (  # noqa: E402
    NEW_UNIT,
    VALID_INTENT,
    answer_of,
    as_owner,
    filing_problems,
    make_project,
)

SLUG = "waiting-shop"
WAITS = planner_tools.STARTER_WAITS


def _asked(conn, project_id, *, docs_present=None, model_present=None) -> None:
    as_owner(conn)
    starter.request(conn, project_id)
    if docs_present is not None:
        conn.execute("UPDATE starter_pulls SET read_commit = 'a', docs_present = %s,"
                      " model_present = %s WHERE project_id = %s",
                      (docs_present, model_present, project_id))
    conn.commit()


def _docs_task(conn) -> list:
    return filing_problems(conn, "create_task", {
        "project": SLUG, "kind": "docs", "title": "t", "body": "b",
        "units": [{"path": "docs/a.md", "covers": ["src/**"]}]})


def _new_unit(conn) -> list:
    return filing_problems(conn, "preview_task", {
        "project": SLUG, **VALID_INTENT, "new_doc_units": [NEW_UNIT]})


def test_a_docs_task_is_refused_while_documentation_waits(conn):
    project_id = make_project(conn, SLUG, docs=True, architecture=True)
    _asked(conn, project_id)

    problems = _docs_task(conn)

    assert any(f"project {SLUG!r} waits for its starter pull request" in problem
               and "documentation is off until the owner merges it" in problem
               for problem in problems), problems
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_a_new_unit_is_refused_while_documentation_waits(conn):
    project_id = make_project(conn, SLUG, docs=True, architecture=True)
    _asked(conn, project_id)

    assert _new_unit(conn) == [
        f"`new_doc_units`: project {SLUG!r} waits for its starter pull request, so"
        f" documentation is off until the owner merges it and no docs Worker would"
        f" write a new unit"]


def test_both_are_filed_once_the_files_were_read_on_the_default_branch(conn):
    project_id = make_project(conn, SLUG, docs=True, architecture=True)
    _asked(conn, project_id, docs_present=True, model_present=True)

    assert _new_unit(conn) == []
    assert not any("starter pull request" in problem for problem in _docs_task(conn))


def test_only_the_section_still_missing_waits(conn):
    project_id = make_project(conn, SLUG, docs=True, architecture=True)
    _asked(conn, project_id, docs_present=True, model_present=False)

    assert _new_unit(conn) == []
    entry = answer_of(conn, "list_projects")["projects"][0]
    assert entry["docs"] is True and entry["architecture"] == WAITS


def test_list_projects_says_a_section_waits_rather_than_that_it_is_on(conn):
    project_id = make_project(conn, SLUG, docs=True, architecture=True)
    make_project(conn, "never-asked", docs=True, architecture=True)
    _asked(conn, project_id)

    by_slug = {entry["slug"]: entry
               for entry in answer_of(conn, "list_projects")["projects"]}

    assert by_slug[SLUG]["docs"] == WAITS
    assert by_slug[SLUG]["architecture"] == WAITS
    assert WAITS == "waits for its starter pull request"
    # A project that never asked is listed as it always was.
    assert by_slug["never-asked"]["docs"] is True
    assert by_slug["never-asked"]["architecture"] is True
    json.dumps(by_slug)  # the answer stays plain JSON
