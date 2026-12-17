"""tests/browser/test_panel_spec_hint.py — the hint "possible Specification
problem", as a person reads it in the panel.

The routes are proved in ``tests/test_task_view.py`` and
``tests/test_task_metrics.py``; this file proves the **rendering**: the Task
view shows the hint's own words under a title that calls it a hint and not a
finding, and the Metrics view counts the failed Tasks that carry it as a group
of their own beside the model and infrastructure failures. The assertions are
on text a person reads, as in ``tests/browser/test_panel_walk.py``.
"""

from __future__ import annotations

import re

from psycopg.types.json import Jsonb
from _support import requires_browser, requires_stack  # noqa: F401

HINT = {"name": "possible Specification problem", "pattern": "criterion-without-test",
        "tests": [], "criteria": {"K2": "the net is rounded"}, "attempts": [5, 6],
        "position": "1.1", "stage": "test", "epoch": 1,
        "text": "Possibly a problem of the Specification, not of the Worker: in each"
                " of the 2 failed attempts of Worker 1.1, the criteria gate found no"
                " test for the same criterion: K2 (the net is rounded). It may not be"
                " testable as it is written. It may also be a mistake the Worker"
                " repeated."}


def _hinted(conn, task_id) -> None:
    conn.execute("UPDATE tasks SET specification_hint = %s, claim_epoch = 1"
                 " WHERE id = %s", (Jsonb(HINT), task_id))
    conn.commit()


@requires_stack
@requires_browser
def test_the_task_view_shows_the_hint_as_a_possibility(page, panel, expect, sign_in,
                                                       open_view, titles, seeded,
                                                       conn):
    _hinted(conn, seeded["failed"])
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    card = page.get_by_role("article", name=f"Task {seeded['failed']}: a failed task")
    expect(card).to_be_visible()
    card.click()

    drawer = page.get_by_role("dialog", name="Task")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text(
        "Possible Specification problem — a hint from execution 1, not a finding")
    expect(drawer).to_contain_text(HINT["text"])


@requires_stack
@requires_browser
def test_the_metrics_view_counts_the_hint_as_a_group_of_its_own(page, panel, expect,
                                                                sign_in, open_view,
                                                                titles, seeded, conn):
    _hinted(conn, seeded["failed"])
    sign_in(page, panel, expect=expect)
    open_view(page, "metrics", expect=expect, headings=titles)

    expect(page.get_by_text(re.compile(r"^\d+ Tasks: "))).to_be_visible()
    line = page.get_by_text(re.compile(r"^Failed Tasks: "))
    expect(line).to_be_visible()
    expect(line).to_contain_text("1 of them carry the hint")
    expect(line).to_contain_text("possible Specification problem")
    expect(line).to_contain_text("taken out of none")
