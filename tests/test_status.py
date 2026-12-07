"""tests/test_status.py — `agentctl status`, the pull channel.

Nothing pushes towards the human. `agentctl status` is the pull
channel, and it reads the **queue** and nothing else: a
reviewing Task with the pull request waiting at the Review Gate, a failed Task
with the reason and the gate that refused it, and a queued Task that is not
workable with the Blocking Relations holding it back. No Forgejo, no labels, no
status file.

The queue side runs against a fresh, migrated throwaway database (``fresh_db``).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import cli, status  # noqa: E402

PR_URL = "http://forgejo:3000/tsq-org/tsq-target/pulls/9"
FAILURE_REASON = "green: tests 3 < red 5"


# --- seeding the queue ----------------------------------------------------------


def seed_project(conn, slug="tsq", owner="tsq-org", repo="tsq-target"):
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, owner, repo),
    ).fetchone()[0]
    conn.commit()
    return project_id


def seed_task(conn, project_id, *, title, state, **fields):
    columns = {"project_id": project_id, "title": title, "acceptance": "true",
               "state": state, "created_by": "planner"}
    columns.update(fields)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    task_id = conn.execute(
        f"INSERT INTO tasks ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return task_id


def seed_attempt(conn, task_id, *, outcome, reason, attempt_no=1, epoch=1):
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, attempt_no, outcome, reason),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def seed_dependency(conn, blocker_id, blocked_id):
    conn.execute(
        "INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
        (blocker_id, blocked_id),
    )
    conn.commit()


# --- the three kinds ------------------------------------------------------------


def test_a_reviewing_task_carries_its_pull_request_url(conn):
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Add the thing", state="reviewing",
                        pr_number=9, pr_url=PR_URL)

    data = status.collect(conn)

    assert [item["id"] for item in data["reviewing"]] == [task_id]
    item = data["reviewing"][0]
    assert item["title"] == "Add the thing"
    assert item["pr_url"] == PR_URL
    assert item["pr_number"] == 9
    assert "Add the thing" in status.render(data)
    assert PR_URL in status.render(data)


def test_a_failed_task_carries_its_reason_and_the_gate(conn):
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Add retry logic", state="failed",
                        failure_reason=FAILURE_REASON)
    seed_attempt(conn, task_id, outcome="fail", reason=FAILURE_REASON)

    data = status.collect(conn)

    assert [item["id"] for item in data["failed"]] == [task_id]
    item = data["failed"][0]
    assert item["failure_reason"] == FAILURE_REASON
    assert item["gate"] == "green"
    out = status.render(data)
    assert FAILURE_REASON in out
    assert "green" in out


def test_the_gate_is_the_last_failed_attempts_not_the_first(conn):
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Add retry logic", state="failed",
                        failure_reason="frozen: tests/test_add.py changed")
    seed_attempt(conn, task_id, outcome="fail", reason="red: no failures")
    seed_attempt(conn, task_id, outcome="fail", attempt_no=2,
                 reason="frozen: tests/test_add.py changed")

    item = status.collect(conn)["failed"][0]

    assert item["gate"] == "frozen"


def test_a_failed_task_with_no_attempt_has_no_gate_but_still_a_reason(conn):
    project_id = seed_project(conn)
    seed_task(conn, project_id, title="Poison pill", state="failed",
              failure_reason="reclaimed 4 times: lease expired")

    item = status.collect(conn)["failed"][0]

    assert item["failure_reason"] == "reclaimed 4 times: lease expired"
    assert item["gate"] is None
    assert "Poison pill" in status.render(status.collect(conn))


def test_a_queued_task_that_is_not_workable_lists_its_blockers(conn):
    project_id = seed_project(conn)
    blocker = seed_task(conn, project_id, title="Add retry logic", state="queued")
    dependent = seed_task(conn, project_id, title="Ship v2", state="queued")
    seed_dependency(conn, blocker, dependent)

    data = status.collect(conn)

    assert [item["id"] for item in data["blocked"]] == [dependent]
    item = data["blocked"][0]
    assert item["title"] == "Ship v2"
    assert item["blockers"] == [
        {"id": blocker, "title": "Add retry logic", "state": "queued"}]
    out = status.render(data)
    assert "Ship v2" in out
    assert "Add retry logic" in out
    assert "queued" in out


def test_a_done_blocker_is_listed_with_its_state(conn):
    project_id = seed_project(conn)
    done = seed_task(conn, project_id, title="Already merged", state="done")
    open_blocker = seed_task(conn, project_id, title="Still open", state="queued")
    dependent = seed_task(conn, project_id, title="Ship v2", state="queued")
    seed_dependency(conn, done, dependent)
    seed_dependency(conn, open_blocker, dependent)

    item = status.collect(conn)["blocked"][0]

    assert {blocker["id"]: blocker["state"] for blocker in item["blockers"]} == {
        done: "done", open_blocker: "queued"}


def test_a_workable_queued_task_is_not_reported(conn):
    project_id = seed_project(conn)
    seed_task(conn, project_id, title="Ready to run", state="queued")

    assert status.collect(conn)["blocked"] == []


def test_a_queued_task_whose_only_blocker_is_done_is_not_reported(conn):
    project_id = seed_project(conn)
    done = seed_task(conn, project_id, title="Already merged", state="done")
    dependent = seed_task(conn, project_id, title="Ready to run", state="queued")
    seed_dependency(conn, done, dependent)

    assert status.collect(conn)["blocked"] == []


def test_a_failed_blocker_keeps_its_dependent_listed(conn):
    """A blocker that failed keeps its dependents blocked until the human acts
    — and status says so."""
    project_id = seed_project(conn)
    blocker = seed_task(conn, project_id, title="Add retry logic", state="failed",
                        failure_reason=FAILURE_REASON)
    dependent = seed_task(conn, project_id, title="Ship v2", state="queued")
    seed_dependency(conn, blocker, dependent)

    data = status.collect(conn)

    assert [item["id"] for item in data["blocked"]] == [dependent]
    assert [item["id"] for item in data["failed"]] == [blocker]
    assert data["blocked"][0]["blockers"][0]["state"] == "failed"
    assert "failed" in status.render(data)


def test_a_parked_or_reviewing_task_is_not_a_blocked_queued_one(conn):
    project_id = seed_project(conn)
    blocker = seed_task(conn, project_id, title="Blocker", state="queued")
    blocked = seed_task(conn, project_id, title="Blocked", state="queued")
    seed_dependency(conn, blocker, blocked)
    seed_task(conn, project_id, title="Parked", state="parked")
    seed_task(conn, project_id, title="In review", state="reviewing", pr_url=PR_URL)

    data = status.collect(conn)

    assert [item["title"] for item in data["blocked"]] == ["Blocked"]
    assert [item["title"] for item in data["reviewing"]] == ["In review"]


# --- the report -----------------------------------------------------------------


def test_every_empty_section_says_nothing(conn):
    out = status.render(status.collect(conn))

    for section in ("Reviewing", "Failed", "Blocked"):
        assert f"{section}: nothing." in out


def test_render_prints_the_three_sections_in_order(conn):
    project_id = seed_project(conn)
    seed_task(conn, project_id, title="In review", state="reviewing", pr_url=PR_URL)
    blocker = seed_task(conn, project_id, title="Blocker", state="queued")
    seed_task(conn, project_id, title="Blocked", state="queued")
    seed_task(conn, project_id, title="Failed", state="failed",
              failure_reason=FAILURE_REASON)

    out = status.render(status.collect(conn))

    assert out.index("Reviewing") < out.index("Failed") < out.index("Blocked")
    assert "what needs you" in out


def test_collect_reads_no_issue_and_no_label(conn, monkeypatch):
    """The queue is the board: nothing here touches Forgejo."""
    import agentctl.forgejo as forgejo

    def _explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("status must not reach the forge")

    monkeypatch.setattr(forgejo.ForgejoClient, "request", _explode)
    monkeypatch.setattr(forgejo.ForgejoClient, "_get_bytes", _explode)
    project_id = seed_project(conn)
    seed_task(conn, project_id, title="In review", state="reviewing", pr_url=PR_URL)

    assert status.collect(conn)["reviewing"]


# --- the project filter ---------------------------------------------------------


def test_the_project_filter_narrows_every_section(conn):
    alpha = seed_project(conn, slug="alpha", owner="o", repo="alpha")
    beta = seed_project(conn, slug="beta", owner="o", repo="beta")
    alpha_review = seed_task(conn, alpha, title="Alpha review", state="reviewing",
                             pr_url=PR_URL)
    seed_task(conn, beta, title="Beta review", state="reviewing", pr_url=PR_URL)
    alpha_blocker = seed_task(conn, alpha, title="Alpha blocker", state="queued")
    alpha_blocked = seed_task(conn, alpha, title="Alpha blocked", state="queued")
    seed_dependency(conn, alpha_blocker, alpha_blocked)
    beta_blocker = seed_task(conn, beta, title="Beta blocker", state="queued")
    beta_blocked = seed_task(conn, beta, title="Beta blocked", state="queued")
    seed_dependency(conn, beta_blocker, beta_blocked)
    seed_task(conn, alpha, title="Alpha failed", state="failed",
              failure_reason=FAILURE_REASON)
    seed_task(conn, beta, title="Beta failed", state="failed",
              failure_reason=FAILURE_REASON)

    data = status.collect(conn, project="alpha")

    assert [item["title"] for item in data["reviewing"]] == ["Alpha review"]
    assert [item["title"] for item in data["failed"]] == ["Alpha failed"]
    assert [item["title"] for item in data["blocked"]] == ["Alpha blocked"]
    assert alpha_review  # the ids are the queue's own


def test_collect_without_a_project_reports_them_all(conn):
    alpha = seed_project(conn, slug="alpha", owner="o", repo="alpha")
    beta = seed_project(conn, slug="beta", owner="o", repo="beta")
    seed_task(conn, alpha, title="Alpha review", state="reviewing", pr_url=PR_URL)
    seed_task(conn, beta, title="Beta review", state="reviewing", pr_url=PR_URL)

    titles = [item["title"] for item in status.collect(conn)["reviewing"]]

    assert titles == ["Alpha review", "Beta review"]


# --- the command line -----------------------------------------------------------


def test_the_cli_prints_the_status_and_exits_zero(conn, capsys):
    project_id = seed_project(conn)
    seed_task(conn, project_id, title="In review", state="reviewing", pr_url=PR_URL)

    code = cli.main(["status"], connect=lambda: conn)

    assert code == 0
    out = capsys.readouterr().out
    assert "what needs you" in out
    assert "In review" in out
    assert PR_URL in out


def test_the_cli_takes_a_project_slug(conn, capsys):
    alpha = seed_project(conn, slug="alpha", owner="o", repo="alpha")
    beta = seed_project(conn, slug="beta", owner="o", repo="beta")
    seed_task(conn, alpha, title="Alpha review", state="reviewing", pr_url=PR_URL)
    seed_task(conn, beta, title="Beta review", state="reviewing", pr_url=PR_URL)

    code = cli.main(["status", "--project", "alpha"], connect=lambda: conn)

    assert code == 0
    out = capsys.readouterr().out
    assert "Alpha review" in out
    assert "Beta review" not in out


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([os.path.abspath(__file__), "-q"]))
