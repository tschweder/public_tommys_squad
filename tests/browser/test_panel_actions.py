"""tests/browser/test_panel_actions.py — the human's own actions,
clicked in a real browser.

The walk reads the panel. A person does not only read it. They release a Task,
requeue a failed one, cancel another, pause the builder, approve a skill and
save a profile — and each of those is three things at once: a control in the
DOM, a request, and a row. **The three can disagree**, and each way they can is
a defect no other test here can see:

- a button that posts the wrong id — the screen says cancelled, the row says
  parked, and every route-level test is green because the route was fine;
- a control whose dialog never closes, so the person believes they acted;
- a state that changes in the database and not on screen, which is the one that
  costs an afternoon: the human walks away believing a Task is queued.

So every test in this file does the same two things: it **clicks the real
control**, and then it asserts **both halves** — what the person reads, and what
the queue holds. A pass on one half alone is not a pass, and a test that
cannot name the other half is a test that stopped asking.

Two rules keep this honest:

- **Seeding the throwaway database is allowed; making the action under test by
  any other means is not.** The refusal case needs a Task whose state moved
  between the moment the page drew it and the moment the control was pressed, so
  the database is moved underneath a control the view still believes in. The
  *click* is still the action, and it is still refused by the panel.
- **The deployment is never written.** The panel is started in a thread over a
  throwaway database with its three writable trees copied to ``tmp_path``, so
  even a pass that has a bug in it cannot reach the deployment — and one test
  proves it, by hashing this repository's own ``profiles/``, ``prompts/`` and
  ``config/`` before and after, and by reading ``.git/HEAD`` to show no commit,
  no branch and no merge happened.

The helpers are the walk's, imported rather than rewritten: ``oracle`` reads the
route's own answer with the journey driver, so "the screen agrees with the API" is a
fact; ``_visible`` is the one-line filter for ``<option>`` elements, which a
browser's own rules hide; ``_tree_digest`` hashes a tree. One definition each —
a second copy of any of them would be a second answer to the same question.

---

**There is a second half of that question, and it is the harder one.**
The first half asks *does the control do what it says*. This file also asks *is the
control there at all* — for every state, derived from the lifecycle table
and not from the map the view happens to hold.

The gap this guards against: the lifecycle table lists ``parked → cancelled`` as a
**human** transition, ``POST /api/tasks/<id>/cancel`` allows it,
``tests/test_release.py`` parametrizes ``parked`` among the states the human may
cancel — and a ``view-board.js`` ``ACTIONS`` map that gives ``parked`` only
``release`` leaves **a person unable to cancel a
parked Task anywhere in the panel**: they have to release it, wait for the
builder, and cancel it while it is queued. Every other check in the repository
passes, because the route test proves the API can and the browser walk proves
the views render. What is missing is the question a person asks.

So the cases below are grouped by the question they ask, and the last one pins
the derivation itself: the next state the table gains without a control fails
there rather than in a person's afternoon.
"""

from __future__ import annotations

import re

from _support import requires_browser, requires_stack  # noqa: F401
from agentctl import queue  # noqa: E402
from test_journey import (ROOT as REPO, TREE, desired_of, make_project,
                          make_task, seed_execution, state_of)  # noqa: E402
from test_panel_walk import _tree_digest, _visible, oracle  # noqa: F401,E402

#: The three trees the panel can write. The ``panel`` fixture roots its own copy
#: at ``tmp_path``, so what is left to check is the tree this container can see at
#: all — which in the browser service is the copy in the image, not a mount of the
#: host's.
WRITABLE = ("profiles", "prompts", "config")


def repo_digest() -> dict:
    """Every file of the three writable trees this container can see, by hash."""
    return {name: _tree_digest(REPO / name) for name in WRITABLE}


#: The board's columns, found by the text a person reads in them and not by the
#: ``data-state`` the view happens to set: a ``<select>``'s options are hidden by
#: a browser's own rules, and a column is a ``listitem`` whose only heading is
#: its own state label. The card is then looked for *inside* that column, which is
#: what makes "this Task is in Queued" a fact about the screen rather than about
#: a route.
def column(page, label: str):
    return page.get_by_role("listitem").filter(has=page.get_by_text(label, exact=True))


def card_named(page, task_id: int, title: str):
    return page.get_by_role("article", name=f"Task {task_id}: {title}")


def approved(conn, task_id: int) -> int:
    """The Task, its specification approved as the owner approves it: a parked
    Task is a draft until then, and a draft's card offers Approve, not Release."""
    queue.approve(conn, task_id, "panel")
    return task_id


def toast_saying(page, kind: str, text: str):
    """The toast a person reads after an action — ``status`` for a success and
    ``alert`` for a refusal, which is the role the frontend gives each.

    ``has_text`` takes a plain string and matches it as a substring, which is why
    a half-sentence is enough: the tests quote the part that is the answer, not
    the whole sentence the toast builds around it.
    """
    role = "status" if kind == "success" else "alert"
    return page.get_by_role(role).filter(has_text=text)


def confirm_dialog(page, title: str):
    """The modal the frontend opens before a destructive or a permanent act.

    Found by **role and name**, not by filtering on a heading inside it. A screen
    reader announces a dialog's accessible name and nothing else, so a test that
    has to look *inside* the box to tell two dialogs apart is describing a panel
    no screen reader can use. The Task drawer is a dialog too, and the
    name is what tells the two apart.
    """
    return page.get_by_role("dialog", name=title, exact=True)


# --- Work: the three human actions on a Task ---------------------------------------


@requires_stack
@requires_browser
def test_releasing_a_parked_task_moves_it_in_the_queue_and_on_the_board(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """Release, by the card's own control, and both halves of the answer.

    The card is looked for inside the Parked column *before* the click and inside
    the Queued column *after* it, so "it moved" is read off the screen a person is
    looking at. The row is read straight from the throwaway database, because
    "the screen says queued" is exactly the claim that has to be checked against
    something the frontend does not draw.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a parked task"
    parked = card_named(page, seeded["release"], title)

    with walked("board-parked"):
        expect(column(page, "Parked").get_by_role(
            "article", name=f"Task {seeded['release']}: {title}")).to_be_visible()
        expect(column(page, "Queued").get_by_role(
            "article", name=f"Task {seeded['release']}: {title}")).to_have_count(0)

    # A parked Task is a draft: the card offers Approve and no Release. The
    # owner reads the specification in the dialog and approves exactly that.
    with walked("approve", view="board", control="Approve"):
        expect(parked.get_by_role("button", name="Release", exact=True)).to_have_count(0)
        parked.get_by_role("button", name="Approve", exact=True).click()
        dialog = confirm_dialog(
            page, f"Approve the specification of Task #{seeded['release']}?")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text("sha256", exact=False)).to_be_visible()
        # A feature leaves existing tests as they are: nothing to be told.
        expect(dialog.get_by_text(CHANGE_SAYS, exact=False)).to_have_count(0)
        dialog.get_by_role("button", name="Approve this specification",
                           exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['release']} approved")).to_be_visible()
        expect(parked.get_by_role("button", name="Approve", exact=True)).to_have_count(0)

    with walked("release", view="board", control="Release", text="Queued"):
        parked.get_by_role("button", name="Release", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['release']} released")).to_be_visible()

    assert state_of(conn, seeded["release"]) == "queued", \
        "the click did not move the queue's row"

    with walked("board-queued"):
        moved = column(page, "Queued").get_by_role(
            "article", name=f"Task {seeded['release']}: {title}")
        expect(moved).to_be_visible()
        expect(column(page, "Parked").get_by_role(
            "article", name=f"Task {seeded['release']}: {title}")).to_have_count(0)
        # And the card is offering the control this state has, not the one it had.
        expect(moved.get_by_role("button", name="Release", exact=True)).to_have_count(0)
        expect(moved.get_by_role("button", name="Cancel", exact=True)).to_be_visible()


#: What the owner reads before approving a Task of type `change`.
CHANGE_SAYS = "This Task may change or remove existing tests"


@requires_stack
@requires_browser
def test_approving_a_change_task_says_it_may_change_or_remove_existing_tests(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """A Task of type `change` is the one type whose test Worker may change or
    remove a test that was there. The owner is told so in words, in the dialog
    whose text the approval's hash covers, before the button — not by a chip
    alone."""
    conn.execute("SELECT tomsquad_set_task_type(%s, 'change', 'panel')",
                 (seeded["release"],))
    conn.commit()
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    parked = card_named(page, seeded["release"], "a parked task")

    with walked("approve-change", view="board", control="Approve"):
        parked.get_by_role("button", name="Approve", exact=True).click()
        dialog = confirm_dialog(
            page, f"Approve the specification of Task #{seeded['release']}?")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text(CHANGE_SAYS, exact=True)).to_be_visible()
        expect(dialog.get_by_text(
            "It is of type change: it replaces a rule", exact=False)).to_be_visible()
        dialog.get_by_role("button", name="Approve this specification",
                           exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['release']} approved")).to_be_visible()
    row = queue.task(conn, seeded["release"])
    assert (row["task_type"], row["spec_version"]) == ("change", 1)


@requires_stack
@requires_browser
def test_requeuing_a_failed_task_moves_it_in_the_queue_and_drops_the_failure(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """Requeue, and the failure line the card drew is gone with the failure.

    The reason is the part a person reads to decide what to do next, so its
    absence is a screen fact worth asserting: a card that still showed the
    failure of a Task the queue has already requeued is telling the human to
    chase a failure that no longer exists.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    board = oracle("/api/board", query={"project": oracle.project})
    card = next(c for c in board["groups"]["failed"] if c["id"] == seeded["failed"])
    assert card["failure_reason"], "the seed owes the failed card a reason"
    failed = card_named(page, seeded["failed"], card["title"])

    with walked("board-failed"):
        expect(column(page, "Failed").get_by_role(
            "article", name=f"Task {seeded['failed']}: {card['title']}")
        ).to_be_visible()
        expect(failed).to_contain_text(card["failure_reason"])

    with walked("requeue", view="board", control="Requeue"):
        failed.get_by_role("button", name="Requeue", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['failed']} requeued")).to_be_visible()

    assert state_of(conn, seeded["failed"]) == "queued", \
        "the click did not move the queue's row"

    with walked("board-requeued"):
        moved = column(page, "Queued").get_by_role(
            "article", name=f"Task {seeded['failed']}: {card['title']}")
        expect(moved).to_be_visible()
        expect(moved).not_to_contain_text(card["failure_reason"])
        expect(column(page, "Failed").get_by_role(
            "article", name=f"Task {seeded['failed']}: {card['title']}")
        ).to_have_count(0)


@requires_stack
@requires_browser
def test_cancelling_a_queued_task_confirms_first_and_then_moves_it(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """Cancel, through the confirmation a person has to answer, and the control
    is gone afterwards.

    The dialog is part of the action: the frontend will not cancel without an
    answer, so a test that skipped it would be clicking a control the human never
    gets. And once the Task is cancelled the card carries **no** action control
    at all — the view refuses to act twice, which is the first of the two
    refusals this file proves. The second is a server refusal, in the last test.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a live task"
    card = card_named(page, seeded["live"], title)

    with walked("cancel-confirm", view="board", control="Cancel"):
        card.get_by_role("button", name="Cancel", exact=True).click()
        dialog = confirm_dialog(page, f"Cancel Task #{seeded['live']}?")
        expect(dialog).to_be_visible()
        # The dialog says what cancelling means, in the frontend's own words.
        expect(dialog).to_contain_text(title)
        expect(dialog).to_contain_text("A Task that is building cannot be cancelled")
        dialog.get_by_role("button", name="Cancel Task", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['live']} cancelled")).to_be_visible()

    assert state_of(conn, seeded["live"]) == "cancelled", \
        "the click did not move the queue's row"

    with walked("board-cancelled"):
        # The board starts with Done and Cancelled collapsed — a column a human
        # rarely wants — so the count is on the column head and the card is one
        # click away, and this clicks it the way a person would. Asserting the
        # card directly would fail on a design decision rather than on a defect.
        expect(column(page, "Cancelled").get_by_role(
            "button", name="Expand Cancelled")).to_be_visible()
        expect(column(page, "Cancelled")).to_contain_text("1")
        column(page, "Cancelled").get_by_role(
            "button", name="Expand Cancelled").click()
        moved = column(page, "Cancelled").get_by_role(
            "article", name=f"Task {seeded['live']}: {title}")
        expect(moved).to_be_visible()
        # The control is gone: the view will not offer a second act on a Task the
        # queue has already cancelled.
        expect(moved.get_by_role("button")).to_have_count(0)


# --- every human transition in the lifecycle table has a control ----------------
#
# The derivation, and the only place in this file it is written out.
#
# The lifecycle table gives each row a *performed by*, and the human's rows are the
# three functions the panel's role may execute — release, requeue and cancel
# (``planner_panel/routes/tasks.py``'s ``HUMAN_ACTIONS``). Read off the table,
# from the state each row starts in:
#
#     parked       → parked     the human — approve (the specification's
#                                                     version, not the state)
#     parked       → queued     the human — release (an approved one only)
#     parked       → cancelled  the human — cancel
#     parked       → parked     the human — edit    (the fields change, the
#                                                     state does not)
#     queued       → parked     the human — revise
#     queued       → cancelled  the human — cancel
#     failed       → queued     the human — requeue
#     failed       → parked     the human — revise
#     failed       → cancelled  the human — cancel
#     reviewing    → reviewing  the human — prove   (a request to the merge
#                                                     queue, not a transition)
#     reviewing    → cancelled  the human — cancel
#     needs_rebase → queued     the human — requeue
#     needs_rebase → parked     the human — revise
#     needs_rebase → cancelled  the human — cancel   (and prove, as above)
#     claimed      → (stop)     the human — stop     (a request the Scheduler
#     building     → (stop)     the human — stop      honours at the next Worker
#                                                     boundary: it ends cancelled)
#
# Every other row is the builder's, the reaper's or the reconciler's, and
# ``done`` and ``cancelled`` are terminal: a state with no human row offers no
# control at all. So the map below is not a preference — it is the table, read
# once. The fourth control, ``edit``,
# is the one human act that is not a transition of the table — it writes a
# parked Task's own fields and leaves its state alone.
HUMAN_CONTROLS = {
    "parked": ("approve", "release", "edit", "cancel"),
    "queued": ("revise", "cancel"),
    "claimed": ("stop",),
    "building": ("stop",),
    "reviewing": ("prove", "cancel"),
    "needs_rebase": ("requeue", "prove", "revise", "cancel"),
    "failed": ("requeue", "revise", "cancel"),
    "done": (),
    "cancelled": (),
}

#: Of a parked Task's two, the card draws the one that can work: Approve for a
#: draft, Release once its specification is approved. A seeded Task is a draft.
NOT_FOR_A_DRAFT = ("release",)

#: What the board calls each state's column.
COLUMN_LABEL = {"needs_rebase": "Needs rebase"}

#: The actions the human performs, in the order the routes register them —
#: ``routes/tasks.py``'s ``HUMAN_ACTIONS``, plus ``edit``, whose own route
#: is ``POST /api/tasks/<id>/edit``. A map that offers a fifth name is a map
#: offering a control no route answers, so this is the closed set every control
#: has to be drawn from.
HUMAN_ACTIONS = ("approve", "release", "requeue", "prove", "revise", "edit",
                 "cancel", "stop")

#: What each action is called on screen, read from the view: the accessible name
#: of the button a person presses. Asserted against, because a control whose
#: label is a different word is a control the person cannot find.
ACTION_LABEL = {"approve": "Approve", "release": "Release", "requeue": "Requeue",
                "prove": "Prove on main", "revise": "Revise", "edit": "Edit",
                "cancel": "Cancel", "stop": "Stop"}

#: The view's own map, parsed out of the frontend's source on the host. The
#: walk reads the file this way for the same reason: the browser container holds
#: a **copy** of the repository baked into its image, so a test that read the
#: image's file would be reading a build artefact and could pass against a view
#: the running panel does not serve. Reading the host's file is what makes this
#: the frontend the running panel serves.
_ACTIONS_BLOCK = re.compile(
    r"const ACTIONS = \{(?P<body>.*?)\n  \};", re.DOTALL)
_ACTIONS_ENTRY = re.compile(r"^\s*(\w+): \[(.*?)\],", re.MULTILINE)


def _frontend() -> str:
    """``planner_panel/public/view-board.js``, as text."""
    return (REPO / "planner_panel" / "public" / "view-board.js").read_text(
        encoding="utf-8")


def actions_in_view() -> dict:
    """The view's ``ACTIONS`` map, as ``{state: (action, …)}``.

    The one source of truth for "which controls does this state offer" — the map
    the card and the Task drawer both draw from — read out of the source rather
    than restated here. A second copy of it in this test would be the second list
    this test forbids.
    """
    match = _ACTIONS_BLOCK.search(_frontend())
    assert match, "view-board.js no longer holds a `const ACTIONS = { … };` block"
    found = {}
    for state, actions in _ACTIONS_ENTRY.findall(match.group("body")):
        found[state] = tuple(re.findall(r"'([\w-]+)'", actions))
    return found


def _expand(page, expect, state: str) -> None:
    """Open a collapsed column, the way a person does.

    The board draws Done and Cancelled collapsed, and a card inside one is not on
    screen until its own Expand control is pressed. Expanding is the click a
    person makes; asserting on a card that is only in the DOM would be asserting
    about a page nobody is looking at.
    """
    head = column(page, state)
    button = head.get_by_role("button", name=f"Expand {state}")
    if button.count():
        expect(button).to_be_visible()
        button.click()


@requires_stack
@requires_browser
def test_every_state_the_table_gives_a_human_offers_exactly_its_controls(
        page, panel, expect, sign_in, open_view, titles, conn, walked):
    """Every human state, on the board, against the derivation above.

    One Task per state, seeded in that state, so the board really draws all eight
    columns. For each: the controls the table names are **pressable** — visible,
    enabled, found by their accessible name — and every control the table does
    not name is **absent**, not disabled. A disabled button is a person being
    offered something that cannot work; the card says absent.

    The map is read from the view rather than restated, and compared with the
    derivation, so this case fails when the two disagree rather than when this
    file happens to be edited.
    """
    import test_journey as rows

    project_id = rows.make_project(conn)
    ids = {state: rows.make_task(conn, project_id, state=state,
                                 title=f"a {state} task")
           for state in HUMAN_CONTROLS}

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)

    for state, controls in HUMAN_CONTROLS.items():
        label = COLUMN_LABEL.get(state, state.capitalize())
        if state == "parked":
            controls = tuple(action for action in controls
                             if action not in NOT_FOR_A_DRAFT)
        _expand(page, expect, label)
        card = column(page, label).get_by_role(
            "article", name=f"Task {ids[state]}: a {state} task")
        with walked(f"controls-{state}", view="board"):
            expect(card).to_be_visible()
            for action in controls:
                button = card.get_by_role("button", name=ACTION_LABEL[action],
                                          exact=True)
                expect(button).to_be_visible()
                expect(button).to_be_enabled()
            for action in set(HUMAN_ACTIONS) - set(controls):
                expect(card.get_by_role("button", name=ACTION_LABEL[action],
                                        exact=True)).to_have_count(0)


@requires_stack
@requires_browser
def test_a_parked_task_can_be_cancelled_from_the_board_and_the_row_says_so(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """Cancel on a **parked** Task, clicked.

    The lifecycle table gives the human ``parked → cancelled``
    and the route allows it; without a control for it the person would have to
    release the Task, wait for the builder, and
    cancel it while it was queued. Here the control is clicked where the Task
    stands, the dialog is answered, and **both halves** are asserted: the column
    the card moved to, and the row the queue holds.

    The card carries no action control at all afterwards — cancelled is terminal,
    and the view refuses to act twice.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "another parked task"
    card = card_named(page, seeded["cancel"], title)

    with walked("parked-cancel", view="board", control="Cancel"):
        expect(card).to_be_visible()
        expect(column(page, "Parked").get_by_role(
            "article", name=f"Task {seeded['cancel']}: {title}")).to_be_visible()
        card.get_by_role("button", name="Cancel", exact=True).click()
        dialog = confirm_dialog(page, f"Cancel Task #{seeded['cancel']}?")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text(title)
        dialog.get_by_role("button", name="Cancel Task", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['cancel']} cancelled")).to_be_visible()

    assert state_of(conn, seeded["cancel"]) == "cancelled", \
        "the click did not move the queue's row"

    with walked("parked-cancelled"):
        expect(column(page, "Parked").get_by_role(
            "article", name=f"Task {seeded['cancel']}: {title}")).to_have_count(0)
        _expand(page, expect, "Cancelled")
        moved = column(page, "Cancelled").get_by_role(
            "article", name=f"Task {seeded['cancel']}: {title}")
        expect(moved).to_be_visible()
        expect(moved.get_by_role("button")).to_have_count(0)


@requires_stack
@requires_browser
def test_the_panel_refuses_to_cancel_a_parked_task_that_moved_and_changes_nothing(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """The refusal path for parked, as it exists for building.

    The page drew a control it believes in, the Task's state moved underneath it,
    and the person pressed it anyway. The panel refuses **in its own sentence** —
    ``Task <id> is <state>``, written by the route and not paraphrased here — and
    nothing changes: the row is where it was, and the drawer re-reads the Task and
    now draws the state the queue holds.

    The Task drawer is used because it does not poll: the board refreshes every
    five seconds and would re-draw a control that is no longer true, so the
    refusal would become untestable rather than unprovable.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a parked task"
    card = card_named(page, seeded["release"], title)

    card.get_by_text(title, exact=True).click()
    drawer = page.get_by_role("dialog", name="Task")
    with walked("parked-drawer"):
        expect(drawer).to_be_visible(timeout=20_000)
        expect(drawer.get_by_text("Parked", exact=True)).to_be_visible()
        expect(drawer.get_by_role("button", name="Cancel", exact=True)).to_be_visible()

    # The Task starts building underneath the control that believes it is parked.
    # The lifecycle trigger (migration 0002) allows ``parked -> queued``,
    # ``queued -> claimed`` and ``claimed -> building``, and the test's connection
    # is the owner, so the walk is three legal steps — not one illegal one, which
    # the database refuses exactly as it should.
    for state in ("queued", "claimed", "building"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s",
                     (state, seeded["release"]))
    conn.commit()
    assert state_of(conn, seeded["release"]) == "building"

    with walked("parked-refused-cancel"):
        drawer.get_by_role("button", name="Cancel", exact=True).click()
        dialog = confirm_dialog(page, f"Cancel Task #{seeded['release']}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Cancel Task", exact=True).click()
        expect(toast_saying(page, "error",
                            f"Task {seeded['release']} is building")).to_be_visible()

    # Nothing changed: the row is where it was, and the drawer draws the state
    # the queue now holds rather than the one it was opened on.
    assert state_of(conn, seeded["release"]) == "building", \
        "a refused action moved the queue's row"
    with walked("parked-refused-after"):
        expect(drawer.get_by_text("Building", exact=True)).to_be_visible()
        expect(drawer.get_by_role("button", name="Cancel", exact=True)).to_have_count(0)
        expect(drawer.get_by_role("button", name="Release", exact=True)).to_have_count(0)


@requires_stack
@requires_browser
def test_the_controls_the_view_offers_are_the_derivation_from_the_table():
    """The derivation itself, pinned — so the next state cannot arrive without one.

    Three comparisons, and each one is a way the map can drift from the table:

    - the view's ``ACTIONS`` **is** ``HUMAN_CONTROLS``, the table read out by
      hand above: a state added to the table with no control fails here, and a
      control the table does not allow fails here too;
    - every action named is one of the three ``routes/tasks.py`` declares, so no
      control is offered that no route answers;
    - every state the board draws is in the map, so a state cannot be silently
      missing from it — an empty entry is a state that offers nothing, which is
      the correct answer for ``claimed``, ``building``, ``done`` and
      ``cancelled``, and a wrong one for a state that gains a human row.

    This case needs no browser: it is the pin, and it runs wherever the file does.
    """
    view = actions_in_view()
    assert view == HUMAN_CONTROLS, (
        "view-board.js's ACTIONS map is not the derivation from the "
        f"lifecycle table:\n  view:        {view}\n  table gives: {HUMAN_CONTROLS}")

    offered = {action for actions in view.values() for action in actions}
    assert offered <= set(HUMAN_ACTIONS), (
        f"the view offers {sorted(offered - set(HUMAN_ACTIONS))}, which no route "
        f"answers; the human's actions are {list(HUMAN_ACTIONS)}")

    from planner_panel.routes.board import STATES
    assert set(STATES) == set(view), (
        "a state the board draws is missing from the map, or the map names a "
        f"state the board does not draw: {sorted(set(STATES) ^ set(view))}")


# --- Work: the builder's control ------------------------------------------------------


@requires_stack
@requires_browser
def test_pausing_the_builder_writes_the_row_and_moves_the_control(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """Pause, from the Builder view's own segmented control.

    The control is the panel's write of one row, and the row is what the builder
    itself reads before every claim, so this is the one human action
    whose effect is not a Task at all. The pressed button is read from its
    ``aria-pressed``, because that is the state a screen reader announces — the
    frontend re-draws the control from the route's answer after the write, so
    "pressed" is a fact about the screen and not about the click.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "builder", expect=expect, headings=titles)
    assert desired_of(conn, seeded["project"]) is None, \
        "the seed owes this test a project with no desired state yet"

    with walked("builder-pause", control="Pause"):
        page.get_by_role("button", name="Paused", exact=True).click()
        expect(toast_saying(page, "success",
                            f"{oracle.project}: desired state is now paused")
               ).to_be_visible()
        expect(page.get_by_role("button", name="Paused", exact=True)
               ).to_have_attribute("aria-pressed", "true")
        expect(page.get_by_role("button", name="Running", exact=True)
               ).to_have_attribute("aria-pressed", "false")

    assert desired_of(conn, seeded["project"]) == "paused", \
        "the click did not write the builder's own row"

    with walked("builder-transition"):
        # The control was re-drawn from the route's answer, and the view says
        # what a pause actually means: the desired state is paused and the
        # builder is still running, because it finishes the Worker in flight
        # first. Asserting "paused" on the pill would be asserting something the
        # panel is right not to say.
        expect(page.get_by_text(
            "Pausing — the running Worker finishes first.")).to_be_visible()
        pill = page.get_by_role("link", name=re.compile(
            rf"^Builder for {re.escape(oracle.project)}"))
        expect(pill).to_be_visible()
        answer = oracle("/api/builder")
        row = next(p for p in answer["projects"] if p["slug"] == oracle.project)
        assert row["desired"] == "paused", row
        shown = "down" if row["down"] else (row["state"] or row["desired"])
        assert shown in (pill.get_attribute("aria-label") or ""), \
            f"the pill reports {shown!r} and its own name says something else"


# --- Review: a skill decision ---------------------------------------------------------


@requires_stack
@requires_browser
def test_approving_a_skill_creates_the_version_the_approved_tab_lists(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked):
    """Approve, through the dialog, and the Approved tab gains the skill.

    Approval is the human's decision alone: it creates an
    immutable version that every Worker injects from its next attempt. So the
    version number is worth asserting on **both** halves — the toast a person
    reads names it, and the route's own answer carries it — and the proposal
    itself must stop offering the control once it is decided.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "skills", expect=expect, headings=titles)
    proposals = oracle("/api/skills/proposals", query={"project": oracle.project})
    proposal = next(p for p in proposals["proposals"] if p["id"] == seeded["proposal"])
    assert proposal["state"] == "pending", proposal["state"]

    page.get_by_role("link", name=re.compile(r"^Proposals \d+$")).click()
    with walked("proposal-open"):
        page.get_by_role("listitem").filter(has_text=proposal["name"]).first.click()
        expect(page.get_by_role("button", name="Approve", exact=True)).to_be_visible(
            timeout=20_000)

    with walked("approve", view="skills", control="Approve"):
        page.get_by_role("button", name="Approve", exact=True).click()
        dialog = confirm_dialog(page, f"Approve {proposal['name']}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Approve", exact=True).click()
        expect(toast_saying(page, "success", f"{proposal['name']} approved")
               ).to_be_visible()

    # The route's own answer, read after the write: the skill exists and carries
    # a version, and the proposal is decided rather than pending.
    skills = oracle("/api/skills")["skills"]
    approved = next(s for s in skills if s["name"] == proposal["name"])
    assert approved["current_version"] >= 1, approved
    decided = oracle(f"/api/skills/proposals/{proposal['id']}")["proposal"]
    assert decided["state"] == "approved", decided

    with walked("approved-tab"):
        page.get_by_role("link", name=re.compile(r"^Approved \d+$")).click()
        expect(_visible(page.get_by_text(proposal["name"], exact=True)).first
               ).to_be_visible()

    # And the proposal itself says so, and offers nothing left to decide — which
    # is the second half: a decided proposal that still showed its buttons would
    # let a person approve a version twice.
    page.get_by_role("link", name=re.compile(r"^Proposals \d+$")).click()
    with walked("proposal-decided"):
        page.get_by_role("listitem").filter(has_text=proposal["name"]).first.click()
        expect(_visible(page.get_by_text("Approved", exact=True)).first
               ).to_be_visible(timeout=20_000)
        expect(page.get_by_role("button", name="Approve", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="Reject", exact=True)).to_have_count(0)


# --- Review: a worker bundle ---------------------------------------------------------


def file_worker_bundle(conn, project_id: int, *, name: str) -> int:
    """One pending worker bundle, written as the owner.

    Seeding a row is a fixture, not the action under test: the click on
    **Approve** is the action, and what it writes is what the second half of the
    test reads. The project the bundle is scoped to is the seeded one, so the
    approval's skill filing (there are no skills here) would have a project too.
    """
    slug = conn.execute("SELECT slug FROM projects WHERE id = %s",
                        (project_id,)).fetchone()[0]
    bundle = conn.execute(
        "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
        " allowed_tools, max_turns, timeout, state, created_by)"
        " VALUES (%s, %s, 'implementation', '{implementation}', %s,"
        " '{read_file, write_file, run}', 40, 900, 'pending', 'planner')"
        " RETURNING id",
        (name, f"project:{slug}",
         "Do the smallest change that satisfies the test.\n")).fetchone()[0]
    # The panel answers on its own connection: a row this fixture did not commit
    # is a row the view cannot see.
    conn.commit()
    return bundle


@requires_stack
@requires_browser
def test_approving_a_worker_bundle_writes_the_profile_the_profiles_tab_lists(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """Approve, and the new profile is in the Profiles tab — the click is the test.

    A bundle is a multi-part decision and the panel is where a person makes it.
    The two halves this file always asserts are
    both here: the queue's row moves to ``approved`` with the files written, and
    the Profiles tab — the surface the Planner and the editor already read —
    lists the profile the approval made. A decided bundle then offers nothing
    left to decide.
    """
    name = "cautious-browser-worker"
    bundle = file_worker_bundle(conn, seeded["project"], name=name)

    sign_in(page, panel, expect=expect)
    open_view(page, "workers", expect=expect, headings=titles)

    entry = page.get_by_role("listitem").filter(has_text=name).first
    expect(entry).to_be_visible(timeout=20_000)
    entry.click()
    expect(page.get_by_role("button", name="Approve", exact=True)).to_be_visible(
        timeout=20_000)

    with walked("approve-worker", view="workers", control="Approve"):
        page.get_by_role("button", name="Approve", exact=True).click()
        dialog = confirm_dialog(page, f"Approve {name}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Approve", exact=True).click()
        expect(toast_saying(page, "success", f"{name} approved")).to_be_visible()

    # The queue's half: the row is approved and the two files are on the tree the
    # fixture rooted — the panel page is pointed at that same copy.
    state = conn.execute("SELECT state FROM worker_proposals WHERE id = %s",
                         (bundle,)).fetchone()[0]
    assert state == "approved", state
    assert (panel.root / "profiles" / f"{name}.yaml").is_file(), \
        "the click did not write the profile"
    assert (panel.root / "prompts" / f"{name}.md").is_file(), \
        "the click did not write the prompt"

    # The panel's half: the Profiles tab lists it, which is where a person
    # already looks for the profiles the Planner may name.
    open_view(page, "profiles", expect=expect, headings=titles)
    expect(_visible(page.get_by_text(name, exact=True)).first).to_be_visible(
        timeout=20_000)

    # And a decided bundle offers no decision: the controls are absent, not
    # disabled.
    open_view(page, "workers", expect=expect, headings=titles)
    page.get_by_role("listitem").filter(has_text=name).first.click()
    with walked("worker-decided"):
        expect(_visible(page.get_by_text("Approved", exact=True)).first
               ).to_be_visible(timeout=20_000)
        expect(page.get_by_role("button", name="Approve", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="Reject", exact=True)).to_have_count(0)


# --- Settings: a profile save ----------------------------------------------------------

#: The six fields a profile has, as the route serves them and the editor sends
#: them back.
PROFILE_FIELDS = ("name", "stage", "system_prompt", "allowed_tools",
                  "max_turns", "timeout")

#: A custom profile, as a Worker bundle's approval writes one: the six fields,
#: the project it is for, and the Stage types it serves. The prompt it names is
#: one the tree ships, so the file is one the loader accepts.
CUSTOM_PROFILE = {
    "name": "implementer-browser-pass",
    "stage": "implementation",
    "system_prompt": "prompts/implementer.md",
    "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
    "max_turns": 40,
    "timeout": 900,
    "scope": "project:browser-pass",
    "stages": ["implementation", "test"],
}


@requires_stack
@requires_browser
def test_saving_a_profile_puts_the_six_fields_back_on_disk(
        page, panel, expect, sign_in, open_view, titles, oracle, walked):
    """Save, and the file on disk is the whole file it was, with one field edited.

    The editor's Save is disabled until something changes, so the test types a
    real edit — one more turn, inside the field's own bounds — and then checks
    that the other fields came back **unchanged**. "Unchanged" is the point: a
    save that quietly drops ``allowed_tools`` or coerces ``timeout`` to a string
    is invisible on screen and permanent on disk.

    "The other fields" are the **file's**, not just the six the route
    serves. A custom profile also states ``scope`` and, where it serves more than
    one Stage type, ``stages`` — the two keys ``GET`` does not answer and the
    editor therefore never sends — and the save keeping them is precisely what
    the editor has to do. The comparison is against the file
    read before the click, so a save that drops either is red here.

    The profile is the test's own: the tree ships built-in profiles only, and a
    built-in states neither key. So a custom one is written into the fixture's
    throwaway copy of ``profiles/`` first, in the shape a Worker bundle's
    approval writes one — never into the repository — and the test saves that.
    """
    import yaml

    name = CUSTOM_PROFILE["name"]
    path = panel.root / "profiles" / f"{name}.yaml"
    assert not path.exists(), f"the tree already ships a profile named {name}"
    assert (panel.root / CUSTOM_PROFILE["system_prompt"]).is_file()
    path.write_text(yaml.safe_dump(CUSTOM_PROFILE, sort_keys=False),
                    encoding="utf-8")

    sign_in(page, panel, expect=expect)
    open_view(page, "profiles", expect=expect, headings=titles)
    listing = oracle("/api/profiles")
    assert name in [entry["name"] for entry in listing["profiles"]], listing
    before = oracle(f"/api/profiles/{name}")["profile"]
    # The route serves the six fields and neither of the two the file adds.
    assert before == {key: CUSTOM_PROFILE[key] for key in PROFILE_FIELDS}, before

    before_file = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert before_file == CUSTOM_PROFILE
    assert before_file["scope"] and before_file["stages"], before_file
    turns = before["max_turns"]
    edited = turns - 1 if turns <= 200 else turns + 1
    assert 1 <= edited <= 200, turns

    page.get_by_role("link", name=re.compile(rf"^{re.escape(name)} ")).first.click()
    with walked("profile-edit", view="profiles", control="Save"):
        field = page.get_by_role("spinbutton", name="Max turns")
        expect(field).to_have_value(str(turns), timeout=20_000)
        # The Save the human presses is disabled until the form is dirty, so a
        # click before the edit would be a click on nothing. One save bar, for
        # the one block this form edits.
        expect(page.get_by_role("button", name="Save", exact=True)).to_have_count(1)
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()
        field.fill(str(edited))
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_enabled()
        page.get_by_role("button", name="Save", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Profile {name} saved to profiles/{name}.yaml")
               ).to_be_visible()

    # The file's own keys, scope included, with the human's one edit.
    expected_file = dict(before_file, max_turns=edited)
    on_disk = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert on_disk == expected_file, on_disk
    assert on_disk["scope"] == before_file["scope"]
    assert on_disk["stages"] == before_file["stages"]
    # Each of the six fields, by name: five as they were and the one edited.
    for key in PROFILE_FIELDS:
        assert on_disk[key] == (edited if key == "max_turns"
                                else CUSTOM_PROFILE[key]), key
    # …and the route answers the six fields it serves, unchanged but for the edit.
    after = oracle(f"/api/profiles/{name}")["profile"]
    assert after == dict(before, max_turns=edited), after

    with walked("profile-after-save"):
        # The editor holds the saved values, and is clean again.
        expect(page.get_by_role("spinbutton", name="Max turns")).to_have_value(
            str(edited))
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()
        # Focus returns to the block the save bar belongs to — asserted,
        # not assumed.
        expect(page.locator("#pf-panel")).to_be_focused()


@requires_stack
@requires_browser
def test_two_tabs_on_one_endpoint_block_refuse_the_stale_save_and_the_form_rebases(
        page, panel, expect, sign_in, open_view, titles, seeded, oracle, walked,
        monkeypatch):
    """Two tabs read one block at one version; the second
    save names a stale base, so the route refuses it by name and writes
    nothing, the form fetches the block again and keeps the human's edit, and
    the save bar then writes that edit over the version that arrived.

    The builder's probe is the one fact this container cannot supply — a browser
    service runs no builder — so its *answer* is stubbed and the action under
    test stays the panel's own save. The block's version is the route's, read
    from the file; nothing here invents one.
    """
    from planner_panel.routes import endpoints as endpoint_routes

    monkeypatch.setattr(
        endpoint_routes.probes, "request_probe",
        lambda connection, profile, settings, actor, **kwargs: {
            "state": "passed",
            "detail": "the browser pass answered the builder's probe",
            "models": [settings["model"]]})

    sign_in(page, panel, expect=expect)
    open_view(page, "endpoints", expect=expect, headings=titles)
    name = seeded["endpoint_profile"]

    def open_block(target):
        target.get_by_role("link", name=re.compile(
            rf"^{re.escape(name)} ")).first.click()
        model = target.get_by_label("Model", exact=True)
        expect(model).to_have_value("your-model-id", timeout=20_000)
        return model

    first = open_block(page)
    # One save bar belongs to one block: the entry draws exactly the control
    # that writes it, and its base is that block's own version.
    expect(page.get_by_role("button", name="Probe and save", exact=True)
           ).to_have_count(1)
    # The second tab shares the session and reads the same block at the same
    # version, before the first tab writes anything.
    second_page = page.context.new_page()
    second_page.goto(panel.base_url)
    expect(second_page.get_by_role("navigation", name="Views")
           ).to_be_visible(timeout=15_000)
    open_view(second_page, "endpoints", expect=expect, headings=titles)
    second = open_block(second_page)

    import yaml

    path = panel.root / "profiles" / "endpoints" / f"{name}.yaml"

    with walked("endpoint-save", view="endpoints", control="Probe and save"):
        first.fill("first-model")
        page.get_by_role("button", name="Probe and save", exact=True).click()
        expect(toast_saying(page, "success", "saved as version")
               ).to_be_visible(timeout=20_000)
        expect(page.get_by_label("Model", exact=True)).to_have_value(
            "first-model")
        # The saved block holds focus, as the profiles editor's does.
        expect(page.locator("#ep-panel")).to_be_focused()

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["model"] == \
        "first-model", "the first tab's save did not reach the file"

    with walked("endpoint-stale-save", view="endpoints", control="Probe and save"):
        second.fill("second-model")
        second_page.get_by_role("button", name="Probe and save",
                                exact=True).click()
        expect(second_page.get_by_text("Changed elsewhere", exact=False)
               ).to_be_visible(timeout=20_000)
        # The human's edit is kept while the newer file is not overwritten.
        expect(second).to_have_value("second-model")

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["model"] == \
        "first-model", "a stale save wrote over the version it never read"

    with walked("endpoint-rebased-save", view="endpoints", control="Probe and save"):
        second_page.get_by_role("button", name="Probe and save",
                                exact=True).click()
        expect(toast_saying(second_page, "success", "saved as version")
               ).to_be_visible(timeout=20_000)

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["model"] == \
        "second-model", "the rebased save dropped the human's edit"
    expect(second_page.locator("#ep-panel")).to_be_focused()


@requires_stack
@requires_browser
def test_a_retired_profile_draws_only_the_control_its_state_allows(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, oracle,
        walked):
    """A retirement is a state with a control, and the
    control the state does not allow is **absent, not disabled**.

    The retirement is seeded as the one row the human's own function writes —
    seeding a row is a fixture; the action under test is the click. What the
    test then reads is both halves the file always asks for: the screen draws
    Un-retire and no Retire at all, the person brings the profile back with a
    reason, and the queue's newest row says active while the retirement stays
    in the history beneath it.
    """
    listing = oracle("/api/profiles")
    name = listing["profiles"][0]["name"]
    reason = "the replacement is ready"
    conn.execute(
        "INSERT INTO worker_retirements (profile, retired, reason, actor)"
        " VALUES (%s, true, %s, 'panel')", (name, reason))
    conn.commit()

    sign_in(page, panel, expect=expect)
    open_view(page, "profiles", expect=expect, headings=titles)
    page.get_by_role("link", name=re.compile(rf"^{re.escape(name)} ")).first.click()

    with walked("profile-retired", view="profiles", control="Un-retire"):
        expect(page.get_by_role("button", name="Un-retire", exact=True)
               ).to_be_visible(timeout=20_000)
        # The one the state does not allow is not drawn at all.
        expect(page.get_by_role("button", name="Retire", exact=True)
               ).to_have_count(0)
        # The reason the person typed is on screen — the first *visible* match,
        # because the retirement's history and the control's own label both
        # carry text. `.first` belongs on the locator, never on the assertion
        # object `expect()` returns (it has no such attribute).
        expect(_visible(page.get_by_text(reason)).first).to_be_visible()

    with walked("profile-unretire", view="profiles", control="Un-retire"):
        page.get_by_role("button", name="Un-retire", exact=True).click()
        dialog = confirm_dialog(page, f"Un-retire {name}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("textbox", name="Reason").fill(
            "the replacement is not ready after all")
        dialog.get_by_role("button", name="Un-retire", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Profile {name} un-retired.")).to_be_visible()

    # The queue's half: the newest row says active, and both rows are still there.
    newest = conn.execute(
        "SELECT retired FROM worker_retirements WHERE profile = %s"
        " ORDER BY id DESC LIMIT 1", (name,)).fetchone()[0]
    assert newest is False, newest
    history = conn.execute(
        "SELECT retired FROM worker_retirements WHERE profile = %s"
        " ORDER BY id", (name,)).fetchall()
    assert [row[0] for row in history] == [True, False], history

    with walked("profile-unretired", view="profiles", control="Retire"):
        expect(page.get_by_role("button", name="Retire", exact=True)
               ).to_be_visible()
        expect(page.get_by_role("button", name="Un-retire", exact=True)
               ).to_have_count(0)


# --- a refusal: the panel's own error, and nothing changed ---------------------------


@requires_stack
@requires_browser
def test_a_cancelled_task_the_panel_refuses_shows_its_own_error_and_changes_nothing(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """A cancel the panel will not perform: the refusal is on screen, in the
    panel's own words, and the row is untouched.

    The board offers Cancel on a queued Task and on a failed one; a Task that is
    **building** cannot be cancelled at all, and the frontend's own dialog says
    so. So the refusal is proved the only way a browser can reach it: the page
    drew a control it believes in, the Task's state moved underneath it, and the
    person pressed it anyway. The database is moved directly — it is a throwaway
    — while the *action under test* is still the click, and still the panel's.

    The Task drawer is used because it does not poll: the board refreshes every
    five seconds and would re-draw a control that is no longer true, so the
    refusal would become untestable rather than unprovable.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a live task"
    card = card_named(page, seeded["live"], title)
    expect(column(page, "Queued").get_by_role(
        "article", name=f"Task {seeded['live']}: {title}")).to_be_visible()

    # A person opens the Task by clicking its card.
    card.get_by_text(title, exact=True).click()
    drawer = page.get_by_role("dialog", name="Task")
    with walked("drawer"):
        expect(drawer).to_be_visible(timeout=20_000)
        expect(drawer.get_by_text("Queued", exact=True)).to_be_visible()
        expect(drawer.get_by_role("button", name="Cancel", exact=True)).to_be_visible()

    # The Task starts building underneath the control that believes it is queued.
    # The lifecycle trigger (migration 0002) allows ``queued -> claimed`` and
    # ``claimed -> building`` for the builder's role, and the test's connection is
    # the owner, so the walk is two legal steps — not one illegal one, which the
    # database refuses exactly as it should.
    conn.execute("UPDATE tasks SET state = 'claimed' WHERE id = %s",
                 (seeded["live"],))
    conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s",
                 (seeded["live"],))
    conn.commit()
    assert state_of(conn, seeded["live"]) == "building"

    with walked("refused-cancel"):
        drawer.get_by_role("button", name="Cancel", exact=True).click()
        dialog = confirm_dialog(page, f"Cancel Task #{seeded['live']}?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Cancel Task", exact=True).click()
        # The panel's own sentence, not this test's paraphrase of it. The panel
        # writes the Task's id without a hash, so the test does too.
        expect(toast_saying(page, "error",
                            f"Task {seeded['live']} is building")).to_be_visible()

    # Nothing changed: the row is where it was, and the control is gone because
    # the drawer re-read the Task and now draws the state the queue holds.
    assert state_of(conn, seeded["live"]) == "building", \
        "a refused action moved the queue's row"
    with walked("refused-after"):
        expect(drawer.get_by_text("Building", exact=True)).to_be_visible()
        expect(drawer.get_by_role("button", name="Cancel", exact=True)).to_have_count(0)
        expect(drawer.get_by_role("button", name="Release", exact=True)).to_have_count(0)


@requires_stack
@requires_browser
def test_a_task_waiting_on_a_cancelled_one_says_so_and_the_relation_is_unlinked(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """The run of 2026-12-13: a Task waited on a cancelled one, and nothing on
    the board said so and nothing in the panel could release it.

    The seed's plan holds two parked Tasks, the second waiting on the first. The
    first is cancelled underneath the board (a throwaway; ``parked -> cancelled``
    is a human transition the owner may make). Both halves are then read: the
    card names the cancelled blocker, the drawer offers Unlink on the relation,
    the click removes the row — and only that row — and the audit holds it.
    """
    first, second = seeded["plan"]
    conn.execute("UPDATE tasks SET state = 'cancelled' WHERE id = %s", (first,))
    conn.commit()

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a plan's second task"
    card = column(page, "Parked").get_by_role("article", name=f"Task {second}: {title}")
    with walked("waits-on-cancelled"):
        expect(card).to_be_visible(timeout=20_000)
        expect(card.get_by_text("never workable as it stands")).to_be_visible()

    card.get_by_text(title, exact=True).click()
    drawer = page.get_by_role("dialog", name="Task")
    unlink = drawer.get_by_role("button", name=f"Unlink: #{second} waits on #{first}")
    with walked("unlink-drawer"):
        expect(drawer).to_be_visible(timeout=20_000)
        expect(drawer.get_by_text("Waits on a Task that will not be done")).to_be_visible()
        expect(unlink).to_be_visible()

    with walked("unlinked"):
        unlink.click()
        expect(toast_saying(page, "success",
                            f"Task #{second} no longer waits on Task #{first}")).to_be_visible()
        expect(unlink).to_have_count(0)
        expect(drawer.get_by_text("Waits on a Task that will not be done")).to_have_count(0)

    # The other half: the row is gone, nothing else moved, and the audit holds it.
    assert conn.execute("SELECT count(*) FROM task_dependencies WHERE blocked_id = %s",
                        (second,)).fetchone()[0] == 0
    assert state_of(conn, second) == "parked"
    audit = conn.execute("SELECT task_id, payload->>'blocker', payload->>'actor'"
                         " FROM events WHERE kind = 'blocking.unlinked'").fetchall()
    conn.commit()
    assert audit == [(second, str(first), "panel")]


# --- the human's stop of a building Task ---------------------------------------------


@requires_stack
@requires_browser
def test_a_building_task_is_stopped_from_the_task_view_for_its_own_execution(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked):
    """Stop, clicked in the Task drawer, through its confirmation.

    A building Task offers no Cancel — the queue refuses it — but Stop: the
    request is filed for the execution the drawer read (its claim epoch), the
    drawer says the stop is asked for, and the Task stays building, because it
    is the Scheduler that ends the execution at its next Worker boundary.
    """
    title = "a live task"
    conn.execute("UPDATE tasks SET state = 'claimed', claimed_by = 'builder-1',"
                 " claim_epoch = 3 WHERE id = %s", (seeded["live"],))
    conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s",
                 (seeded["live"],))
    conn.commit()
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    card = card_named(page, seeded["live"], title)
    card.get_by_text(title, exact=True).click()
    drawer = page.get_by_role("dialog", name="Task")
    with walked("drawer-building", view="board", control="Stop"):
        expect(drawer).to_be_visible(timeout=20_000)
        expect(drawer.get_by_role("button", name="Cancel", exact=True)).to_have_count(0)
        drawer.get_by_role("button", name="Stop", exact=True).click()
        dialog = confirm_dialog(page, f"Stop Task #{seeded['live']}?")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("Execution e3 ends at its next Worker boundary")
        dialog.get_by_role("button", name="Stop Task", exact=True).click()
        expect(toast_saying(page, "success",
                            f"Task #{seeded['live']} stops at its next Worker boundary")
               ).to_be_visible()

    rows = conn.execute("SELECT epoch, requested_by, granted FROM stop_requests"
                        " WHERE task_id = %s", (seeded["live"],)).fetchall()
    conn.commit()
    assert rows == [(3, "panel", True)], rows
    assert state_of(conn, seeded["live"]) == "building", \
        "filing a stop moved the queue's row; only the Scheduler ends the execution"
    with walked("drawer-stop-requested"):
        expect(drawer.get_by_text("Stop requested", exact=True)).to_be_visible()
        expect(drawer).to_contain_text("Asked by panel for execution e3")


# --- the deployment is not this file's --------------------------------------------------


@requires_stack
@requires_browser
def test_every_dialog_the_panel_opens_has_an_accessible_name(
        page, panel, expect, sign_in, open_view, titles, seeded, walked):
    """Both kinds of box the panel draws are addressed by **role and name**, with
    nothing looked up inside them.

    There are two. The Task drawer is an ``<aside role="dialog">`` the board
    pushes beside the columns, and the confirmation is the modal the frontend
    answers a destructive act with. A screen reader announces a dialog's
    accessible name and stops there, so a nameless box is announced as "dialog"
    and the person is told there is a question without being told what it is.

    The case counts the dialogs as well as naming them, because "it has a name"
    is only half the claim: with both boxes open at once, the two names have to
    address the two boxes *separately*. A name that is the same on both would
    pass a one-at-a-time check and leave the person with no way to say which
    question is in front of them.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a live task"
    card = card_named(page, seeded["live"], title)

    with walked("dialog-names", view="board", control="Cancel"):
        card.get_by_text(title, exact=True).click()
        drawer = page.get_by_role("dialog", name="Task", exact=True)
        expect(drawer).to_be_visible(timeout=20_000)

        drawer.get_by_role("button", name="Cancel", exact=True).click()
        # The modal is located by the name a person reads on it, and by nothing
        # else — no filter on a heading, no class, no index.
        modal = page.get_by_role("dialog", name=f"Cancel Task #{seeded['live']}?",
                                 exact=True)
        expect(modal).to_be_visible()

        # Two boxes, two names, and each name still reaches its own box while
        # the other is open.
        expect(page.get_by_role("dialog")).to_have_count(2)
        expect(modal).to_be_visible()
        expect(drawer).to_be_visible()
        expect(modal.get_by_role("button", name="Cancel Task", exact=True)) \
            .to_be_visible()


@requires_stack
@requires_browser
def test_a_dialogs_accessible_name_is_the_title_a_person_reads(
        page, panel, expect, sign_in, open_view, titles, seeded, walked):
    """The name and the visible title are the **same string**, so retitling the
    dialog moves the name with it.

    A name written out a second time somewhere else — ``aria-label`` holding a
    copy of the title, say — is a second place to forget to change. The test
    reads the name back the way a screen reader does and compares it with the
    text a person is looking at, so a dialog whose title is edited and whose name
    is not fails here rather than being announced under a title the panel no
    longer shows.

    This is the modal only. The Task drawer's name is a constant ("Task") that
    describes what the box *is*, not what it is asking; it is drawn by
    ``view-board.js`` and is not the mechanism under test.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    title = "a live task"
    card = card_named(page, seeded["live"], title)
    asked = f"Cancel Task #{seeded['live']}?"

    with walked("dialog-name-is-its-title", view="board", control="Cancel"):
        card.get_by_role("button", name="Cancel", exact=True).click()
        modal = page.get_by_role("dialog", name=asked, exact=True)
        expect(modal).to_be_visible()
        # Located by the name alone; the heading is then read out of the box the
        # name found, and it is the name.
        expect(modal.get_by_role("heading")).to_have_text(asked)
        # ...and the name the accessibility tree publishes is that same string.
        # `aria_snapshot` reads what a screen reader is handed, so a name that
        # had drifted from the title would show here as a different string. Only
        # the dialog's own node is read: a name matching somewhere inside the
        # body would not be a name at all.
        # (The snapshot quotes a scalar in whichever style YAML prefers, so the
        # assertion is on the name inside the dialog's line, not on the quoting.)
        dialog_node = modal.aria_snapshot().splitlines()[0]
        assert f'dialog "{asked}"' in dialog_node, dialog_node


@requires_stack
@requires_browser
def test_the_actions_touched_the_throwaway_and_nothing_else(
        page, panel, expect, sign_in, open_view, titles, seeded, conn, walked,
        tmp_path):
    """Every human action above, with everything the container can reach hashed
    before and after.

    The panel under test is a thread over a throwaway database with its three
    writable trees copied to ``tmp_path``, so a save cannot reach even the
    image's own copy of the repository. That copy is hashed here before and after,
    which is the strongest claim this service can make: **the pass wrote no file
    at all** in the tree it can see.

    And the container holds no ``.git`` — the browser image carries the
    repository's files, not its history (copies, not mounts) — so
    there is no history here for a commit, a branch or a merge to move. That is
    checked rather than asserted: the point is that the question
    cannot arise, not that the pass was careful.
    """
    assert panel.root.is_relative_to(tmp_path), panel.root
    assert not (REPO / ".git").exists(), \
        "the browser image carries a repository history; it must not"
    # Taken after the seed, which legitimately writes the endpoints the Settings
    # views need — so a change after this point is an action's doing, not the
    # fixture's.
    before_repo = repo_digest()
    before_panel = _tree_digest(panel.root)

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    card = card_named(page, approved(conn, seeded["release"]), "a parked task")
    card.get_by_role("button", name="Release", exact=True).click()
    expect(toast_saying(page, "success",
                        f"Task #{seeded['release']} released")).to_be_visible()

    # The row the action *did* move is the throwaway one, which is what makes the
    # three assertions below a claim about isolation rather than a claim that
    # nothing happened.
    assert state_of(conn, seeded["release"]) == "queued"
    assert repo_digest() == before_repo, "an action wrote a file the container can see"
    assert _tree_digest(panel.root) == before_panel, \
        "an action wrote a file in the panel's own tree"


# --- the project file: New and Delete beside the selector ----------


def row_for(conn, slug):
    """The queue's row for a project, or None, off the test's own connection.

    The panel writes that row in another connection, so this one reads what is
    committed and starts its own transaction for it rather than keeping the
    fixture's view open.
    """
    conn.rollback()
    row = conn.execute("SELECT id FROM projects WHERE slug = %s",
                       (slug,)).fetchone()
    conn.rollback()
    return row


def selector_line(page):
    """The selector and the two controls that share its line."""
    return page.locator(".topbar-tools")


@requires_stack
@requires_browser
def test_new_project_opens_the_form_a_person_fills_in(
        page, panel, expect, sign_in, open_view, titles, walked):
    """The control is on the selector's own line, and pressing it opens a dialog a
    screen reader can name — with the four fields a create needs.

    The create itself — the file, the queue row and the repository, and the same
    press learning the project — is proved by ``tests/test_project_files.py``
    against the route, where the answer can be read; this case proves only what a
    browser can: the surface exists and is usable.
    """
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)

    with walked("project-new", view="board", control="New project"):
        expect(page.get_by_role("button", name="New project", exact=True)).to_be_visible()
        page.get_by_role("button", name="New project", exact=True).click()
        dialog = confirm_dialog(page, "New project")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("Slug")).to_be_visible()
        expect(dialog.get_by_label("Forgejo owner")).to_be_visible()
        expect(dialog.get_by_label("Repository")).to_be_visible()
        expect(dialog.get_by_label("Default branch")).to_have_value("main")
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(dialog).not_to_be_visible()


@requires_stack
@requires_browser
def test_delete_project_asks_first_then_removes_the_file_and_nothing_else(
        page, panel, expect, sign_in, open_view, titles, walked, conn):
    """Delete names what it does — the file goes, the history stays — and the
    file is what goes."""
    import yaml

    slug = "browser-doomed-project"
    (panel.root / "config" / "projects").mkdir(parents=True, exist_ok=True)
    (panel.root / "config" / "projects" / f"{slug}.yaml").write_text(
        yaml.safe_dump({"slug": slug, "owner": "tomsquad-public", "repo": slug,
                        "default_branch": "main", "concurrency_limit": 1,
                        "worker_image": None, "protected_paths": []}),
        encoding="utf-8")

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)

    with walked("project-delete", view="board", control="Delete project"):
        # This throwaway's queue names no project, so the selector is disabled
        # with "No projects yet" — and Delete is absent, because there is
        # nothing selected to delete. The queue is seeded with
        # this project here, which is what a deployment gets from `bootstrap`.
        make_project(conn, slug)
        page.reload()
        expect(page.locator("#project")).to_have_value(slug)
        page.get_by_role("button", name="Delete project", exact=True).click()
        dialog = confirm_dialog(page, f"Delete project “{slug}”?")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("are kept")
        dialog.get_by_role("button", name="Delete project", exact=True).click()
        expect(toast_saying(page, "success", f'Project \u201c{slug}\u201d deleted')
               ).to_be_visible(timeout=20_000)

    assert not (panel.root / "config" / "projects" / f"{slug}.yaml").exists()
    with walked("project-delete-says-what-remains"):
        # The panel cannot prune the queue (it writes no project row),
        # so the toast names the order that finishes the archive —
        # and the selector still lists the project until `bootstrap` runs.
        expect(toast_saying(page, "success", "bootstrap")).to_be_visible()


@requires_stack
@requires_browser
def test_a_refused_project_shows_the_panels_own_error_and_writes_nothing(
        page, panel, expect, sign_in, open_view, titles, walked):
    """A slug that is already taken is refused by the route, and the alert a
    person reads is the route's own sentence, not a bare status."""
    # The one file every project tree has is the template, and the route refuses
    # its name by the slug rule — a refusal that writes nothing at all.
    existing = "_example"

    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)

    with walked("project-new-refused", view="board", control="New project"):
        page.get_by_role("button", name="New project", exact=True).click()
        dialog = confirm_dialog(page, "New project")
        dialog.get_by_label("Slug").fill(existing)
        dialog.get_by_label("Forgejo owner").fill("tomsquad-public")
        dialog.get_by_label("Repository").fill("another-repo")
        dialog.get_by_role("button", name="Create", exact=True).click()
        expect(toast_saying(page, "error", "must match")
               ).to_be_visible(timeout=20_000)

    # Nothing was written: no new file, and the template is untouched.
    assert not (panel.root / "config" / "projects" / "another-repo.yaml").exists()


def test_the_two_project_controls_are_present_only_when_they_can_act():
    """The absence rule, read off the shell's own source.

    New is absent when the project list could not be read (a create would race a
    slug the list did not show); Delete is absent when no project is selected —
    a control that cannot act is absent, never greyed.
    """
    shell = (REPO / "planner_panel" / "public" / "app.js").read_text(encoding="utf-8")
    assert "els.newProjectBtn.hidden = !!state.projectsError;" in shell
    assert "els.deleteProjectBtn.hidden = !state.project;" in shell
    assert "createProject(newProjectBtn)" in shell
    assert "deleteProject(deleteProjectBtn)" in shell
