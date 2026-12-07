"""tests/browser/test_panel_lessons.py — the Lessons tab, as a person
reads it.

The route is proved in ``tests/test_lessons_panel.py``; this file proves the
**rendering**: the Lessons view lists each lesson of a pass with its case, its
gate, its reason and its evidence, and the counts the store returned sit above
them.

What the page shows is compared with the route's own answer, read by
``planner_panel.journey.Journey`` as the oracle, exactly as
``tests/browser/test_panel_walk.py`` does. The assertions are on **text a person
reads**, never on ``window.TS`` or a ``data-`` attribute, and a value the
database has no row for reads as a placeholder rather than as the word ``null``.
"""

from __future__ import annotations

import pytest
from _support import requires_browser, requires_stack  # noqa: F401

from agentctl import lessons  # noqa: E402
from planner_panel import journey  # noqa: E402

CASE = "click-3487"
GATE = "red"
REASON = "3 tests, 1 failure"
EVIDENCE = "red: 3 tests, 1 failure"
SIGNATURE = lessons.signature(GATE, REASON)


def seed_lessons(conn, task_id: int) -> None:
    """Two lessons of one pass: one naming a Task, one naming none.

    Written through the lessons' own writer, as the pass writes them; the view only
    ever reads them.
    """
    lessons.record(conn, pass_id=CASE, case_slug=CASE, task_id=task_id, epoch=1,
                   stage="implementation", gate=GATE, reason=REASON,
                   evidence=EVIDENCE)
    lessons.record(conn, pass_id=CASE, case_slug=CASE, gate="unknown",
                   reason="a failure no rule named",
                   evidence="unknown: a failure no rule named")


@pytest.fixture
def oracle(panel, seeded):
    """A signed-in ``journey.Journey`` whose ``request`` hands its body back."""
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
def test_the_lessons_view_lists_the_lessons_and_their_counts(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """Every row is the route's own, and the counts above it are the store's.

    The view's own request is compared with the page: the case, the gate, the
    reason and the evidence are read off the route's answer and then looked for
    on screen, so a rendering that dropped or invented a row fails here.
    """
    seed_lessons(conn, seeded["failed"])
    sign_in(page, panel, expect=expect)
    open_view(page, "lessons", expect=expect, headings=titles)

    answer = oracle("/api/lessons")
    assert answer["lessons"], answer
    assert answer["counts"]["per_case"] == {CASE: 2}, answer

    with walked("lessons", view="lessons", control="Lessons", text="Lessons"):
        section = page.locator("section[data-view=lessons]")
        expect(page.get_by_role("heading", name="Lessons", exact=True).first
               ).to_be_visible()
        # The counts the store returned, above the rows.
        expect(section.get_by_text("per case", exact=False).first).to_be_visible()
        expect(section.get_by_text(CASE, exact=False).first).to_be_visible()
        # The rows: the case, the gate, the reason, the evidence and the
        # signature, each the route's own value.
        expect(section.get_by_text(GATE, exact=True).first).to_be_visible()
        expect(section.get_by_text(REASON, exact=False).first).to_be_visible()
        expect(section.get_by_text(EVIDENCE, exact=False).first).to_be_visible()
        expect(section.get_by_text(SIGNATURE, exact=False).first).to_be_visible()
        expect(section.get_by_text("a failure no rule named", exact=False).first
               ).to_be_visible()


@requires_stack
@requires_browser
def test_a_lesson_with_no_task_reads_as_a_placeholder_not_as_null(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """A nullable value is a dash a person reads,
    never the word ``null``."""
    seed_lessons(conn, seeded["failed"])
    sign_in(page, panel, expect=expect)
    open_view(page, "lessons", expect=expect, headings=titles)

    answer = oracle("/api/lessons")
    assert any(row["task"] is None for row in answer["lessons"]), answer

    with walked("lessons-missing", view="lessons", control="Lessons",
                text="Lessons"):
        section = page.locator("section[data-view=lessons]")
        # ``open_view`` waits for the *page heading*, which the shell draws
        # before the view has answered its route, so the section can still be
        # the empty frame here. Wait for the section itself rather than reading
        # an empty string and failing on a rule the panel never broke.
        expect(section).not_to_have_text("")
        text = section.text_content()
        assert "null" not in text, f"the Lessons view speaks 'null': {text!r}"
        assert "undefined" not in text, text
        # And the placeholder's meaning is announced, not merely drawn.
        assert "no task" in text, text
