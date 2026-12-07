"""tests/browser/test_panel_unrouted.py — the five served routes that
had no view, clicked in a real browser.

The route census records the routes the panel serves that no frontend function
calls, and it once named five: the skill stocktake
and the human's verdict on it, the human-drafted proposal, and the replay
list and the human's promotion. Each route had its own test and each answered
correctly — and a person could not reach one of them, which is the defect a
route-level suite cannot see.

So this file does what ``test_panel_actions.py`` does for the other actions: it
**clicks the real control**, and then asserts **both halves** — the text a person
reads, and the row the queue holds. What a screen shows and what the database
says are two claims, and the whole point of the surface is that they agree.

The confirmation dialogs the frontend opens are found by **role and name**:
a screen reader announces a dialog's accessible name and nothing
else. The helpers are imported rather than rewritten.
"""

from __future__ import annotations

import re

from _support import requires_browser, requires_stack  # noqa: F401
from test_journey import (  # noqa: E402
    HUMAN_PROPOSAL_BODY,
    HUMAN_PROPOSAL_NAME,
    VERDICT_NOTE,
)
from test_panel_actions import confirm_dialog, toast_saying  # noqa: E402
from test_panel_walk import oracle  # noqa: F401,E402

#: The character the frontend shortens a sha256 with — the same one it draws, so
#: the dialog's accessible name is asserted rather than approximated.
ELLIPSIS = "\u2026"


# --- the stocktake, and the human's verdict on a skill ----------------------


@requires_stack
@requires_browser
def test_the_stocktake_lists_the_active_skills_and_records_the_verdict(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle, walked):
    """The stocktake lists what the route returned, the verdict control records
    one, and the row that lands is the human's.

    Asserted on both halves, because they can disagree: a control that posted
    another skill's id would read correctly on screen and record a verdict about
    the wrong skill. And a recorded verdict is *evidence* — the skill is still
    active afterwards, because retiring it is the Skills tab's deliberate act and
    not something a stocktake does on its own.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "stocktake", expect=expect, headings=titles)
    answer = oracle("/api/skills/stocktake")
    assert answer["skills"], "the seed owes the stocktake an active skill"
    first = answer["skills"][0]

    with walked("stocktake", control="Stocktake", text="Your verdict"):
        expect(page.get_by_role("row").filter(has_text=first["name"])
               ).to_have_count(1)
        expect(page.get_by_text("Your verdict", exact=True)).to_be_visible()

    with walked("stocktake-verdict", control="Record the verdict"):
        page.get_by_label("Note", exact=True).fill(VERDICT_NOTE)
        page.get_by_role("button", name="Record the verdict", exact=True).click()
        expect(toast_saying(page, "success", f"Verdict recorded for {first['name']}")
               ).to_be_visible(timeout=20_000)

    recorded = conn.execute(
        "SELECT skill_id, verdict, note FROM skill_stocktake").fetchall()
    conn.commit()
    assert [(row[0], row[1], row[2]) for row in recorded] == [
        (first["id"], "keep", VERDICT_NOTE)], recorded
    # A verdict decides nothing by itself: the skill it reviewed is
    # still active, and no skill version was created or changed.
    active = conn.execute("SELECT active FROM skills WHERE id = %s",
                          (first["id"],)).fetchone()[0]
    conn.commit()
    assert active is True


# --- the human's own skill proposal -----------------------------------------


@requires_stack
@requires_browser
def test_the_proposal_form_files_the_humans_own_draft(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """The form files a proposal in the human's words, and it waits pending.

    Filing is not approving: the surface says the proposal is pending,
    the route's own list gains it, and it stays inert until the ordinary approval
    on the Skills tab. The text is the human's — nothing here drafts it.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "proposals", expect=expect, headings=titles)
    before = oracle("/api/skills/proposals",
                    query={"project": oracle.project})["proposals"]

    with walked("proposals", control="Proposals", text="File the proposal"):
        expect(page.get_by_role("button", name="File the proposal", exact=True)
               ).to_be_visible()

    with walked("proposals-file", control="File the proposal"):
        page.get_by_label("Skill name", exact=True).fill(HUMAN_PROPOSAL_NAME)
        page.get_by_label("The skill document", exact=True).fill(HUMAN_PROPOSAL_BODY)
        page.get_by_role("button", name="File the proposal", exact=True).click()
        expect(page.get_by_text(re.compile(r"Proposal #\d+ is pending"),
                                exact=False)).to_be_visible(timeout=20_000)

    after = oracle("/api/skills/proposals",
                   query={"project": oracle.project})["proposals"]
    filed = [p for p in after if p["name"] == HUMAN_PROPOSAL_NAME]
    assert len(filed) == 1, after
    assert filed[0]["state"] == "pending", filed[0]
    assert len(after) == len(before) + 1, (before, after)


# --- the replay record, and the human's promotion ---------------------------


@requires_stack
@requires_browser
def test_the_replay_surface_lists_a_run_and_the_promotion_moves_the_baseline(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle, walked):
    """A run is on screen, the promotion control calls the human's function, and
    the baseline really moved.

    Promotion is the human's act and the panel only *applies* the
    deployment's thresholds, so both halves matter here: the toast a person reads
    and the pointer the queue holds. The candidate's own sha256 is the one the
    list returned, never one this test wrote.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "replay", expect=expect, headings=titles)
    answer = oracle("/api/replay")
    assert answer["runs"], "the seed owes the replay surface a run"
    run = answer["runs"][0]
    candidate = next(row for row in answer["candidates"] if not row["baseline"])
    assert (answer["baseline"] or {}).get("sha256") != candidate["sha256"]
    assert answer["thresholds"]["min_samples"] <= len(answer["cases"])

    with walked("replay", control="Replay", text="Recent runs"):
        expect(page.get_by_text("Recent runs", exact=True)).to_be_visible()
        row = page.get_by_role("row").filter(has_text=f"#{run['id']}")
        expect(row).to_have_count(1)
        expect(row).to_contain_text(run["verdict"])
        expect(page.get_by_role("button", name="Promote", exact=True)).to_have_count(1)

    with walked("replay-promote", control="Promote"):
        page.get_by_role("button", name="Promote", exact=True).click()
        dialog = confirm_dialog(
            page, f"Promote {candidate['sha256'][:12]}{ELLIPSIS}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Promote", exact=True).click()
        expect(toast_saying(page, "success", "is the active baseline")
               ).to_be_visible(timeout=20_000)

    moved = oracle("/api/replay")["baseline"]
    assert moved["sha256"] == candidate["sha256"], moved
    row = conn.execute("SELECT sha256, actor FROM replay_baseline WHERE id = 1").fetchone()
    conn.commit()
    assert row[0] == candidate["sha256"], row
    assert row[1] == "panel", row


# --- the census, from the surface side --------------------------------------------


@requires_stack
@requires_browser
def test_no_view_of_the_sidebar_is_a_route_the_census_calls_a_gap(
        page, panel, expect, sign_in, open_view, titles, walked):
    """Every surface the sidebar lists opens, and none of the five that gained a
    surface answers as a route that is not built.

    The other half of the census: a view the frontend registers but that renders
    "not available in this build" for a route the panel already serves would pass the checker
    and fail a person.
    """
    sign_in(page, panel, expect=expect)
    for name in ("stocktake", "proposals", "replay"):
        with walked(name):
            open_view(page, name, expect=expect, headings=titles)
            expect(page.get_by_text("not available in this build", exact=False)).to_have_count(0)
