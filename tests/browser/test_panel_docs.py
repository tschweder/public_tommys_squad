"""tests/browser/test_panel_docs.py — the Docs tab as a wiki.

The docs routes serve a unit and a search over one project; this is the surface a
person uses them on. What only a browser can prove is that
the **rendering** holds: a unit's own text arrives as text and never as markup, a
link between two units is a link a person can click, the search box finds a unit
and its result opens it, the unit is in the address so the back button returns to
the one before it, and a unit the Queue holds no text for says so instead of
drawing an empty page.

Assertions are on **text a person reads, through the accessibility tree** — a
heading, a link by its name, a visible sentence — never ``window.TS``, a view's
internal state or a ``data-`` attribute, for one reason: a test written
against those passes while the screen is blank.

The rows this file reads are the seeded queue's own, and the two units it adds are
written through the shared ``conn`` fixture, so a view can be looking at units
whose text is known. The route's own answer is compared with the page through
the journey driver, as the *Browser pass* contract asks.
"""

from __future__ import annotations

import re

import pytest
from psycopg.types.json import Jsonb

from _support import requires_browser, requires_stack  # noqa: F401
from planner_panel import journey  # noqa: E402

# The two units this file writes, and one that carries a tag as its text.
QUEUE = "docs/queue.md"
BOARD = "docs/board.md"
MARKUP = "docs/markup.md"

QUEUE_TITLE = "The queue, read"
BOARD_TITLE = "The board, read"
MARKUP_TITLE = "Markup, as text"

QUEUE_SENTENCE = "A Task is claimed by one statement."
BOARD_SENTENCE = "Every Task with its state."
TAG = "<script>alert(1)</script>"

QUEUE_BODY = (f"# {QUEUE_TITLE}\n\n{QUEUE_SENTENCE}\n\n- one statement\n- one claim"
              "\n\nSee [the board](board.md) for the other half.\n\n## Claims\n\n"
              "One statement, once.\n")
BOARD_BODY = f"# {BOARD_TITLE}\n\n{BOARD_SENTENCE}\n"
MARKUP_BODY = f"# {MARKUP_TITLE}\n\nA line with `{TAG}` written into it as text.\n"


def seed_units(conn, project_id: int) -> None:
    """Two units whose text is known, and one that carries a tag as its text.

    ``project_id`` is the id ``seeded`` hands out — the seed's own row, not a slug.
    """
    for path, title, body, links in ((QUEUE, QUEUE_TITLE, QUEUE_BODY, ["board.md"]),
                                     (BOARD, BOARD_TITLE, BOARD_BODY, ["queue.md"]),
                                     (MARKUP, MARKUP_TITLE, MARKUP_BODY, [])):
        conn.execute(
            "INSERT INTO doc_units (project_id, path, status, stamp, title, body,"
            " links, truncated, read_commit) VALUES (%s, %s, 'fresh', %s, %s, %s,"
            " %s, false, 'c0ffee')"
            " ON CONFLICT (project_id, path) DO UPDATE SET title = EXCLUDED.title,"
            " body = EXCLUDED.body, links = EXCLUDED.links, read_commit = 'c0ffee'",
            (project_id, path, "a" * 64, title, body, Jsonb(links)))
    conn.commit()


@pytest.fixture
def oracle(panel, seeded):
    """A signed-in ``journey.Journey`` whose ``request`` hands its body back.

    The route's own answer, read by the journey driver, is what the page is compared
    with — never a second HTTP client. ``test_panel_walk.py`` and
    ``test_panel_architecture.py`` keep their own copy of this fixture: a fixture
    is per-file, and the three files read different routes.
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


def open_docs(page, panel, expect, sign_in, open_view, titles):
    """Sign in and click the Docs tab, the way a person does."""
    sign_in(page, panel, expect=expect)
    open_view(page, "docs", expect=expect, headings=titles)


@requires_stack
@requires_browser
def test_the_reader_shows_the_unit_a_person_opens_from_the_table(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """The unit's own text, as the route answered it, and the unit in the address."""
    seed_units(conn, seeded["project"])
    answer = oracle("/api/docs/page",
                    query={"project": oracle.project, "path": QUEUE})
    assert answer["title"] == QUEUE_TITLE, answer

    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-reader", view="docs", control="Docs", text="Reader"):
        page.get_by_role("link", name=QUEUE, exact=True).click()
        expect(page.get_by_role("heading", name=QUEUE_TITLE)).to_be_visible()
        expect(page.get_by_text(QUEUE_SENTENCE, exact=False).first).to_be_visible()
        # The unit is in the address, so a reload and a pasted link land on it.
        assert "#/docs/" in page.url, page.url
        assert "queue" in page.url, page.url
        expect(page.get_by_text("In this unit", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Claims")).to_be_visible()


@requires_stack
@requires_browser
def test_a_link_inside_a_unit_opens_the_unit_it_names(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """A link between two units is a link a person can click, in the panel."""
    seed_units(conn, seeded["project"])
    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-link", view="docs", control="Docs", text="Reader"):
        page.get_by_role("link", name=QUEUE, exact=True).click()
        expect(page.get_by_role("heading", name=QUEUE_TITLE)).to_be_visible()
        # ``exact``: the backlink below the unit is named by its title, and a
        # substring match would resolve to both links (strict mode refuses that,
        # which is how this step first read as a defect of the view).
        page.get_by_role("link", name="the board", exact=True).click()
        expect(page.get_by_role("heading", name=BOARD_TITLE)).to_be_visible()
        expect(page.get_by_text(BOARD_SENTENCE, exact=False)).to_be_visible()
        assert "board" in page.url, page.url
        # The unit that named it is listed as a backlink, and it is a link back.
        expect(page.get_by_role("link", name=QUEUE_TITLE)).to_be_visible()


@requires_stack
@requires_browser
def test_the_search_finds_a_unit_and_its_result_opens_it(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """A word only one unit carries: the box finds it and the result opens it."""
    seed_units(conn, seeded["project"])
    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-search", view="docs", control="Docs", text="Reader"):
        page.get_by_label("Search the documentation of this project").fill("state")
        page.get_by_role("button", name="Search").click()
        result = page.get_by_role("link").filter(has_text=BOARD_TITLE)
        expect(result.first).to_be_visible()
        result.first.click()
        expect(page.get_by_role("heading", name=BOARD_TITLE)).to_be_visible()


@requires_stack
@requires_browser
def test_a_unit_the_queue_holds_no_text_for_says_so(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """A seeded unit has a row and no text: the reader says that, not nothing."""
    units = oracle("/api/docs/units", query={"project": oracle.project})["units"]
    unit = next(row for row in units if row["path"] not in (QUEUE, BOARD, MARKUP))
    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-unrecorded", view="docs", control="Docs", text="Reader"):
        page.get_by_role("link", name=unit["path"], exact=True).click()
        expect(page.get_by_text("The Queue holds no text for this unit yet",
                                exact=False)).to_be_visible()


@requires_stack
@requires_browser
def test_a_unit_that_looks_like_markup_is_shown_as_text(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """``ui.js``'s rule, on a page: a tag a Worker wrote is text, not an element."""
    seed_units(conn, seeded["project"])
    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-markup", view="docs", control="Docs", text="Reader"):
        page.get_by_role("link", name=MARKUP, exact=True).click()
        expect(page.get_by_role("heading", name=MARKUP_TITLE)).to_be_visible()
        expect(page.get_by_text(TAG, exact=False).first).to_be_visible()
        assert page.locator("section[data-view=docs] script").count() == 0, \
            "the tag became an element"


@requires_stack
@requires_browser
def test_the_back_button_returns_to_the_unit_before_it(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """The unit is in the address, so the browser's own back button works."""
    seed_units(conn, seeded["project"])
    open_docs(page, panel, expect, sign_in, open_view, titles)

    with walked("docs-back", view="docs", control="Docs", text="Reader"):
        page.get_by_role("link", name=QUEUE, exact=True).click()
        expect(page.get_by_role("heading", name=QUEUE_TITLE)).to_be_visible()
        page.get_by_role("link", name="the board", exact=True).click()
        expect(page.get_by_role("heading", name=BOARD_TITLE)).to_be_visible()
        page.go_back()
        expect(page.get_by_role("heading", name=QUEUE_TITLE)).to_be_visible()
        expect(page).to_have_url(re.compile(r".*#/docs/.+queue.*", re.IGNORECASE))
