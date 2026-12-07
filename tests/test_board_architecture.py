"""tests/test_board_architecture.py — the architecture board tool.

The Planner reads Architecture Snapshots only through the read-only
``architecture`` tool in ``board_mcp``, under a role that may select them and
nothing more.

The tool is a reader and nothing else: it calls no service, reads no repository,
writes no row and decides nothing. It answers from the **latest valid** snapshot
of an opted-in project — the systems and containers with their ``tomsquad.paths``,
an element's neighbourhood, or the elements covering a path — caps its answer at
``ANSWER_LIMIT`` between elements, scans every description through ``textscan``,
and says plainly when the model is missing or broken rather than answering from a
stale one silently. ``board_status`` reports each project's snapshot status.

The schema is asserted inside the JSON Schema subset an MCP client accepts, by
the board's own rule (``test_board_mcp.assert_inside_supported_subset``) rather than
assumed. The role's lock is asserted as the role itself, never as the owner.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture, board_mcp  # noqa: E402
from _support import _release_debug_sink, _reset_sink  # noqa: E402,F401
from test_board_mcp import (  # noqa: E402
    as_owner,
    assert_inside_supported_subset,
    call,
    no_database,
    planner_factory,
    text_of,
)

#: The statuses a snapshot can hold.
STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")


# ---------------------------------------------------------------------------
# The model: one system with two containers, a person and a second system
# ---------------------------------------------------------------------------


def parsed_document() -> dict:
    """The parsed-workspace document the service answers, shaped as the client reads it."""
    return {
        "id": 1,
        "name": "Demo",
        "model": {
            "people": [{
                "id": 1, "name": "User", "description": "A user", "properties": {},
                "relationships": [{"id": 9, "description": "Uses", "technology": "HTTPS",
                                   "sourceId": 1, "destinationId": 2}],
            }],
            "softwareSystems": [{
                "id": 2, "name": "Demo System", "description": "The system",
                "properties": {"tomsquad.paths": "app/**, lib/*.py"},
                "relationships": [{"id": 10, "description": "Sends mail",
                                   "technology": "SMTP",
                                   "sourceId": 2, "destinationId": 3}],
                "containers": [{
                    "id": 4, "name": "Web", "technology": "Python",
                    "description": "The web app", "properties": {},
                    "relationships": [{"id": 11, "description": "Reads and writes",
                                       "technology": "SQL",
                                       "sourceId": 4, "destinationId": 5}],
                }, {
                    "id": 5, "name": "Database", "technology": "PostgreSQL",
                    "description": "The store", "properties": {},
                }],
            }, {
                "id": 3, "name": "Mail Service", "technology": "SMTP",
                "description": "Sends the mail",
                "properties": {"tomsquad.paths": "mail/**"},
            }],
        },
    }


def a_graph() -> dict:
    """The normalised graph of :func:`parsed_document`, as the snapshot stores it."""
    return architecture.normalise(parsed_document()).to_json()


def many_systems_graph(count: int = 400) -> dict:
    """A graph whose default summary cannot fit in ``ANSWER_LIMIT`` bytes."""
    document = {"model": {"softwareSystems": [
        {"id": number, "name": f"System {number:03d}", "technology": "T",
         "description": "x" * 120, "properties": {}}
        for number in range(1, count + 1)
    ]}}
    return architecture.normalise(document).to_json()


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def an_opted_in_project(conn, slug: str, *, enabled: bool = True) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, architecture_enabled,"
        " architecture_path) VALUES (%s, 'tommy', %s, %s, %s) RETURNING id",
        (slug, f"{slug}-repo", enabled,
         "docs/architecture/workspace.dsl" if enabled else None)).fetchone()[0]
    conn.commit()
    return project_id


def a_task(conn, project_id: int) -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 't', 'a', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]


def a_snapshot(conn, project_id: int, *, status: str = "valid", graph=None,
               commit: str = "c0ffee123456", errors: str | None = None,
               epoch: int = 1) -> int:
    """One insert-only snapshot row, exactly as it is written."""
    task_id = a_task(conn, project_id)
    snapshot_id = conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " dsl_sha256, status, graph, errors)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s) RETURNING id",
        (project_id, task_id, epoch, commit,
         "0" * 64 if status != "absent" else None,
         status, json.dumps(graph) if graph is not None else None, errors),
    ).fetchone()[0]
    conn.commit()
    return snapshot_id


def answer_text(conn, **args) -> tuple[str, bool]:
    result = call(planner_factory(conn), "architecture", **args)
    return text_of(result), bool(result["isError"])


# ---------------------------------------------------------------------------
# The tool and its schema (the supported subset)
# ---------------------------------------------------------------------------


def architecture_schema() -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, no_database)
    schemas = {tool["name"]: tool["inputSchema"]
               for tool in response["result"]["tools"]}
    return schemas["architecture"]


def test_tools_list_includes_architecture_with_its_arguments():
    """The Planner discovers the tool and the arguments it accepts."""
    schema = architecture_schema()
    assert schema["type"] == "object"
    assert schema["required"] == ["project"]
    assert set(schema["properties"]) == {"project", "element", "path", "depth"}

    depth = schema["properties"]["depth"]
    assert depth["type"] == "integer"
    assert depth["enum"] == list(range(1, architecture.MAX_DEPTH + 1))


def test_the_architecture_schema_stays_inside_the_harness_supported_subset():
    """An MCP client validates arguments against this schema.

    The same walker the board's own test uses: a keyword outside the subset is refused
    when the tool registers, which would break the tool in the deployed seam.
    """
    assert_inside_supported_subset(architecture_schema())


# ---------------------------------------------------------------------------
# The summary: systems and containers, counts, commit and age
# ---------------------------------------------------------------------------


def test_the_summary_lists_systems_and_containers_with_paths_and_counts(conn):
    project_id = an_opted_in_project(conn, "arch-summary")
    a_snapshot(conn, project_id, graph=a_graph(), commit="abcdef1234567890")

    text, is_error = answer_text(conn, project="arch-summary")

    assert is_error is False, text
    # Every system and container, with its name, technology and paths.
    for name in ("Demo System", "Mail Service", "Web", "Database"):
        assert name in text, name
    assert "softwareSystem" in text and "container" in text
    assert "Python" in text and "PostgreSQL" in text and "SMTP" in text
    assert "app/**" in text and "lib/*.py" in text and "mail/**" in text
    # The counts, the snapshot's commit and its age.
    assert "5 elements" in text and "3 relationships" in text
    assert "abcdef123456" in text
    assert "old" in text


def test_the_summary_carries_the_description_of_each_element(conn):
    """A description is what makes an element's name usable to the Planner."""
    project_id = an_opted_in_project(conn, "arch-desc")
    a_snapshot(conn, project_id, graph=a_graph())

    text, is_error = answer_text(conn, project="arch-desc")

    assert is_error is False
    assert "The web app" in text and "The store" in text


# ---------------------------------------------------------------------------
# element and path
# ---------------------------------------------------------------------------


def test_an_element_gives_its_neighbourhood_to_the_requested_depth(conn):
    project_id = an_opted_in_project(conn, "arch-element")
    a_snapshot(conn, project_id, graph=a_graph())

    shallow, is_error = answer_text(conn, project="arch-element", element="User",
                                    depth=1)
    assert is_error is False, shallow
    assert "User" in shallow and "Demo System" in shallow
    assert "Mail Service" not in shallow
    assert "Uses" in shallow and "HTTPS" in shallow
    assert "1 relationship" in shallow

    deep, is_error = answer_text(conn, project="arch-element", element="User",
                                 depth=2)
    assert is_error is False, deep
    assert "Mail Service" in deep
    assert "Sends mail" in deep and "SMTP" in deep
    assert "2 relationships" in deep


def test_an_element_may_be_named_by_its_id(conn):
    project_id = an_opted_in_project(conn, "arch-id")
    a_snapshot(conn, project_id, graph=a_graph())

    text, is_error = answer_text(conn, project="arch-id", element="4")

    assert is_error is False, text
    assert "Web" in text and "Database" in text
    assert "Reads and writes" in text and "SQL" in text


def test_a_path_answers_with_covering_then_one_hop(conn):
    project_id = an_opted_in_project(conn, "arch-path")
    a_snapshot(conn, project_id, graph=a_graph())

    text, is_error = answer_text(conn, project="arch-path", path="app/main.py")

    assert is_error is False, text
    # covering(): Demo System holds app/**; its one-hop neighbourhood adds the
    # person that uses it and the system it sends mail to.
    assert "Demo System" in text and "User" in text and "Mail Service" in text
    assert "Web" not in text  # a container is not a one-hop relation of the system
    assert "Uses" in text and "Sends mail" in text


def test_an_unknown_element_or_an_uncovered_path_is_a_one_line_answer(conn):
    project_id = an_opted_in_project(conn, "arch-missing")
    a_snapshot(conn, project_id, graph=a_graph())

    element, is_error = answer_text(conn, project="arch-missing", element="Nope")
    assert is_error is False, element
    assert "\n" not in element and "Nope" in element

    path, is_error = answer_text(conn, project="arch-missing",
                                 path="src/nothing.py")
    assert is_error is False, path
    assert "\n" not in path and "src/nothing.py" in path


# ---------------------------------------------------------------------------
# Missing and broken models: the Planner must be told which
# ---------------------------------------------------------------------------


def test_a_project_not_opted_in_says_so(conn):
    an_opted_in_project(conn, "arch-off", enabled=False)

    text, is_error = answer_text(conn, project="arch-off")

    assert is_error is False, text
    assert "arch-off" in text and "not opted" in text


@pytest.mark.parametrize("status", ("invalid", "refused", "unavailable", "absent"))
def test_no_valid_snapshot_reports_the_latest_status_and_errors(conn, status):
    project_id = an_opted_in_project(conn, "arch-broken")
    a_snapshot(conn, project_id, status=status,
               errors="Expected: person <name> at line 3")

    text, is_error = answer_text(conn, project="arch-broken")

    assert is_error is False, text
    assert "no valid" in text
    assert status in text
    assert "Expected: person <name>" in text


def test_a_valid_snapshot_older_than_a_later_invalid_one_is_returned_with_a_warning(conn):
    """The Planner learns the model is broken rather than receiving it silently."""
    project_id = an_opted_in_project(conn, "arch-stale")
    a_snapshot(conn, project_id, status="valid", graph=a_graph(), commit="aaaa11112222")
    a_snapshot(conn, project_id, status="invalid", errors="Expected: workspace")

    text, is_error = answer_text(conn, project="arch-stale")

    assert is_error is False, text
    assert "Demo System" in text  # the latest valid snapshot's graph
    assert "aaaa11112222" in text
    assert "latest" in text and "invalid" in text
    assert "Expected: workspace" in text


def test_a_project_that_has_opted_in_with_no_snapshot_says_so(conn):
    an_opted_in_project(conn, "arch-empty")

    text, is_error = answer_text(conn, project="arch-empty")

    assert is_error is False, text
    assert "no Architecture Snapshot" in text


def test_an_unknown_project_is_a_one_line_error(conn):
    result = call(planner_factory(conn), "architecture", project="no-such-project")
    assert result["isError"] is True
    assert "no-such-project" in text_of(result)
    assert "\n" not in text_of(result)


# ---------------------------------------------------------------------------
# The cap and the scan
# ---------------------------------------------------------------------------


def test_the_answer_is_capped_between_elements_with_a_trailing_line(conn):
    project_id = an_opted_in_project(conn, "arch-cap")
    a_snapshot(conn, project_id, graph=many_systems_graph())

    text, is_error = answer_text(conn, project="arch-cap")

    assert is_error is False, text
    assert len(text.encode("utf-8")) <= architecture.ANSWER_LIMIT
    assert "capped at" in text
    lines = text.splitlines()
    element_lines = [line for line in lines if line.startswith("- softwareSystem ")]
    assert element_lines, text
    # Cut between elements: every line that is there is a whole element.
    assert all(line.endswith("x" * 120) for line in element_lines)


def test_descriptions_pass_through_textscan_before_they_are_returned(conn):
    """Model-authored text never reaches the Planner unscanned."""
    project_id = an_opted_in_project(conn, "arch-scan")
    graph = a_graph()
    for element in graph["elements"]:
        if element["name"] == "Web":
            element["description"] = "The web\u200bapp <!-- hidden -->"
    a_snapshot(conn, project_id, graph=graph)

    text, is_error = answer_text(conn, project="arch-scan")

    assert is_error is False, text
    assert "\u200b" not in text
    assert "The webapp" in text


# ---------------------------------------------------------------------------
# The Planner's role is the lock
# ---------------------------------------------------------------------------


def test_the_planner_role_reads_the_snapshots_and_cannot_write_them(conn):
    project_id = an_opted_in_project(conn, "arch-roles")
    a_snapshot(conn, project_id, graph=a_graph())

    # The tool works under the role, and the role itself may select.
    text, is_error = answer_text(conn, project="arch-roles")
    assert is_error is False, text

    conn.execute("SET ROLE tomsquad_planner")
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()

    writes = (
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " status) VALUES (%s, %s, 1, 'x', 'valid')",
        "UPDATE architecture_snapshots SET status = 'valid'",
        "DELETE FROM architecture_snapshots",
    )
    for statement in writes:
        params = (project_id, a_task(conn, project_id)) if "%s" in statement else ()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        with pytest.raises(psycopg.Error):
            conn.execute(statement, params)
        conn.rollback()
    as_owner(conn)

    assert conn.execute("SELECT status FROM architecture_snapshots").fetchone()[0] == "valid"


# ---------------------------------------------------------------------------
# board_status gains the snapshot's status
# ---------------------------------------------------------------------------


def test_board_status_reports_the_architecture_snapshot_per_project(conn):
    project_id = an_opted_in_project(conn, "arch-board")
    a_snapshot(conn, project_id, status="valid", graph=a_graph(),
               commit="deadbeef0000")

    result = call(planner_factory(conn), "board_status", project="arch-board")
    assert result["isError"] is False, result
    board = json.loads(text_of(result))

    assert board["architecture"]["status"] == "valid"
    assert board["architecture"]["commit"] == "deadbeef0000"
    assert board["architecture"]["created_at"].startswith("20")


def test_board_status_reports_null_for_a_project_with_no_snapshot(conn):
    an_opted_in_project(conn, "arch-null")

    result = call(planner_factory(conn), "board_status", project="arch-null")
    assert result["isError"] is False, result
    board = json.loads(text_of(result))

    assert board["architecture"] is None
