"""tests/test_cancel_closes_pull.py — a cancelled Task's pull request is closed.

A Task that failed has a draft pull request; a Task under review has an open
one. When the human cancels either, the Projection closes the Task's issue, and
the pull request used to stay open — a draft nobody will finish, still listed
as work to review.

The close is a durable effect (``agentctl/effects.py``), like the draft's own
opening. The human's ``cancel`` runs as the panel's role, which may not write an
intent, so the builder derives the debt from the queue instead of the cancel
carrying it: ``owe_cancelled_pulls`` enqueues one ``close_pull_request`` intent
per cancelled Task that has a pull request and no such intent yet, and
``ClosePullRequestHandler`` closes the pull request if it is still open and
leaves one comment. It closes and never deletes: the branch and the pull
request stay readable. It moves no Task state, and it never merges.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, effects, lifecycle, queue  # noqa: E402
from agentctl.forgejo import ForgejoClient  # noqa: E402
from _support import events  # noqa: E402,F401

OWNER = "tsq-org"
REPO_NAME = "tsq-target"
PULL = 11


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# Seeding: a Task that failed, has its draft, and is then cancelled by the human
# ---------------------------------------------------------------------------


def seed_project(conn) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES ('tsq', %s, %s, 'main') RETURNING id", (OWNER, REPO_NAME)).fetchone()[0]
    conn.commit()
    return project_id


def seed_failed_task(conn, project_id, *, pull=PULL) -> int:
    """`parked` → released → claimed → `building` → `failed`, with its draft."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by)"
        " VALUES (%s, 'Wire the runner', 'true', 'parked', 'planner') RETURNING id",
        (project_id,)).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    won = queue.claim(conn, project_id, "builder-1", 300, 10)
    assert won is not None and won.task["id"] == task_id
    assert queue.transition(conn, task_id, "building", claimant="builder-1",
                            epoch=won.epoch)
    assert queue.transition(conn, task_id, "failed", claimant="builder-1",
                            epoch=won.epoch, reason="protected: conftest.py")
    if pull is not None:
        conn.execute("UPDATE tasks SET pr_number = %s, pr_url = %s WHERE id = %s",
                     (pull, f"http://forge.invalid/pulls/{pull}", task_id))
    conn.commit()
    return task_id


def cancel(conn, task_id) -> None:
    """The human's own cancel, through the function the panel calls."""
    assert queue.cancel(conn, task_id, "panel") is True
    conn.commit()


def cancelled_task(conn, *, pull=PULL) -> int:
    task_id = seed_failed_task(conn, seed_project(conn), pull=pull)
    cancel(conn, task_id)
    return task_id


def effect_rows(conn) -> list[dict]:
    cur = conn.execute("SELECT * FROM effects ORDER BY seq")
    names = [column.name for column in cur.description]
    rows = [dict(zip(names, row)) for row in cur.fetchall()]
    conn.commit()
    return rows


def state_of(conn, task_id) -> str:
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    conn.commit()
    return state


# ---------------------------------------------------------------------------
# The fake forge: one pull request, its state, and every request recorded
# ---------------------------------------------------------------------------


class FakeForge(ForgejoClient):
    def __init__(self, *, state="open", merged=False):
        super().__init__("http://forge.invalid", "test-token")
        self.requests: list[tuple[str, str, dict | None]] = []
        self.pull = {"number": PULL, "state": state, "merged": merged,
                     "merged_at": "2026-12-08T00:00:00Z" if merged else None,
                     "draft": True}
        self.comments: list[str] = []

    def request(self, method, path, body=None, *, basic=None):
        self.requests.append((method, path, body))
        base = f"/repos/{OWNER}/{REPO_NAME}"
        if (method, path) == ("GET", f"{base}/pulls/{PULL}"):
            return dict(self.pull)
        if (method, path) == ("PATCH", f"{base}/pulls/{PULL}"):
            self.pull.update(body)
            return dict(self.pull)
        if (method, path) == ("POST", f"{base}/issues/{PULL}/comments"):
            self.comments.append(body["body"])
            return {"id": len(self.comments), "body": body["body"]}
        raise AssertionError(f"an unexpected request: {method} {path}")

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _body in self.requests
                if method != "GET"]


# ---------------------------------------------------------------------------
# The debt: read from the queue, once per Task
# ---------------------------------------------------------------------------


def test_a_cancelled_task_with_a_pull_request_owes_its_close(conn):
    task_id = cancelled_task(conn)

    assert effects.owe_cancelled_pulls(conn) == 1
    conn.commit()

    rows = effect_rows(conn)
    assert [(row["kind"], row["key"]) for row in rows] == [
        (effects.CLOSE_PULL_REQUEST, str(task_id))]
    assert rows[0]["payload"] == {"task": task_id}
    assert rows[0]["performed_at"] is None


def test_the_debt_is_written_once_and_not_again_after_it_is_paid(conn):
    cancelled_task(conn)
    effects.owe_cancelled_pulls(conn)
    conn.commit()

    assert effects.owe_cancelled_pulls(conn) == 0
    conn.commit()
    assert effects.process_effects(conn, forge=FakeForge()) == 1
    assert effects.owe_cancelled_pulls(conn) == 0
    conn.commit()

    assert len(effect_rows(conn)) == 1


def test_a_cancelled_task_without_a_pull_request_owes_nothing(conn):
    cancelled_task(conn, pull=None)

    assert effects.owe_cancelled_pulls(conn) == 0
    conn.commit()
    assert effect_rows(conn) == []


def test_a_task_that_is_not_cancelled_owes_nothing(conn):
    seed_failed_task(conn, seed_project(conn))

    assert effects.owe_cancelled_pulls(conn) == 0
    conn.commit()
    assert effect_rows(conn) == []


def test_the_builders_role_can_write_the_debt(conn):
    """The pump runs as ``tomsquad_builder``: the read and the intent are both
    inside what that role already holds, so nothing is granted for this."""
    task_id = cancelled_task(conn)
    conn.execute("SET ROLE tomsquad_builder")
    try:
        assert effects.owe_cancelled_pulls(conn) == 1
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()

    assert [row["key"] for row in effect_rows(conn)] == [str(task_id)]


# ---------------------------------------------------------------------------
# The handler: close an open pull request, comment once, delete nothing
# ---------------------------------------------------------------------------


def owed(conn) -> int:
    task_id = cancelled_task(conn)
    effects.owe_cancelled_pulls(conn)
    conn.commit()
    return task_id


def test_an_open_pull_request_is_closed_with_one_comment(conn, events):
    task_id = owed(conn)
    forge = FakeForge()

    assert effects.process_effects(conn, forge=forge) == 1

    assert forge.pull["state"] == "closed"
    assert forge.writes() == [
        ("PATCH", f"/repos/{OWNER}/{REPO_NAME}/pulls/{PULL}"),
        ("POST", f"/repos/{OWNER}/{REPO_NAME}/issues/{PULL}/comments")]
    assert [body for method, _path, body in forge.requests if method == "PATCH"] == [
        {"state": "closed"}]
    assert len(forge.comments) == 1
    assert f"Task {task_id}" in forge.comments[0]
    assert "cancelled" in forge.comments[0]
    assert effect_rows(conn)[0]["performed_at"] is not None
    assert state_of(conn, task_id) == "cancelled", "the pump never moves a Task"
    closed = [fields for _component, kind, fields in events
              if kind == "effect.pull_closed"]
    assert len(closed) == 1 and closed[0]["pull"] == PULL


def test_the_pull_request_is_closed_and_never_deleted(conn):
    owed(conn)
    forge = FakeForge()

    effects.process_effects(conn, forge=forge)

    assert not [request for request in forge.requests if request[0] == "DELETE"]
    assert not [path for _method, path, _body in forge.requests
                if "/branches" in path or "/git/" in path or "/merge" in path]


@pytest.mark.parametrize("state, merged", [("closed", False), ("closed", True)])
def test_a_pull_request_that_is_no_longer_open_is_left_alone(conn, state, merged):
    """Closed by a person, or merged before the cancel was read: there is
    nothing to close and nothing to say."""
    owed(conn)
    forge = FakeForge(state=state, merged=merged)

    assert effects.process_effects(conn, forge=forge) == 1

    assert forge.writes() == []
    assert forge.comments == []
    assert effect_rows(conn)[0]["performed_at"] is not None


def test_a_close_for_a_task_that_is_not_cancelled_is_not_owed(conn):
    task_id = seed_failed_task(conn, seed_project(conn))
    effects.enqueue(conn, effects.CLOSE_PULL_REQUEST, str(task_id), {"task": task_id})
    conn.commit()
    forge = FakeForge()

    assert effects.process_effects(conn, forge=forge) == 1

    assert forge.requests == []
    assert forge.pull["state"] == "open"


def test_without_a_forge_the_close_waits_and_spends_nothing(conn):
    owed(conn)

    assert effects.process_effects(conn, forge=None) == 0

    row = effect_rows(conn)[0]
    assert row["performed_at"] is None
    assert row["attempts"] == 0


def test_the_close_is_the_one_handler_of_its_kind():
    assert effects.handler_for(effects.CLOSE_PULL_REQUEST) is effects.ClosePullRequestHandler
    assert effects.CLOSE_PULL_REQUEST != effects.PULL_REQUEST


# ---------------------------------------------------------------------------
# The loop: the effect pump writes the debt and pays it in one pass
# ---------------------------------------------------------------------------


def test_the_effect_pump_closes_a_cancelled_tasks_pull_request(fresh_db, conn):
    task_id = cancelled_task(conn)
    forge = FakeForge()
    pump = lifecycle.EffectPump(lambda: psycopg.connect(fresh_db), forge=forge)

    assert pump.run_once() == 1
    assert pump.run_once() == 0

    assert forge.pull["state"] == "closed"
    assert len(forge.comments) == 1
    assert state_of(conn, task_id) == "cancelled"


# ---------------------------------------------------------------------------
# The client: the two requests, as the forge takes them
# ---------------------------------------------------------------------------


def test_the_client_closes_a_pull_request_by_its_state_and_comments_on_it():
    forge = FakeForge()

    forge.close_pull(OWNER, REPO_NAME, PULL)
    forge.comment_pull(OWNER, REPO_NAME, PULL, "said once")

    assert forge.requests == [
        ("PATCH", f"/repos/{OWNER}/{REPO_NAME}/pulls/{PULL}", {"state": "closed"}),
        ("POST", f"/repos/{OWNER}/{REPO_NAME}/issues/{PULL}/comments",
         {"body": "said once"})]


def test_the_client_has_no_way_to_delete_a_pull_request_or_to_merge_one():
    source = (Path(__file__).resolve().parent.parent / "agentctl"
              / "forgejo.py").read_text(encoding="utf-8")

    assert not re.search(r"self\.delete\([^)]*pulls", source)
    assert "/merge" not in source
