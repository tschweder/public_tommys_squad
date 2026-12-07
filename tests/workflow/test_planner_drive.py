"""tests/workflow/test_planner_drive.py — can a test give the Planner a prompt?

The question is mechanical and this file answers it
by doing it, once, for real, and then asserting the only thing that proves the
prompt arrived: **a Task the Planner itself filed**, carrying the Planner's own
actor in ``tasks.created_by``.

Every test here is ``@live``: it spends money, creates a Forgejo repository and
talks to a real model. Nothing else in this repository collects this file — see
``tests/test_workflow_suite.py``, which proves that on every gate.

Read ``tests/workflow/conftest.py``'s module docstring first: it records how the
interface was found, and what is *not* available.
"""

import time

import pytest

from _support import requires_workflow

WORKFLOW = requires_workflow

#: How long to wait for the Planner to file its Task, and what to say when it
#: does not. A Planner turn on a large model is slow; a stalled turn must report
#: the system's own last words rather than a shrug.
TURN_TIMEOUT_S = 900
POLL_S = 5.0


@WORKFLOW
def test_a_prompt_reaches_the_planner_and_the_planner_files_a_task(
        temporary_project, planner_turn, queue, session_usage):
    """The question, answered by the only evidence that settles it.

    The prompt is delivered over TPH's own surface — the route the panel's chat
    uses — and the assertion is not that a request returned 200.
    It is that a Task appeared in the temporary project, ``parked``, with
    ``created_by = 'planner'``: filed by the Planner's own board tool, through
    ``board_mcp``, on the Planner's own database role.

    A test that wrote that row itself would prove nothing, and this one does not
    write it.
    """
    slug = temporary_project["slug"]
    deadline = time.monotonic() + TURN_TIMEOUT_S
    filed = []
    while time.monotonic() < deadline:
        with queue() as connection:
            filed = connection.execute(
                "SELECT tasks.id, tasks.title, tasks.state, tasks.created_by,"
                " tasks.kind FROM tasks"
                " JOIN projects ON projects.id = tasks.project_id"
                " WHERE projects.slug = %s ORDER BY tasks.id", (slug,)).fetchall()
        if filed:
            break
        time.sleep(POLL_S)

    assert filed, (
        f"the Planner was prompted {TURN_TIMEOUT_S}s ago and filed nothing for "
        f"{slug}. The prompt was accepted by TPH (session {planner_turn['session_id']}), "
        f"so the turn either has not finished or the model did not use its board "
        f"tools. What the board itself said last:\n{_last_board_words(queue)}"
    )

    task_id, title, state, created_by, kind = filed[0]
    assert created_by == "planner", (
        f"task {task_id} exists but created_by is {created_by!r}: it was not the "
        f"Planner that filed it, so this run has proved nothing about the Planner")
    assert state == "parked", (
        f"task {task_id} is {state!r}; the Planner can only create parked Tasks "
        f"and cannot release them")
    assert title, "a Task with no title is not a Task"

    # What the turn cost, from the session's own rows rather than a guess. Read
    # now, after the board call, so it is a floor and not a moving target.
    cost = session_usage(planner_turn["session_id"])
    usage = cost["usage"]
    assert usage, f"TPH recorded no token usage for {planner_turn['session_id']}"
    for field in ("prompt_tokens", "completion_tokens", "requests"):
        assert field in usage, f"the session's accounting has no {field}: {usage}"
    print(f"\n[workflow] the Planner filed task {task_id} ({kind}) in "
          f"{time.monotonic() - planner_turn['accepted_at']:.1f}s after the prompt "
          f"was accepted: {title!r}\n"
          f"[workflow] its own accounting for that turn, from {cost.get('source')}: "
          f"in {usage.get('prompt_tokens')}, out {usage.get('completion_tokens')}; "
          f"{cost['stats'].get('turns')} model answer(s)")


def _last_board_words(queue, limit=6):
    """The board's own last words, in its own words.

    A stalled turn is a failure with a reason. The reason is almost always
    already in the queue's event table — a ``mcp.error`` from ``board_mcp`` is
    the Planner being *refused*, and it names the field that was wrong. Reading
    it here turns "the model did not use its tools" into a finding.
    """
    try:
        with queue() as connection:
            rows = connection.execute(
                "SELECT created_at, kind, payload FROM events"
                " WHERE kind IN ('mcp.error', 'mcp.task_created', 'mcp.request')"
                " ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
    except Exception as error:                       # noqa: BLE001
        return f"  (the board's own event table could not be read: {error})"
    if not rows:
        return "  (the Planner made no board call at all)"
    return "\n".join(
        f"  {when.isoformat()} {kind} {payload}" for when, kind, payload in rows)


@WORKFLOW
def test_the_temporary_project_is_a_real_project_the_planner_accepted(
        temporary_project, queue, workflow_env):
    """The project's own facts, read from the forge and the queue.

    Asserted from the systems' records rather than from what the fixture was
    built with: the queue holds the row ``sync_projects`` wrote, the repository
    exists in the forge, and the project opts out of documentation deliberately.
    """
    import base64
    import urllib.request

    project = temporary_project
    with queue() as connection:
        row = connection.execute(
            "SELECT slug, owner, repo, default_branch, concurrency_limit,"
            " docs_enabled FROM projects WHERE slug = %s",
            (project["slug"],)).fetchone()
    assert row is not None, f"{project['slug']} is not in the projects table"
    slug, owner, repo, default_branch, concurrency, docs_enabled = row
    assert (slug, owner, repo) == (project["slug"], project["owner"], project["repo"])
    assert concurrency == 1, "a workflow run is one Task at a time, not a race"
    assert docs_enabled is False, (
        "the temporary project opts out of documentation on purpose: nothing should "
        "write prose into a throwaway repository")

    # The forge, through its own API, as a person would look at it.
    request = urllib.request.Request(
        f"http://forgejo:3000/api/v1/repos/{owner}/{repo}", method="GET")
    blob = base64.b64encode(
        f"{workflow_env['FORGEJO_ADMIN_USER']}:{workflow_env['FORGEJO_ADMIN_PASSWORD']}"
        .encode()).decode()
    request.add_header("Authorization", f"Basic {blob}")
    request.add_header("Accept", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200, "the temporary repository is not in the forge"
        assert default_branch in response.read().decode()


@WORKFLOW
def test_a_second_prompt_is_refused_rather_than_paid_for(tph_session, planner_turn):
    """The budget is one turn, and it is enforced rather than documented.

    ``TphSession.prompt`` counts the prompts it has sent and refuses the next
    one by name. This asserts the refusal exists, because a test that only
    *documents* a budget is a test that will eventually spend one.
    """
    with pytest.raises(RuntimeError, match="budget"):
        tph_session.prompt(planner_turn["session_id"], "one more, for the budget")
    # ...and the handle is a real session, so the refusal above was the budget
    # talking rather than a broken client.
    assert planner_turn["session_id"]
    assert planner_turn["elapsed_s"] >= 0
