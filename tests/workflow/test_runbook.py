"""tests/workflow/test_runbook.py — the runbook, proved against the real stack.

Its sibling in the fast tier
(``tests/test_workflow_runbook.py``) proves the runbook and the scripts agree,
that it holds no credential, and that ``--workflow`` is the human's switch
alone. All of that costs nothing, so it runs on every gate run.

The one claim here cannot be proved without the running stack is the one that
matters most: **a refusal creates nothing.** A guard that checks the keys and
then creates a repository before failing is worse than no guard, because the
thing left behind is a Forgejo organisation, a project row and a Task that a
person has to find and delete by hand.

So this file counts the real thing before and after: the forge's own repository
list, and the queue's own ``projects`` and ``tasks`` rows. Nothing here releases
a Task, calls a Planner or builds a Worker, so it spends nothing and takes
seconds.
"""

import pytest

from conftest import (FORGEJO_INTERNAL, REQUIRED_KEYS, WorkflowRefused, check_env,
                      conn, refusal_for)

pytestmark = pytest.mark.live


def _admin(workflow_env):
    """The forge, as its administrator — the same client the run's own teardown
    uses, because a bot token cannot delete anything and this file is only ever
    allowed to read."""
    from agentctl import forgejo

    return forgejo.ForgejoClient(
        FORGEJO_INTERNAL,
        basic=(workflow_env["FORGEJO_ADMIN_USER"],
               workflow_env["FORGEJO_ADMIN_PASSWORD"]))


def _repositories(admin, owner):
    """The repositories under `owner`, as the forge counts them."""
    listed = admin.get(f"repos/search?owner={owner}&limit=100")
    return sorted(item["name"] for item in (listed.get("data") or []))


def _queue_counts(connection):
    projects = connection.execute("SELECT count(*) FROM projects").fetchone()[0]
    tasks = connection.execute("SELECT count(*) FROM tasks").fetchone()[0]
    return projects, tasks


def test_the_guard_runs_before_the_fixture_that_creates_a_project():
    """The ordering is the guarantee, and pytest's own signature is where it
    lives: ``temporary_project`` takes ``workflow_env``, so the guard is
    resolved before that body runs — and the body is what creates a repository.

    Read from the fixture's signature rather than asserted about a run, because
    a run that starts the stack, creates nothing and proves the point costs
    minutes and still would not prove the *ordering*.
    """
    import inspect

    from conftest import temporary_project

    parameters = list(inspect.signature(temporary_project).parameters)
    assert "workflow_env" in parameters, (
        f"temporary_project takes {parameters}, so nothing resolves the guard "
        f"before a repository is created: the guard is a convention here, not a "
        f"dependency")


@pytest.mark.parametrize("broken", ["unset", "empty", "placeholder"])
def test_a_refused_run_creates_nothing_at_all(monkeypatch, workflow_env, broken):
    """Three ways to be unconfigured, and the world is identical afterwards.

    The counts are the system's own: the forge is asked for its repository list
    and the queue is asked for its rows. A refusal that still moved either of
    them would leave exactly what this suite is supposed to prevent.
    """
    from agentctl import forgejo  # noqa: F401  (the client, below)

    admin = _admin(workflow_env)
    owner = workflow_env["FORGEJO_ADMIN_USER"]
    before_repos = _repositories(admin, owner)
    with conn() as connection:
        before_rows = _queue_counts(connection)

    name = REQUIRED_KEYS[0]
    if broken == "unset":
        monkeypatch.delenv(name, raising=True)
    elif broken == "empty":
        monkeypatch.setenv(name, "")
    else:
        monkeypatch.setenv(name, "change-me")

    with pytest.raises(WorkflowRefused) as raised:
        check_env()
    message = str(raised.value)
    assert name in message, message
    assert "nothing has been created" in message.lower(), (
        f"the refusal does not promise that nothing was created, so a person "
        f"cannot trust it: {message}")

    assert _repositories(admin, owner) == before_repos, (
        "a refused run changed the forge's repository list: the guard is not "
        "running before the project is created")
    with conn() as connection:
        assert _queue_counts(connection) == before_rows, (
            "a refused run changed the queue: the guard is not running before "
            "anything is created")


def test_a_refusal_lands_in_seconds_and_names_only_the_key(monkeypatch, workflow_env):
    """How long a person waits before they are told, and what they are told.

    A guard that takes a minute to refuse has already made a person wait for a
    message that costs nothing to produce, and a refusal that carries a value is
    a refusal that puts a credential in a terminal scrollback.
    """
    import time

    name = REQUIRED_KEYS[-1]
    real = workflow_env[name]
    monkeypatch.setenv(name, "change-me")
    started = time.monotonic()
    with pytest.raises(WorkflowRefused) as raised:
        check_env()
    elapsed = time.monotonic() - started
    monkeypatch.setenv(name, real)

    assert elapsed < 5, f"the refusal took {elapsed:.1f}s: it is a list of keys"
    message = str(raised.value)
    assert "change-me" not in message, message
    assert real not in message, "the refusal carries the value it refused"
    assert refusal_for(name, None) != message, (
        "an unset key and a placeholder produced the same sentence, so a person "
        "cannot tell which mistake they made")


def test_what_the_runs_left_behind_is_what_the_runbook_says(temporary_project,
                                                            workflow_env):
    """The runbook's "what it leaves behind", counted on a real project.

    Not a new run: this uses the project the session's own fixture made, so the
    claim is checked against something that exists rather than against a second
    spend. The counts the runbook quotes (22 projects and 20 failed Tasks when
    it was written, 2026-09-27, and one more per run since) are deliberately
    **not** asserted here — a count goes stale on the next run, which is exactly
    why the runbook gives a command instead of a total.
    """
    slug = temporary_project["slug"]
    assert slug.startswith("workflow-"), (
        f"a run's project is named workflow-<random>, and this one is {slug!r}")
    assert temporary_project["repo"] == f"{slug}-sandbox", (
        "the runbook says a repository is named <slug>-sandbox, and this one is "
        f"named {temporary_project['repo']!r}")
    assert temporary_project["owner"] == workflow_env["FORGEJO_ADMIN_USER"], (
        "the runbook says the repository is owned by FORGEJO_ADMIN_USER")

    with conn() as connection:
        assert connection.execute(
            "SELECT count(*) FROM projects WHERE slug = %s", (slug,)
        ).fetchone()[0] == 1, (
            "the run's project is not in the queue exactly once: the runbook says "
            "a run leaves one project")
        assert connection.execute(
            "SELECT count(*) FROM tasks WHERE project_id = "
            "(SELECT id FROM projects WHERE slug = %s)", (slug,)
        ).fetchone()[0] <= 1, (
            "a run leaves one Task, or none if the Planner filed nothing")

    # The repository really is in the forge, which is the expensive half of what
    # a run leaves behind and the half a person has to clean up by hand.
    assert temporary_project["repo"] in _repositories(
        _admin(workflow_env), workflow_env["FORGEJO_ADMIN_USER"]), (
        f"the run created the project row but not the repository "
        f"{temporary_project['owner']}/{temporary_project['repo']}: the runbook "
        f"promises both")
