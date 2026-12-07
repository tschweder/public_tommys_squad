"""tests/browser/test_panel_architecture.py — the Architecture
section, as a person reads it.

The route is proved in ``tests/test_architecture_panel.py``; this file proves the
**rendering**: the Docs view shows the latest Architecture Snapshot of an
opted-in project — its status, its counts and the model as Mermaid text in a
read-only block — and a person can read it.

What the page shows is compared with the route's own answer, read by
``planner_panel.journey.Journey`` as the oracle, exactly as
``tests/browser/test_panel_walk.py`` does. The assertions are on **text a
person reads**, never on ``window.TS`` or a ``data-`` attribute; the Mermaid was
rendered by the panel from the snapshot's stored graph, so nothing here reaches
the sealed ``structurizr`` service and the section's own text must
carry the graph's elements.
"""

from __future__ import annotations

import json

import pytest
from _support import requires_browser, requires_stack  # noqa: F401

from planner_panel import journey  # noqa: E402

#: The workspace path the project file names.
WORKSPACE = "docs/architecture/workspace.dsl"

COMMIT = "b" * 40

#: One normalised graph, the shape a snapshot records: a person, a system and a
#: container, with the two relationships between them.
GRAPH = {
    "elements": [
        {"id": 1, "kind": "person", "name": "User", "technology": "",
         "description": "A user", "parent": None, "paths": []},
        {"id": 2, "kind": "softwareSystem", "name": "Demo System",
         "technology": "", "description": "The system", "parent": None,
         "paths": ["app/**"]},
        {"id": 3, "kind": "container", "name": "Web", "technology": "Python",
         "description": "The web app", "parent": 2, "paths": ["app/web/**"]},
    ],
    "relationships": [
        {"source": 1, "destination": 2, "description": "Uses",
         "technology": "HTTPS"},
        {"source": 3, "destination": 2, "description": "part of",
         "technology": ""},
    ],
}


def seed_snapshot(conn, project_id) -> None:
    """Opt the seeded project into the model and record one valid snapshot.

    Written through the queue's own tables, as the Scheduler writes them: the
    panel and the browser only ever read this row.
    """
    conn.execute(
        "UPDATE projects SET architecture_enabled = true, architecture_path = %s"
        " WHERE id = %s", (WORKSPACE, project_id))
    conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch,"
        " commit_sha, dsl_sha256, status, graph, errors, created_at)"
        " VALUES (%s, (SELECT id FROM tasks WHERE project_id = %s"
        " ORDER BY id LIMIT 1), 1, %s, %s, 'valid', %s::jsonb, NULL, now())",
        (project_id, project_id, COMMIT, "d" * 64, json.dumps(GRAPH)))
    conn.commit()


@pytest.fixture
def oracle(panel, seeded):
    """A signed-in ``journey.Journey`` whose ``request`` hands its body back.

    The route's own answer, read by the journey driver, is the oracle the page is
    compared with — never a second HTTP client. The opening steps are the walk's
    first three, because the third is what learns the project slug every later
    query is filtered by. ``tests/browser/test_panel_walk.py`` keeps its own
    copy of this fixture; a fixture is per-file, and the two files read
    different routes.
    """
    driver = journey.Journey(panel.base_url, panel.password)
    report = driver.run(tuple(journey.STEPS[:3]))
    assert report.ok, report.render()
    assert driver.vars.get("project"), report.render()

    def _oracle(path, *, method="GET", query=None, body=None):
        seen = {}

        def capture(payload):
            seen["answer"] = payload
            return None

        result = driver.request(method, path, query=query, body=body,
                                expect=capture)
        assert result.ok, f"the oracle's own request failed: {result}"
        return seen["answer"]

    _oracle.driver = driver
    _oracle.project = driver.vars.get("project")
    return _oracle


@requires_stack
@requires_browser
def test_the_docs_view_shows_the_architecture_snapshot_and_its_mermaid(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """The section's status, counts and Mermaid text are the route's own, and
    the model's elements are on screen — rendered as text, in a read-only block.
    """
    seed_snapshot(conn, seeded["project"])
    sign_in(page, panel, expect=expect)
    open_view(page, "docs", expect=expect, headings=titles)

    answer = oracle(f"/api/projects/{oracle.project}/architecture")
    assert answer["enabled"] is True, answer
    assert answer["status"] == "valid", answer
    assert answer["mermaid"].startswith("flowchart LR"), answer

    with walked("architecture", view="docs", control="Docs", text="Architecture"):
        section = page.locator("section[data-view=docs]")
        expect(section.get_by_text("Architecture", exact=True)).to_be_visible()
        # The status a person reads, and the numbers beside it. Scoped to the
        # Docs view: a bare ``2`` also matches the board's hidden column count.
        expect(section.get_by_text("Valid", exact=True).first).to_be_visible()
        expect(section.get_by_text("Elements", exact=True).first).to_be_visible()
        expect(section.get_by_text(str(answer["elements"]), exact=True).first
               ).to_be_visible()
        expect(section.get_by_text("Relationships", exact=True).first
               ).to_be_visible()
        expect(section.get_by_text(str(answer["relationships"]), exact=True).first
               ).to_be_visible()
        # The Mermaid the panel rendered from the stored graph: read-only, with
        # the copy button, and carrying the model's own elements.
        expect(section.get_by_text("Mermaid — read-only", exact=True)
               ).to_be_visible()
        expect(section.get_by_text("flowchart LR", exact=False).first
               ).to_be_visible()
        for element in ("Demo System", "Web"):
            expect(section.get_by_text(element, exact=False).first).to_be_visible()
        expect(section.get_by_role("button", name="Copy", exact=True)
               ).to_be_visible()


@requires_stack
@requires_browser
def test_the_docs_view_says_so_when_there_is_no_valid_snapshot(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """A refused model is a plain note, never a blank panel and never a 500.

    The route answers ``mermaid`` null and the status's own errors; the view
    reads them out, and the seeded projects that did not opt in show the
    opt-in note instead.
    """
    conn.execute(
        "UPDATE projects SET architecture_enabled = true, architecture_path = %s"
        " WHERE id = %s", (WORKSPACE, seeded["project"]))
    conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch,"
        " commit_sha, dsl_sha256, status, graph, errors, created_at)"
        " VALUES (%s, (SELECT id FROM tasks WHERE project_id = %s"
        " ORDER BY id LIMIT 1), 1, %s, %s, 'invalid', NULL, %s, now())",
        (seeded["project"], seeded["project"], COMMIT, "d" * 64,
         "the parser said no"))
    conn.commit()
    sign_in(page, panel, expect=expect)
    open_view(page, "docs", expect=expect, headings=titles)

    answer = oracle(f"/api/projects/{oracle.project}/architecture")
    assert answer["status"] == "invalid", answer
    assert answer["mermaid"] is None, answer

    with walked("architecture-invalid", view="docs", control="Docs",
                text="No Mermaid export"):
        section = page.locator("section[data-view=docs]")
        expect(section.get_by_text("Invalid", exact=True).first).to_be_visible()
        expect(section.get_by_text(answer["errors"], exact=False).first
               ).to_be_visible()
        expect(section.get_by_text("No Mermaid export", exact=False).first
               ).to_be_visible()


@requires_stack
@requires_browser
def test_the_docs_view_draws_the_model_from_the_snapshots_own_layout(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """The picture a person looks at, drawn by the panel from that graph.

    One box per element and one numbered line per relationship, built as SVG
    nodes from the answer's own layout — and the same model said in words in the
    legend under it, which is what a reader checks the numbers against.
    """
    seed_snapshot(conn, seeded["project"])
    sign_in(page, panel, expect=expect)
    open_view(page, "docs", expect=expect, headings=titles)

    answer = oracle(f"/api/projects/{oracle.project}/architecture")
    assert answer["diagram"], answer
    assert len(answer["diagram"]["nodes"]) == len(GRAPH["elements"])

    with walked("architecture-diagram", view="docs", control="Docs",
                text="The model, drawn"):
        section = page.locator("section[data-view=docs]")
        figure = section.locator("figure.arch-figure")
        expect(figure).to_be_visible()
        expect(figure.locator("svg.arch-diagram")).to_be_visible()
        expect(figure.locator("rect.arch-node")).to_have_count(
            len(GRAPH["elements"]))
        expect(figure.locator("li")).to_have_count(len(GRAPH["relationships"]))
        # What a person reads under the picture, in the model's own words.
        expect(figure.get_by_text("User → Demo System", exact=False).first
               ).to_be_visible()
        expect(figure.get_by_text("part of", exact=False).first).to_be_visible()
