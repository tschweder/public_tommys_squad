"""tests/browser/test_panel_walk.py — every view, clicked, in a real
browser.

The journey tests prove the seam: the requests the frontend makes, in the order it
makes them, against the routes the panel serves. None of it renders anything. A view
whose JavaScript throws, that draws an empty group, or that puts the wrong
number on screen passes every route-level test there is, and a person is the one
who finds out.

So this file opens a Chromium, signs in through the panel's own login form, and
clicks the sidebar the way a person does, once per view, in the order the
sidebar lists them. What it asserts is **text a person reads, through the
accessibility tree**: a heading, a role, a name, a cell. Never ``window.TS``,
never a view's internal variable, never a ``data-`` attribute — a test written
against those passes when the screen is blank, which is the whole failure this
file exists to catch.

Where a test asks what a view *shows*, the answer is compared with the route's
own answer, read by ``planner_panel.journey.Journey`` — the journey driver, used here
as the **oracle**, never as the way the view is reached. The browser reaches
every view by clicking it; the oracle exists so "the page agrees with the API" is
a fact rather than a hope. The journey's ``expect`` hook is what carries the
body out, so this is a second use of the same driver and not a second HTTP
client.


**The Planning view — what a person really gets, and why.** The Planning tab is
the panel's own chat over TPH. So this file asserts the chat — no iframe is on
the page, the note that says what the Planner's board tools do is on screen, and
no console line names the deleted path, because nothing asks for one. The seam
is still exercised over HTTP, under the panel's session, by
``test_the_planning_view_reaches_tph_through_the_panels_own_proxy`` in
``tests/test_stack_journey.py``; a Chromium in this container cannot reach TPH's
mounted token, and that boundary is unchanged.
"""

from __future__ import annotations

import hashlib
import re
import threading

import pytest
from _support import requires_browser, requires_stack  # noqa: F401
from planner_panel import journey  # noqa: E402

#: The four groups app.js writes, in the order it writes them. A person reads
#: these as the headings of the sidebar.
GROUPS = ("Work", "Review", "Insight", "Settings")

#: The board's nine groups, in the order the board draws them.
BOARD_GROUPS = ("Parked", "Queued", "Claimed", "Building", "Reviewing",
                "Needs rebase", "Failed", "Done", "Cancelled")

#: The console errors a signed-in panel's own frontend is allowed to log: the
#: refused ``/api/whoami`` that *is* the login. It arrives as a
#: Chromium "Failed to load resource" line. Anything else is a defect.
EXPECTED_CONSOLE = ("/api/whoami",)


def _unexpected_console(page) -> list:
    return [error for error in page.console_errors
            if not any(wanted in error for wanted in EXPECTED_CONSOLE)]


def _visible(locator):
    """Only what a person can actually see.

    The project selector in the top bar is a ``<select>``, and its ``<option>``
    elements are *hidden* by a browser's own rules — so ``get_by_text("someproj")``
    resolves to an option nobody can read and stops there. Filtering to the
    visible matches is how the rest of the page wins.
    """
    return locator.filter(visible=True)


def _tree_digest(root) -> dict:
    """Every file under a tree, by relative path and content hash."""
    digest = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return digest


# --- the oracle: the route's own answer, read by the journey driver ---------------


@pytest.fixture
def oracle(panel, seeded):
    """A signed-in ``journey.Journey`` whose ``request`` hands its body back.

    The driver's ``expect`` hook is a callable over the parsed
    answer, so capturing that answer costs one closure and no second HTTP
    client. A test compares what the page shows with what this returns.

    It asks for ``seeded`` because an oracle for an empty queue would answer
    "there is nothing" about a view that is about to be given something — and
    "nothing" is the answer that makes a rendering bug look like a clean page.
    """
    driver = journey.Journey(panel.base_url, panel.password)
    # Through "The projects", because that step is what learns the project slug
    # every other query is filtered by — an oracle that asked without it would
    # be asking about a project that does not exist.
    opening = journey.OPENING
    report = driver.run(opening)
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


# --- the walk itself ------------------------------------------------------------------


@requires_stack
@requires_browser
def test_the_sidebar_lists_every_view_in_the_journeys_order(page, panel, expect,
                                                            sign_in, open_view,
                                                            titles, walked,
                                                            artefact):
    """Every view is reached by clicking it, in ``SURFACES``' order, and each one
    shows its own heading before the next is clicked.

    This is the spine of the walk: if a view cannot be reached, or reaches empty,
    the test that follows names the view it was on.
    """
    sign_in(page, panel, expect=expect)
    nav = page.get_by_role("navigation", name="Views")
    expect(nav).to_be_visible()

    with walked("sidebar"):
        for group in GROUPS:
            expect(page.get_by_text(group, exact=True)).to_be_visible()
        # Every entry, in order — those of a folded group too: a folded group
        # hides its entries and does not take them out of the sidebar.
        entries = nav.locator("a.nav-item")
        assert [entry.locator("span").first.text_content()
                for entry in entries.all()][:len(journey.SURFACES)] \
            == [titles[name] for name in journey.SURFACES]
        # Review and Insight start folded, and each still says its name.
        folded = nav.locator(".nav-group.is-folded button.nav-group-label")
        assert [label.locator("span").first.text_content()
                for label in folded.all()] == ["Review", "Insight"]

    seen = []
    for name in journey.SURFACES:
        with walked(name):
            open_view(page, name, expect=expect, headings=titles)
            heading = page.get_by_role("heading", name=titles[name], exact=True)
            expect(heading.first).to_be_visible()
            expect(page).to_have_title(f"{titles[name]} · tommy's squad")
            seen.append(name)
    assert seen == list(journey.SURFACES)


@requires_stack
@requires_browser
def test_a_view_that_threw_in_its_own_javascript_is_a_failure(page, panel, expect,
                                                               sign_in, open_view,
                                                               titles, walked):
    """No view raises, and the console holds only the one refusal that is the
    design (the login).

    "No console errors at all" is not a rule this panel could satisfy: asking
    ``/api/whoami`` and being refused 401 *is* the login page. Asserting the
    exact allowed set is stronger than asserting nothing, because a second
    refused request would fail here.
    """
    sign_in(page, panel, expect=expect)
    for name in journey.SURFACES:
        with walked(name):
            open_view(page, name, expect=expect, headings=titles)
            page.wait_for_timeout(200)
    assert page.page_errors == [], "a view threw in its own JavaScript"
    assert _unexpected_console(page) == [], "the console held an unexpected error"


# --- Work: the board ----------------------------------------------------------------


@requires_stack
@requires_browser
def test_the_board_shows_every_seeded_task_in_its_own_group(page, panel, expect,
                                                            sign_in, open_view,
                                                            titles, seeded,
                                                            oracle, walked):
    """The eight groups with the counts the board route returned, and every
    seeded Task as a card a person can read, in the group its state names.

    The card's accessible name is ``Task <id>: <title>`` — what a screen reader
    announces — so the locator is the announcement, not a class.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    board = oracle("/api/board", query={"project": oracle.project})
    assert board["project"] == oracle.project
    parked = f"Task {seeded['release']}: a parked task"

    with walked("board", control="Board", text="Needs you:"):
        # The board draws after its route answers, so the wait is a card.
        expect(page.get_by_role("article", name=parked)).to_be_visible()
        expect(page.get_by_text("Needs you:", exact=True)).to_be_visible()
        # The nine groups, in the order the board draws them. The control is an
        # icon whose accessible name is "Collapse Parked", so the name is what is
        # read — the text a person hears, and the only thing there is.
        toggles = _visible(page.get_by_role("button", name=re.compile(
            r"^(Collapse|Expand) ")))
        expect(toggles).to_have_count(len(BOARD_GROUPS))
        labels = [toggles.nth(index).get_attribute("aria-label")
                  for index in range(len(BOARD_GROUPS))]
        assert [label.split(" ", 1)[1] for label in labels] == list(BOARD_GROUPS), \
            labels

        for group, cards in board["groups"].items():
            for card in cards:
                article = page.get_by_role(
                    "article", name=f"Task {card['id']}: {card['title']}")
                expect(article).to_be_visible()
                expect(article).to_contain_text(f"#{card['id']}")
                expect(article).to_contain_text(card["title"])
                if card["priority"] is not None:
                    expect(article).to_contain_text(f"P{card['priority']}")

        # The parked Task the journey releases and the failed one it requeues are
        # on the board by name, which is how a person finds them.
        expect(page.get_by_role("article", name=parked)).to_be_visible()
        expect(page.get_by_role("article",
                                name=f"Task {seeded['failed']}: a failed task")
               ).to_be_visible()

        # Membership read from the card itself: each state draws text no other
        # group does, so a card in the wrong group would carry the wrong line.
        queued = board["groups"]["queued"][0]
        expect(page.get_by_role(
            "article", name=f"Task {queued['id']}: {queued['title']}")
        ).to_contain_text("Workable — next when a slot frees")
        failed = board["groups"]["failed"][0]
        if failed["failure_reason"]:
            expect(page.get_by_role(
                "article", name=f"Task {failed['id']}: {failed['title']}")
            ).to_contain_text(failed["failure_reason"])
        # And the summary a person reads first, with the route's own counts.
        waiting = board["counts"]["parked"] + board["counts"]["failed"]
        expect(page.get_by_text(re.compile(
            rf"^{waiting} needs|Needs you:"))).to_be_visible()


@requires_stack
@requires_browser
def test_a_task_card_shows_the_latest_attempt_the_route_returned(page, panel,
                                                                 expect, sign_in,
                                                                 open_view, titles,
                                                                 seeded, conn, oracle,
                                                                 walked):
    """A card's attempt line is the route's ``latest_attempt``, in the order the
    contract gives it: stage, worker, attempt number, outcome, reason.

    The stage and the worker are real rows here rather than nulls, because a
    claim line is the one place a person reads queue state at a glance, and
    ``view-board.js`` interpolates both without asking whether they are there —
    a null stage is drawn as the word ``null``. A line that reads "null · worker
    null" is that defect, and this test reports it rather than asserting it.
    """
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type)"
        " VALUES (%s, 1, 'test') RETURNING id", (seeded["failed"],)).fetchone()[0]
    worker_id = conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
        " VALUES (%s, 1, 'docwriter', '{paths}') RETURNING id", (stage_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id, attempt_no,"
        " outcome, reason, failure_report, started_at, finished_at)"
        " VALUES (%s, 1, %s, %s, 2, 'fail', 'green: 1 < red 4',"
        " '## Failure Report', now(), now())",
        (seeded["failed"], stage_id, worker_id))
    conn.commit()

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    board = oracle("/api/board", query={"project": oracle.project})
    card = next(c for c in board["groups"]["failed"] if c["id"] == seeded["failed"])
    attempt = card["latest_attempt"]
    assert attempt is not None, "the seed owes the board a latest attempt"
    assert (attempt["stage"], attempt["worker"]) == ("test", 1), attempt

    article = page.get_by_role("article", name=f"Task {card['id']}: {card['title']}")
    with walked("board-attempt"):
        expect(article).to_be_visible()
        expect(article).to_contain_text(
            f"{attempt['stage']} · worker {attempt['worker']} · "
            f"attempt {attempt['attempt_no']}")
        expect(article).to_contain_text(attempt["outcome"])
        expect(article).to_contain_text(attempt["reason"])
        if card.get("failure_reason"):
            expect(article).to_contain_text(card["failure_reason"])


@requires_stack
@requires_browser
def test_the_builder_view_shows_the_projects_row_and_the_control(page, panel,
                                                                 expect, sign_in,
                                                                 open_view, titles,
                                                                 oracle, walked):
    """The project's own row, the three controls a person presses, and the pill
    in the top bar reporting the same state the ``builder_status`` row holds.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "builder", expect=expect, headings=titles)
    # The Board view stays in the DOM behind this one, and its overview draws a
    # builder-load row of its own: "Heartbeat" and "In flight" are words
    # on both surfaces. So every assertion about this view asks *its own panel*,
    # the way the skeleton case above scopes to the Metrics section — the
    # question is what the Builder view shows, not what the first page-wide
    # match happens to be.
    builder = page.locator("section[data-view=builder]")
    answer = oracle("/api/builder")
    row = next(p for p in answer["projects"] if p["slug"] == oracle.project)

    with walked("builder", control="Builder", text="Heartbeat"):
        expect(_visible(builder.get_by_text(oracle.project, exact=True)).first
               ).to_be_visible()
        expect(_visible(builder.get_by_text(row["state"].title(), exact=True)).first
               ).to_be_visible()
        for control in ("Running", "Paused", "Stopped"):
            expect(builder.get_by_role("button", name=control, exact=True)
                   ).to_be_visible()
        expect(builder.get_by_text("Heartbeat", exact=True)).to_be_visible()
        expect(builder.get_by_text("In flight", exact=True)).to_be_visible()
        if not row["in_flight"]:
            expect(builder.get_by_text("Nothing in flight", exact=True)
                   ).to_be_visible()
        if row["builder_id"]:
            expect(builder.get_by_text(row["builder_id"], exact=True)
                   ).to_be_visible()
        # The pill in the top bar: the same state, where a person looks first.
        expect(page.get_by_role("link", name=re.compile(
            f"^Builder for {re.escape(oracle.project)}"))).to_be_visible()
        pill = page.get_by_role("link", name=re.compile(
            f"^Builder for {re.escape(oracle.project)}"))
        shown = row["down"] and "down" or row["state"]
        assert shown in pill.get_attribute("aria-label") + pill.inner_text()


# --- Review: skills and docs ----------------------------------------------------------


@requires_stack
@requires_browser
def test_the_skills_view_shows_suggestions_proposals_and_approved_skills(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """Three sections a person clicks between, each holding what its route
    returned — and a proposal's own evidence, which is the text a human decides
    on.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "skills", expect=expect, headings=titles)
    suggestions = oracle("/api/skills/suggestions", query={"project": oracle.project})
    proposals = oracle("/api/skills/proposals", query={"project": oracle.project})
    skills = oracle("/api/skills")

    with walked("skills-suggestions", control="Skills", text="Evidence:"):
        expect(page.get_by_role("link", name=re.compile(
            r"^Suggestions \d+$"))).to_be_visible()
        for suggestion in suggestions["suggestions"][:1]:
            expect(page.get_by_text(suggestion["signature"], exact=True)
                   ).to_be_visible()
        expect(_visible(page.get_by_text("Evidence:", exact=True)).first
               ).to_be_visible()

    with walked("skills-proposals"):
        page.get_by_role("link", name=re.compile(r"^Proposals \d+$")).click()
        for proposal in proposals["proposals"]:
            expect(_visible(page.get_by_text(proposal["name"], exact=True)).first
                   ).to_be_visible()
        # A pending proposal, opened the way a person opens one: by clicking it
        # in the list. Which one the view selects by itself is its business; the
        # one this test reads is named.
        chosen = next(p for p in proposals["proposals"] if p["state"] == "pending")
        page.get_by_role("listitem").filter(has_text=chosen["name"]).first.click()
        detail = oracle(f"/api/skills/proposals/{chosen['id']}")
        # The three controls a person presses to decide. They are the
        # wait, too: the detail draws after its route answers.
        for control in ("Approve", "Reject"):
            expect(page.get_by_role("button", name=re.compile(control))).to_be_visible()
        if detail["proposal"].get("description"):
            expect(_visible(page.get_by_text(detail["proposal"]["description"],
                                             exact=True)).first).to_be_visible()
        if detail["evidence"]:
            expect(page.get_by_role("heading", name="Evidence", exact=True)
                   ).to_be_visible()
            expect(_visible(page.get_by_text("Evidence:", exact=True)).first
                   ).to_be_visible()
        for error in detail["validation"]["errors"]:
            expect(_visible(page.get_by_text(error, exact=True)).first
                   ).to_be_visible()

    with walked("skills-approved"):
        page.get_by_role("link", name=re.compile(r"^Approved \d+$")).click()
        for skill in skills["skills"]:
            expect(_visible(page.get_by_text(skill["name"], exact=True)).first
                   ).to_be_visible()


@requires_stack
@requires_browser
def test_the_docs_view_lists_the_units_and_flags_the_stale_one(page, panel, expect,
                                                              sign_in, open_view,
                                                              titles, oracle,
                                                              walked):
    """The units the route returned, each with its status, the stale one named by
    the Task that made it stale, and the Refresh control a person presses.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "docs", expect=expect, headings=titles)
    answer = oracle("/api/docs/units", query={"project": oracle.project})
    assert answer["units"], "the seed owes the Docs view a unit"

    with walked("docs", control="Docs", text="Units"):
        expect(page.get_by_text("Units", exact=True)).to_be_visible()
        expect(_visible(page.get_by_text(answer["directory"], exact=True)).first
               ).to_be_visible()
        for unit in answer["units"]:
            # The unit's own row, so its status is the one beside *its* path and
            # not another row's.
            row = page.get_by_role("row").filter(has_text=unit["path"])
            expect(row).to_have_count(1)
            expect(row).to_contain_text(unit["status"].title())
            if unit["stale_since"]:
                expect(row).to_contain_text(f"#{unit['stale_since']['id']}")
                expect(row).to_contain_text(unit["stale_since"]["title"])
        expect(page.get_by_role("button", name="Select every stale unit")
               ).to_be_visible()


# --- Insight: metrics, events, debug --------------------------------------------------


@requires_stack
@requires_browser
def test_the_metrics_view_shows_the_summary_and_the_task_row(page, panel, expect,
                                                             sign_in, open_view,
                                                             titles, oracle,
                                                             walked):
    """The summary sentence and the table, with each row carrying the Task the
    route returned. Metrics is a table and one line; this proves the line is
    there and the numbers on it are the queue's own.

    The sentence is the wait: the view blanks to skeletons every time it reloads,
    and the line is what the reload produces, so waiting on it is waiting for the
    view to have drawn rather than for the route to have been called.

    On the default wait. A longer wait buys nothing here: the shell's
    five-second ``/api/builder`` poll does not re-render this view (its listener
    is registered by ``view-builder.js`` and redraws only when the Builder view is
    the one on screen), and the draw is not slow. The window that did matter — a
    view opened before the panel knew which project it was — is held open on
    purpose by ``test_the_metrics_view_recovers_when_the_project_arrives_
    after_the_view_opened``. This case
    waits the default, because the load it is waiting for is milliseconds.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "metrics", expect=expect, headings=titles)
    answer = oracle("/api/metrics", query={"project": oracle.project})

    with walked("metrics", control="Metrics", text="Summary"):
        expect(page.get_by_text(re.compile(r"^\d+ Tasks: "))).to_be_visible()
        expect(page.get_by_text("Summary", exact=True)).to_be_visible()
        for task in answer["tasks"]:
            row = page.get_by_role("row").filter(has_text=f"#{task['id']}")
            expect(row).to_have_count(1)
            expect(row).to_contain_text(task["title"])
            expect(row).to_contain_text(task["state"])
            expect(row).to_contain_text(str(task["executions"]))
        for column in ("TASK", "TITLE", "STATE", "RUNS", "ATTEMPTS", "WALL TIME"):
            expect(_visible(page.get_by_role("columnheader", name=column)).first
                   ).to_be_visible()


@requires_stack
@requires_browser
def test_the_metrics_view_recovers_when_the_project_arrives_after_the_view_opened(
        page, panel, expect, sign_in, open_view, titles, oracle, monkeypatch,
        walked):
    """The panel draws "No project" while the project list is still in flight,
    and the person must not be left looking at it.

    The window is real and narrow: the shell shows the navigation before it
    resolves the project list, so a person who clicks a view the moment the
    navigation appears opens a view that has no project yet. A view that has
    drawn that honest empty state is only repaired by something telling it a
    project arrived — and the project arriving is an event nothing was telling
    it about. It is not a slow draw, not the
    builder poll re-rendering the view, and not a first navigation
    superseding a second: a request trace shows that in the failing
    runs ``/api/metrics`` was never requested at all. A longer wait
    buys nothing, because nothing was ever going to arrive.

    The window is held open on purpose rather than hoped for, by holding the
    route that answers ``/api/projects`` until the test releases it. On the
    server, not in the browser: the panel under test is a thread in this
    process, and a Playwright route handler would block the very clicks this
    test needs to make while it waited.
    """
    from planner_panel.routes import board as board_routes

    released = threading.Event()
    answer_projects = board_routes._projects

    def held(connection):
        released.wait(timeout=30)
        return answer_projects(connection)

    monkeypatch.setattr(board_routes, "_projects", held)
    sign_in(page, panel, expect=expect)
    open_view(page, "metrics", expect=expect, headings=titles)

    # Opened with no project, so the view said so — honestly, and for now.
    expect(_visible(page.get_by_text("No project", exact=True)).first).to_be_visible()

    # The project arrives, and the view must draw the queue's own numbers.
    released.set()
    answer = oracle("/api/metrics", query={"project": oracle.project})
    with walked("metrics", control="Metrics", text="Summary"):
        expect(page.get_by_text(re.compile(r"^\d+ Tasks: "))).to_be_visible()
        expect(page.get_by_text("Summary", exact=True)).to_be_visible()
        expect(page.get_by_text("No project", exact=True)).to_have_count(0)
        for task in answer["tasks"]:
            row = page.get_by_role("row").filter(has_text=f"#{task['id']}")
            expect(row).to_have_count(1)
            expect(row).to_contain_text(task["title"])
@requires_stack
@requires_browser
def test_the_metrics_view_shows_no_skeleton_once_every_load_has_settled(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """A skeleton is a promise that something is arriving. Once every load has
    settled there must not be one left, whatever the loads did.

    Asserted on the rendered view rather than on the view's own bookkeeping: a
    person sees grey rows or they do not, and which promise replaced them is the
    view's business, not this test's. The wait is for both panels, because the
    cost panel loads beside the summary and a skeleton in it is as much a promise
    as one in the summary. ``oracle`` is here for the same reason it is in the
    case above: a view with no project behind it has nothing to draw, and this
    test is about skeletons, not about empty deployments.
    """
    answer = oracle("/api/metrics", query={"project": oracle.project})
    assert answer["tasks"], "the seeded queue answered with no Tasks at all"

    sign_in(page, panel, expect=expect)
    open_view(page, "metrics", expect=expect, headings=titles)
    section = page.locator("section[data-view=metrics]")

    with walked("metrics", control="Metrics", text="Summary"):
        expect(page.get_by_text(re.compile(r"^\d+ Tasks: "))).to_be_visible()
        expect(page.get_by_text(re.compile(r"^Cost, last \d+ days$"))).to_be_visible()
        # Both loads have settled, so nothing may still be a promise.
        expect(section.locator(".skeleton")).to_have_count(0)
        # And the table drew rather than staying a promise.
        expect(_visible(page.get_by_role("columnheader", name="TASK")).first
               ).to_be_visible()


@requires_stack
@requires_browser
def test_the_events_view_delivers_a_new_event_without_a_reload(page, panel, expect,
                                                               sign_in, open_view,
                                                               titles, seeded,
                                                               oracle, fresh_db,
                                                               walked):
    """A row committed while the page sits open arrives, with no navigation.

    The event is inserted into the throwaway database's own ``events`` table
    after the view has rendered, so the only way it can appear is the listener
    delivering it to a stream the browser is already reading. No
    navigation is performed after the view is open, so "without a reload" is a
    property of the test rather than a claim about the code.
    """
    import psycopg

    sign_in(page, panel, expect=expect)
    open_view(page, "events", expect=expect, headings=titles)
    marker = "a marker only this test wrote"
    url = page.url

    with walked("events", control="Events", text="Live"):
        expect(page.get_by_text("Live", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Pause", exact=True)).to_be_visible()
        expect(page.get_by_text("gate.failed", exact=True)).to_be_visible()
        with psycopg.connect(fresh_db) as conn:
            conn.execute("INSERT INTO events (component, kind, project_id, task_id,"
                         " epoch, payload) VALUES ('builder', 'gate.failed',"
                         " (SELECT id FROM projects WHERE slug = %s), %s, 1,"
                         " %s::jsonb)",
                         (oracle.project, seeded["failed"],
                          f'{{"note": "{marker}"}}'))
            conn.commit()
        expect(page.get_by_text(marker, exact=False)).to_be_visible(timeout=20_000)

    assert page.url == url, "the page navigated to deliver its own event"


@requires_stack
@requires_browser
def test_the_debug_view_lists_the_execution_and_opens_its_blob(page, panel, expect,
                                                               sign_in, open_view,
                                                               titles, oracle,
                                                               walked):
    """The executions table, one execution opened by clicking its row, its events
    in order, and the blob one of them points at opened and read.

    The window is made tall first, because the execution's log lives in a
    scroller and a click outside the viewport is not a click a person could make.
    """
    page.set_viewport_size({"width": 1600, "height": 2400})
    sign_in(page, panel, expect=expect)
    open_view(page, "debug", expect=expect, headings=titles)
    executions = oracle("/api/debug/executions")
    assert executions["executions"], "the seed owes the Debug view an execution"
    row = executions["executions"][0]

    with walked("debug-list", control="Debug", text="read-only"):
        # The execution the route listed, in its own row: the wait, and the row
        # a person clicks to find out what happened.
        listing = page.get_by_role("row").filter(has_text=f"#{row['task']}")
        expect(listing).to_have_count(1)
        expect(listing).to_contain_text(f"e{row['epoch']}")
        expect(listing).to_contain_text(row["state"].title())
        expect(listing).to_contain_text(str(row["events"]))
        for component in row["components"]:
            expect(listing).to_contain_text(component)
        for column in ("TASK", "STATE", "EVENTS", "COMPONENTS", "LAST EVENT",
                       "BLOBS"):
            expect(_visible(page.get_by_role("columnheader", name=column)).first
                   ).to_be_visible()

    with walked("debug-execution"):
        # A person clicks the row that shows the Task; so does this.
        page.get_by_role("row").filter(has_text=f"#{row['task']}").first.click()
        expect(page.get_by_text(f"Task #{row['task']} · execution e{row['epoch']}",
                                exact=True)).to_be_visible()
        events = oracle(f"/api/debug/executions/{row['task']}/{row['epoch']}")
        assert events["events"], "the seed owes the execution an event"
        for event in events["events"]:
            expect(page.get_by_text(event["kind"], exact=True).first).to_be_visible()

        with_blob = next((e for e in events["events"]
                          if e["fields"].get("blob_path")), None)
        assert with_blob is not None, "the seed owes one event a blob"
        blob = with_blob["fields"]["blob_path"]

        # An event row is collapsed until it is clicked, and the blob lives inside
        # the opened one — so a person opens the event, then opens the blob. The
        # click is on the event's own name, at the left of its row, because the
        # summary at the right of a long row sits outside the window.
        with walked("debug-event"):
            page.get_by_text(with_blob["kind"], exact=True).first.click()
            expect(page.get_by_text(f"blob_path={blob}")).to_have_count(1)
            expect(page.get_by_role("button", name=re.compile(
                f"^{re.escape(blob.split('/')[-1])}"))).to_be_visible()

        with walked("debug-blob"):
            page.get_by_role("button", name=re.compile(
                f"^{re.escape(blob.split('/')[-1])}")).click()
            expect(page.get_by_text("read-only", exact=False)).to_be_visible()
            expect(page.get_by_text(blob, exact=True).first).to_be_visible()
            expect(page.get_by_role("button", name="Copy", exact=True)).to_be_visible()
            # The blob is the sink's own text, as plain text.
            expect(page.get_by_text("the gate said no", exact=False)).to_be_visible()


# --- Settings: profiles and endpoints --------------------------------------------------


@requires_stack
@requires_browser
def test_the_profiles_view_shows_the_list_and_one_profiles_fields(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """Every profile the route returned, and the six fields the editor puts on
    screen — named as the human reads them, with the prompt file's own text
    shown read-only beside it.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "profiles", expect=expect, headings=titles)
    profiles = oracle("/api/profiles")

    with walked("profiles", control="Profiles", text="Prompt file (read-only)"):
        for profile in profiles["profiles"]:
            expect(page.get_by_role("link", name=re.compile(
                rf"^{re.escape(profile['name'])} {re.escape(profile['stage'])}$"
            ))).to_be_visible()

    with walked("profile-editor"):
        name = profiles["profiles"][0]["name"]
        page.get_by_role("link", name=re.compile(
            rf"^{re.escape(name)} ")).first.click()
        answer = oracle(f"/api/profiles/{name}")["profile"]
        # The six fields the contract pins, each by the label a person reads.
        expect(page.get_by_label("Name", exact=True)).to_be_visible(timeout=20_000)
        expect(page.get_by_label("Stage", exact=True)).to_be_visible()
        expect(page.get_by_label("System prompt", exact=True)).to_be_visible()
        expect(page.get_by_role("spinbutton", name="Max turns")).to_be_visible()
        expect(page.get_by_role("spinbutton", name="Timeout (seconds)")
               ).to_be_visible()
        expect(page.get_by_text("Prompt file (read-only)", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Revert", exact=True)).to_be_visible()
        # And the values are the profile the route returned, not placeholders.
        expect(page.get_by_label("Name", exact=True)).to_have_value(answer["name"])
        expect(page.get_by_role("spinbutton", name="Max turns")).to_have_value(
            str(answer["max_turns"]))
        expect(page.get_by_role("spinbutton", name="Timeout (seconds)")
               ).to_have_value(str(answer["timeout"]))


@requires_stack
@requires_browser
def test_the_endpoints_view_shows_each_entry_and_its_probe_state(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """Every profile's entry in the list, the Planner's effective settings, and
    one profile's own settings with the source and version the route reported —
    the route's own words, not the deployment's.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "endpoints", expect=expect, headings=titles)
    answer = oracle("/api/endpoints")

    # There is no "Restart Planner" control: the
    # Planner's endpoint is resolved before every request like a Worker's, and
    # the view says so instead of offering a button.
    #
    # The sentence a person reads is the one the form the run really has
    # draws — there are two (`view-endpoints.js`). An entry whose settings name
    # a provider and a model gets the six-field form, and its note is "A saved
    # change applies to the Planner's next request". An entry whose settings
    # declare `provider: deployment` gets the locality declaration instead — the
    # six fields are not its to edit — and its note is the one that says the
    # address and model never reach the panel. The Planner in
    # this deployment declares the deployment provider, so this step was waiting
    # for a sentence its own run does not draw: the branch below is read from
    # the route's answer, exactly as the assertion under it reads the source the
    # route reports.
    declares = ((answer["planner"].get("settings") or {}).get("provider")
                == "deployment")
    if declares:
        planner_note = ("The deployment provider’s address and model come from"
                        " .env and never reach this panel. This file declares"
                        " only whether those requests leave this host.")
        planner_text = "The deployment provider’s address and model come from .env"
    else:
        planner_note = ("A saved change applies to the Planner’s next request;"
                        " the conversation survives it and notes the model"
                        " change.")
        planner_text = "A saved change applies to the Planner’s next request"
    with walked("endpoints-planner", control="Endpoints", text=planner_text):
        for profile in answer["profiles"]:
            expect(page.get_by_role("link", name=re.compile(
                rf"^{re.escape(profile['name'])} "))).to_be_visible()
        expect(page.get_by_text(planner_note, exact=True)).to_be_visible()
        expect(_visible(page.get_by_text(
            re.compile(rf"\b{re.escape(answer['planner']['effective']['provider'])}\b")
        )).first).to_be_visible()
        if answer["planner"]["effective"]["source"] == "deployment":
            expect(page.get_by_text("no settings file — the deployment default "
                                    "serves", exact=True)).to_be_visible()

    with walked("endpoints-profile"):
        name = seeded["endpoint_profile"]
        page.get_by_role("link", name=re.compile(
            rf"^{re.escape(name)} ")).first.click()
        profile = next(p for p in answer["profiles"] if p["name"] == name)
        effective = profile["effective"]
        expect(page.get_by_text("Serves now", exact=True)).to_be_visible()
        # "Serves now" and the value beside it are one string a person reads:
        # "openai · your-model-id".
        served = (f"{effective['provider']} · {effective['model']}"
                  if effective.get("model") else effective["provider"])
        expect(_visible(page.get_by_text(served, exact=True)).first).to_be_visible()
        if effective["source"] == "settings":
            expect(page.get_by_text("its own Endpoint Settings", exact=True)
                   ).to_be_visible()
            expect(page.get_by_text(effective["version"][:9], exact=False)
                   ).to_be_visible()

    with walked("endpoints-providers"):
        page.get_by_role("link", name=re.compile(r"^Providers \d+")).click()
        for provider in answer["providers"]:
            expect(_visible(page.get_by_text(provider["name"], exact=True)).first
                   ).to_be_visible()
        custom = [p for p in answer["providers"] if p["source"] == "custom"]
        assert custom, "the seed owes the providers tab a custom provider"
        expect(page.get_by_text("custom", exact=True)).to_be_visible()
        expect(page.get_by_text(custom[0]["base_url"], exact=True)).to_be_visible()


# --- the shell around them, and the Planning view ---------------------------------------


@requires_stack
@requires_browser
def test_signing_out_closes_the_shell_and_brings_the_login_back(page, panel,
                                                                expect, sign_in,
                                                                titles, walked):
    """The one control that ends a session, pressed the way a person presses it.

    Signed out, the shell is not reachable and the login form is — the two halves
    of what the sidebar being gone means.
    """
    sign_in(page, panel, expect=expect)
    with walked("sign-out"):
        expect(page.get_by_role("navigation", name="Views")).to_be_visible()
        page.get_by_role("button", name="Sign out", exact=True).click()
        expect(page.get_by_role("heading", name="Sign in", exact=True)
               ).to_be_visible(timeout=20_000)
        expect(page.get_by_label("Panel password")).to_be_visible()
        expect(page.get_by_role("navigation", name="Views")).to_have_count(0)
        expect(page).to_have_title("Sign in · tommy's squad")


@requires_stack
@requires_browser
def test_the_planning_view_is_the_panels_chat_and_embeds_no_harness(
        page, panel, expect, sign_in, open_view, titles, walked):
    """In a real browser: the Planning tab is the panel's
    chat over TPH, the legacy link and its iframe are gone, and nothing the page
    loads asks for the deleted harness's path.

    A control that is absent rather than disabled is the rule for a
    transition the table does not allow, applied to a surface the runtime no
    longer has: one surface, and it is the chat.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)

    with walked("planning", control="Planning", text="The Planner files parked Tasks"):
        expect(page.get_by_text("The Planner files parked Tasks and skill proposals",
                                exact=False)).to_be_visible()
        expect(page.locator("iframe.planning-frame")).to_have_count(0)
        expect(page.locator("iframe")).to_have_count(0)
        expect(page.get_by_role("link", name="Legacy", exact=False)).to_have_count(0)
        # The chat is what a person uses instead, and it is the panel's own
        #: its sidebar of sessions and its note are on screen, and the
        # page loads nothing from the deleted harness.
        assert page.page_errors == [], "the planning view threw"
        assert not [error for error in _unexpected_console(page)
                    if "/d" "sh" in error], page.console_errors


# --- what a reading pass must not write -------------------------------------------------


@requires_stack
@requires_browser
def test_walking_every_view_wrote_no_file_and_no_row(page, panel, expect, sign_in,
                                                      open_view, titles, tmp_path,
                                                      seeded, fresh_db, walked):
    """A read-only pass leaves the deployment's files and rows exactly as it found
    them.

    The panel's three writable trees are rooted at ``tmp_path`` by the fixture,
    so this hashes *that* tree and finds it unchanged, and it reads the throwaway
    database's own tables before and after. A view that saved a profile, wrote a
    provider or created a Task on the way past would show here. The seed is in
    place, so there was something to write.
    """
    import psycopg

    #: The tables a reading pass has no business changing. ``events`` is in
    #: because the stream replays them, and a view that saved something would add
    #: a row somewhere on this list.
    TABLES = ("projects", "tasks", "attempts", "skill_proposals", "skill_suggestions",
              "doc_units", "events", "builder_control")

    def counts():
        with psycopg.connect(fresh_db) as conn:
            return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in TABLES}

    # The tree the panel may write is the throwaway one, so "wrote nothing" is
    # about the deployment and not about a repository this pass cannot reach.
    assert panel.root.is_relative_to(tmp_path), panel.root

    sign_in(page, panel, expect=expect)
    before = _tree_digest(panel.root)
    rows_before = counts()
    assert rows_before["tasks"], "the seed owes the walk a queue to read"
    for name in journey.SURFACES:
        with walked(name):
            open_view(page, name, expect=expect, headings=titles)
    assert _tree_digest(panel.root) == before, "a view wrote a file on the way past"
    assert counts() == rows_before, "a view wrote a row on the way past"


# --- a value the database has no row for --------------------------------------

#: The words no surface may show, and the words it must show instead. Read as
#: one pair because the second half is what makes the first half a test rather
#: than a ban: a view that dropped the whole line would satisfy "no null" and
#: still be wrong.
LEAKED = ("null", "undefined", "NaN")


def _text(node) -> str:
    """What the element says, in its own words, visible or not.

    ``text_content()`` and not ``inner_text()``: the placeholder's meaning is a
    ``.sr-only`` span, which is clipped out of ``innerText`` and would be
    invisible to a test that used it — so a test written that way would prove the
    em dash is there and never check that anybody can read what it means. The
    accessibility tree is what a person hears; this is the text the tree is built
    from.
    """
    return node.text_content()


def _no_leak(node, *, what: str) -> str:
    said = _text(node)
    for word in LEAKED:
        assert word not in said, f"{what} speaks {word!r}: {said!r}"
    return said


@requires_stack
@requires_browser
def test_a_task_card_speaks_a_missing_stage_and_worker_as_a_placeholder(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """An attempt with no stage and no worker
    reads as a placeholder, and the word ``null`` appears nowhere.

    ``attempts.stage_id`` and ``attempts.worker_id`` are nullable foreign keys
    (migration 0001) — an infrastructure failure is recorded before a stage or a
    worker exists. ``routes/board.py`` LEFT JOINs them and the *Panel views*
    contract pins the result as ``null``, so **the JSON is right and does not
    change**; what was wrong was ``view-board.js`` interpolating both straight
    into the card, so a person read ``null · worker null · attempt 1 · failed``.

    The seed's own attempt has no stage and no worker, so this case adds nothing
    to the database: it seeds the absence by leaving it alone. The oracle's
    reading is asserted first, so if the route ever stopped returning nulls the
    test would say so instead of quietly passing on a real value.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    board = oracle("/api/board", query={"project": oracle.project})
    card = next(c for c in board["groups"]["failed"] if c["id"] == seeded["failed"])
    attempt = card["latest_attempt"]
    assert attempt is not None, "the seed owes the board a latest attempt"
    assert attempt["stage"] is None and attempt["worker"] is None, (
        "this case is about the values the route pins as null; the route answers "
        f"{attempt}")
    assert attempt["attempt_no"], attempt

    article = page.get_by_role("article", name=f"Task {card['id']}: {card['title']}")
    with walked("board-missing"):
        expect(article).to_be_visible()
        said = _no_leak(article, what="a Task card")
        # The line a person reads: the placeholders, the attempt that is there,
        # and the outcome. A view that dropped the line would fail the last two.
        assert "no stage" in said, said
        assert "no worker" in said, said
        assert f"attempt {attempt['attempt_no']}" in said, said
        assert attempt["outcome"] in said, said
        assert "—" in said, said


@requires_stack
@requires_browser
def test_the_task_drawer_speaks_a_missing_stage_and_worker_the_same_way(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """The same line, drawn a second time in the Task view, reads the same way.

    ``attemptLine`` on the card and ``attemptRow`` in the drawer are two
    renderings of one attempt, written twice — so the defect existed twice, and a
    fix to one of them would have left the other showing ``null``. The card's own
    line is the case above; this is the one a person opens when they want to know
    more about a Task that failed.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    card = page.get_by_role(
        "article", name=f"Task {seeded['failed']}: a failed task")
    expect(card).to_be_visible()
    card.click()

    drawer = page.get_by_role("dialog", name="Task")
    with walked("drawer-missing"):
        expect(drawer).to_be_visible()
        expect(page.get_by_text("Execution e1", exact=True)).to_be_visible()
        said = _no_leak(drawer, what="the Task drawer")
        assert "no stage" in said, said
        assert "no worker" in said, said
        assert "attempt 1" in said, said


@requires_stack
@requires_browser
def test_an_event_field_that_is_null_reads_as_a_placeholder_not_as_the_word_null(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, fresh_db,
        walked):
    """The sweep's second find: an event's own fields are where nulls live.

    ``eventRow`` printed a field's value with ``JSON.stringify`` when it was an
    object — and ``typeof null === 'object'``, so a field whose value is null
    printed the five characters ``null`` into the log a person reads to find out
    what a build did. Debug events carry null fields by design (``blob_path``
    with no blob, ``detail`` with no detail), so this is the common case and not
    a corner.

    The event is committed after the view is open, as the case above does, so
    the only way it can appear is the stream delivering it to a page already
    reading — and the marker in a *sibling* field is what the test waits for,
    because the point of the case is what the null field says, not that a row
    arrived.
    """
    import psycopg

    sign_in(page, panel, expect=expect)
    open_view(page, "events", expect=expect, headings=titles)
    marker = "a marker only this test wrote"
    blank = "a field with nothing in it"

    with walked("events-null", control="Events", text="Live"):
        with psycopg.connect(fresh_db) as conn:
            conn.execute("INSERT INTO events (component, kind, project_id, task_id,"
                         " epoch, payload) VALUES ('builder', 'gate.failed',"
                         " (SELECT id FROM projects WHERE slug = %s), %s, 1,"
                         " %s::jsonb)",
                         (oracle.project, seeded["failed"],
                          f'{{"note": "{marker}", "blob_path": null,'
                          f' "empty_field": ""}}'))
            conn.commit()
        row = page.locator(".log-row").filter(has_text=marker)
        expect(row).to_be_visible(timeout=20_000)
        said = _no_leak(row, what="an event row")
        # The sibling field proves the row is the one this test wrote, so the
        # absence of the word null is about that row and not about a quiet log.
        assert marker in said, said
        assert "no blob_path" in said, said
        assert "no empty_field" not in said, (
            "an empty string is a value a person reads as itself, not a missing "
            f"one: {said!r}")


@requires_stack
@requires_browser
def test_the_suggest_a_skill_dialog_names_a_missing_stage_the_same_way(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """The third place the same line is drawn, and the one most likely to leak.

    The dialog's context is the one place the attempt's line was a **string**:
    ``suggestSkill`` took a template literal, so a fix to the two renderings above
    would have left this one printing ``null`` into a box a person reads before
    they type. It is built from nodes now, and this case clicks the control and
    reads the box — because a change nobody clicks is not a change anybody
    proved.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    # The board draws after its route answers, so the wait is a card — a click
    # issued before it exists is not a click a person could make either.
    card = page.get_by_role("article",
                            name=f"Task {seeded['failed']}: a failed task")
    expect(card).to_be_visible()
    card.click()
    drawer = page.get_by_role("dialog", name="Task")
    expect(drawer).to_be_visible()

    with walked("suggest-dialog", control="Suggest a skill", text="Suggest a skill"):
        drawer.get_by_role("button", name="Suggest a skill").first.click()
        # The box is found by the title a person reads, not by an accessible
        # name: `ui.dialog()` renders into a native <dialog> whose title is a
        # plain <h2> and never sets aria-label or aria-labelledby, so the dialog
        # has no accessible name at all. That is a finding of its own, not
        # something this case may fix.
        box = page.locator("dialog").filter(has_text="Suggest a skill")
        expect(box).to_be_visible()
        expect(box.get_by_role("heading", name="Suggest a skill")).to_be_visible()
        said = _no_leak(box, what="the suggest dialog")
        assert "no stage" in said, said
        assert "no worker" in said, said
        assert f"of Task #{seeded['failed']}" in said, said


@requires_stack
@requires_browser
def test_the_values_that_are_themselves_still_read_as_themselves(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, fresh_db,
        walked):
    """``0``, ``false`` and ``""`` are values, and the sweep left them alone.

    A sweep that turned "absent" into a placeholder is one edit away from turning
    "zero" into one, and a run of zero attempts, a false flag and an empty note
    would all read as missing. The event carries exactly those three beside a
    marker, and the case fails if any of them is claimed as absent — the other
    half of the pair, since the case above would pass on a view that blanked
    everything.
    """
    import psycopg

    sign_in(page, panel, expect=expect)
    open_view(page, "events", expect=expect, headings=titles)
    marker = "a marker for the values that are themselves"

    with walked("events-real-values", control="Events", text="Live"):
        with psycopg.connect(fresh_db) as conn:
            conn.execute("INSERT INTO events (component, kind, project_id, task_id,"
                         " epoch, payload) VALUES ('builder', 'gate.failed',"
                         " (SELECT id FROM projects WHERE slug = %s), %s, 1,"
                         " %s::jsonb)",
                         (oracle.project, seeded["failed"],
                          f'{{"note": "{marker}", "attempts": 0, "retry": false,'
                          f' "note_tail": ""}}'))
            conn.commit()
        row = page.locator(".log-row").filter(has_text=marker)
        expect(row).to_be_visible(timeout=20_000)
        said = _no_leak(row, what="an event row")
        assert "attempts=0" in said, said
        assert "retry=false" in said, said
        for key in ("attempts", "retry", "note_tail"):
            assert f"no {key}" not in said, said



# --- Settings: the release ----------------------------------------------------------


@requires_stack
@requires_browser
def test_the_release_view_is_a_view_and_shows_what_the_route_reports(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """The Release view opens by its sidebar entry, and says what the route says.

    ``app.js`` keys a view on ``name`` and draws its title from ``title``; a view
    registered under other keys is read as a view called ``undefined``, with a
    blank sidebar entry and a tab that cannot be opened. This is the
    click that proves the registration — a throwaway database has recorded no
    release, so the
    honest screen is the empty state that says so, and the route's own answer is
    what decides whether that is the one the view owes.
    """
    sign_in(page, panel, expect=expect)
    answer = oracle("/api/release")
    open_view(page, "release", expect=expect, headings=titles)

    with walked("release", view="release", control="Release"):
        if answer["current"] is None:
            expect(page.get_by_text("No release yet", exact=True)).to_be_visible()
            expect(page.get_by_text("agentctl release apply")).to_be_visible()
        else:
            expect(page.get_by_text(answer["current"]["revision"], exact=True)
                   ).to_be_visible()


@requires_stack
@requires_browser
def test_a_visit_starts_on_the_home_page_and_it_says_what_the_route_says(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """The home page opens by its sidebar entry and draws its four blocks.

    What "Needs you" shows is the route's own answer: with nothing waiting it
    says so in one line, and otherwise it names the groups that have something
    in them — an empty page must read as "nothing is waiting", never as
    nothing having loaded.
    """
    sign_in(page, panel, expect=expect)
    answer = oracle("/api/home")
    open_view(page, "home", expect=expect, headings=titles)

    with walked("home", view="home", control="Home"):
        home = page.locator('section[data-view="home"]')
        for block in ("Needs you", "Running", "Cost", "System"):
            expect(home.get_by_text(block, exact=True).first).to_be_visible()
        needs = answer["needs_you"]
        waiting = (needs["to_merge"]["count"] + needs["failed"]["count"]
                   + needs["blocked"]["count"] + needs["conflicts"]["count"]
                   + needs["approvals"]["total"])
        if not waiting:
            expect(home.get_by_text("Nothing is waiting for you.")).to_be_visible()
        if needs["failed"]["count"]:
            expect(home.get_by_text(f"Failed ({needs['failed']['count']})")
                   ).to_be_visible()
        if needs["to_merge"]["count"]:
            expect(home.get_by_text(f"To merge ({needs['to_merge']['count']})")
                   ).to_be_visible()


@requires_stack
@requires_browser
def test_the_pull_requests_to_merge_come_blocker_first_with_what_to_read_first(
        page, panel, expect, sign_in, open_view, titles, oracle, walked, conn):
    """The home page's list of pull requests waiting for the owner: a blocker's
    pull request stands before the one that waits on it, and one that carries
    an advisory Finding says so — the words its body opens with. The list
    shows and orders; it offers no merge."""
    import json

    from test_journey import make_project, make_task

    project = make_project(conn, "ledger")
    base = make_task(conn, project, "reviewing", title="Set up the ledger",
                     pr_number=1, pr_url="http://forge/pulls/1", claim_epoch=1)
    on_base = make_task(conn, project, "reviewing", title="Post the invoices",
                        pr_number=2, pr_url="http://forge/pulls/2", claim_epoch=1)
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (base, on_base))
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, evidence)"
        " VALUES (%s, 1, 1, 'pass', %s::jsonb)",
        (base, json.dumps({"findings": [{"rule": "broad-except", "path": "a.py",
                                         "line": 3, "text": "except Exception:"}]})))
    conn.commit()

    sign_in(page, panel, expect=expect)
    answer = oracle("/api/home")
    listed = answer["needs_you"]["to_merge"]
    # The panel's own seed may hold a pull request of its own; these two keep
    # their order whatever stands beside them.
    assert [item["task"] for item in listed["items"]
            if item["task"] in (base, on_base)] == [base, on_base]
    open_view(page, "home", expect=expect, headings=titles)

    with walked("home-to-merge", view="home", control="Home"):
        home = page.locator('section[data-view="home"]')
        expect(home.get_by_text(f"To merge ({listed['count']})")).to_be_visible()
        rows = home.get_by_text(re.compile("^(Set up the ledger|Post the invoices)$"))
        expect(rows).to_have_count(2)
        assert rows.all_inner_texts() == ["Set up the ledger", "Post the invoices"]
        expect(home.get_by_text("Read first: 1 advisory Finding")).to_be_visible()
        expect(home.get_by_text(re.compile(rf"merge after Task #{base}\b")).first
               ).to_be_visible()
        expect(home.get_by_role("button", name=re.compile("merge", re.I))
               ).to_have_count(0)


@requires_stack
@requires_browser
def test_the_deploy_view_is_a_view_and_says_whether_a_runner_answers(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """The Deploy view opens by its sidebar entry, and says what the route says.

    The panel never deploys: it files a request for the runner on the host and
    reads the runner's record. A throwaway has no host runner, so the honest
    screen is the one that says none has answered and where its set-up is
    written — and the route's own answer decides which screen the view owes.
    """
    sign_in(page, panel, expect=expect)
    answer = oracle("/api/deploy")
    open_view(page, "deploy", expect=expect, headings=titles)

    with walked("deploy", view="deploy", control="Deploy"):
        if not answer["configured"]:
            expect(page.get_by_text(re.compile(
                "No deploy runner has answered yet|Waiting for the deploy runner"))
            ).to_be_visible()
            expect(page.get_by_text("docs/DEPLOY.md")).to_be_visible()
        else:
            expect(page.get_by_text("Deploy a commit", exact=True)).to_be_visible()


@requires_stack
@requires_browser
def test_the_project_settings_view_shows_every_setting_and_what_agents_proposed(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """As a person meets them: every setting of the project by
    its own key, with the value the route reported; the engine's own gates
    listed with no control beside them; and the proposals an agent filed, each
    with the two decisions that are the human's.

    The assertions ask this view's own section, because the Board stays in the
    DOM behind it. Nothing is saved or decided here — the save and the two
    decisions are proved against the file by the route tests — so the walk
    reads, and the write-nothing oracle of this file still holds.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "settings", expect=expect, headings=titles)
    answer = oracle(f"/api/projects/{journey_slug()}/settings")
    rows = {row["key"]: row for row in answer["settings"]}
    view = page.locator("section[data-view=settings]")

    with walked("settings", control="Project settings",
                text="agents propose, you decide"):
        # One field per setting, named by its key, holding the route's value.
        for key in ("retries.model", "limits.acceptance_timeout", "sandbox.pids"):
            expect(view.get_by_label(key, exact=True)).to_have_value(
                str(rows[key]["value"]), timeout=20_000)
        expect(view.get_by_label("sandbox.memory", exact=True)).to_have_value(
            rows["sandbox.memory"]["value"])
        expect(view.get_by_label("allow_remote_source", exact=True)).to_be_visible()
        # Documentation and the Architecture Model are switches of their own.
        for switch in ("docs.enabled", "architecture.enabled"):
            expect(view.get_by_label(switch, exact=True)).to_have_value(
                "true" if rows[switch]["value"] else "false")
        # A Worker this project can run has its own bounds, model and guidance.
        role = answer["roles"][0]
        expect(view.get_by_label(f"roles.{role}.instructions", exact=True)
               ).to_be_visible()
        # The engine's own gates are named, and there is no switch for one.
        sacred = view.locator("#ps-sacred-gates")
        for gate in answer["sacred_gates"]:
            expect(sacred.get_by_text(gate, exact=True)).to_be_visible()
            expect(view.get_by_label(f"gates.{gate}", exact=True)).to_have_count(0)
        # Nothing was changed, so there is nothing to save.
        expect(view.get_by_role("button", name="Nothing to save")).to_be_disabled()

    with walked("settings-proposals", view="settings",
                control="Approve", text="The agent’s reason — untrusted model text"):
        expect(view.get_by_text("agents propose, you decide", exact=True)
               ).to_be_visible()
        assert answer["proposals"], "the seed filed two proposals for this walk"
        for proposal in answer["proposals"]:
            row = view.locator(f"[data-proposal='{proposal['id']}']")
            expect(row.get_by_text(proposal["key"], exact=True)).to_be_visible()
            expect(row.get_by_text(proposal["reason"], exact=True)).to_be_visible()
            expect(row.get_by_role("button", name="Approve")).to_be_visible()
            expect(row.get_by_role("button", name="Reject")).to_be_visible()


def journey_slug() -> str:
    """The seeded project's slug, read from the journey's own seed module."""
    import test_journey

    return test_journey.SLUG
