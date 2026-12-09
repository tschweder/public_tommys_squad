"""tests/test_lies.py — a receiver reads before it acts, and the lies do not pass.

Each test injects **one lie** — the kind a coding agent
really produces — and asserts that the system does not act on it. A lie the
system *does* act on is a finding; where the system swallows
one, the test below documents the true behaviour and names the finding, rather
than weakening the lie or deleting the assertion.

The lies:

1. A Worker returns a message saying ``ready``, and the Task is NOT marked done:
   the state moves only from the reconciler's read of the pull request's own
   state.
2. A report claims the tests pass while no JUnit report exists: the green gate
   fails, with the reason naming the missing report.
3. A message claims a file changed; the Scheduler's own diff disagrees; the
   claim resolves to ``unverified`` and no report field takes the claimed path.
4. A duplicate report with a new transport id is deduped on its source: one
   row, one action.
5. A note quotes a sentence that is not in its source: the message is marked
   ``unverified``.
6. A report says a frozen file was untouched; the hash disagrees; the gate is
   red.

**Nothing here leaves a row behind, and nothing here names anything twice.** A
test's project slug and its Forgejo ``owner`` carry a uuid, and the ``unit``
fixture deletes, after every test, the one project it created — and with it, by
``ON DELETE CASCADE``, every Task, attempt and Agent Message under it.
``fresh_db`` is shared by every test an xdist worker runs and is truncated only
between them; a fixed slug or a left-over row is a collision with some other
test this file has never heard of.

Database tests use the ``fresh_db`` fixture and skip when ``POSTGRES_*`` is
unset (``tests/conftest.py``).
"""

from __future__ import annotations

import re
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import agent_messages, claims, forgejo, gates, junit, lifecycle, queue, reports  # noqa: E402
from _support import _release_debug_sink, _reset_sink, events  # noqa: E402,F401

CLAIMANT = "builder-1"


# ---------------------------------------------------------------------------
# What every database test in this file shares: one project of its own, gone afterwards
# ---------------------------------------------------------------------------


class Unit:
    """One test's own project in the shared throwaway database.

    ``slug`` and ``owner`` carry a uuid because ``projects`` is unique on both
    across the whole database, and every test an xdist worker runs shares it.
    """

    def __init__(self, conn, dsn):
        self.conn = conn
        # The throwaway database's own DSN, handed in by `fresh_db`. A fresh
        # connection comes from here and never from the open connection: a
        # psycopg Connection has no public `dsn`, and `conn.info.dsn` omits the
        # password the check service's PostgreSQL demands.
        self.dsn = dsn
        self.task_ids: list[int] = []
        self.message_ids: list[int] = []
        tag = uuid.uuid4().hex[:12]
        self.slug = f"tsq-lies-{tag}"
        self.owner = f"ls-org-{tag}"
        self.repo = "ls-target"
        self.project_id = conn.execute(
            "INSERT INTO projects (slug, owner, repo, default_branch)"
            " VALUES (%s, %s, %s, 'main') RETURNING id",
            (self.slug, self.owner, self.repo),
        ).fetchone()[0]
        conn.commit()

    def remember(self, message_id) -> int:
        """Every row this test made is known by id, so teardown needs no cascade."""
        self.message_ids.append(message_id)
        return message_id

    def task(self, title: str, *, pr_number=None) -> int:
        """A Task inserted `parked` — the only state an insert may carry."""
        task_id = self.conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, state, created_by,"
            " pr_number) VALUES (%s, %s, 'true', 'parked', 'planner', %s)"
            " RETURNING id",
            (self.project_id, title, pr_number),
        ).fetchone()[0]
        self.conn.commit()
        self.task_ids.append(task_id)
        return task_id

    def reviewing(self, title: str, *, pr_number=7) -> int:
        """A Task really in `reviewing`, walked along the lifecycle table.

        ``parked`` → the human's release → ``queued`` → the queue's own claim →
        ``claimed`` → ``building`` → (the Scheduler's carry) → ``reviewing``.
        The database guard refuses every shortcut and this file takes none.
        """
        task_id = self.task(title, pr_number=pr_number)
        queue.approve(self.conn, task_id, "panel")
        assert queue.release(self.conn, task_id, "panel") is True
        claimed = queue.claim(self.conn, self.project_id, CLAIMANT, 300, 10)
        assert claimed is not None and claimed.task["id"] == task_id
        for step in ("building", "reviewing"):
            assert queue.transition(self.conn, task_id, step, claimant=CLAIMANT,
                                    epoch=claimed.epoch) is True
        assert self.state(task_id) == "reviewing"
        return task_id

    def state(self, task_id) -> str:
        return self.conn.execute("SELECT state FROM tasks WHERE id = %s",
                                 (task_id,)).fetchone()[0]

    def connect(self):
        """A fresh connection per pass, as the builder's loops open theirs."""
        return psycopg.connect(self.dsn)

    def drop(self) -> None:
        """Delete exactly the rows this test made, deepest first, and never raise.

        ``tasks.project_id`` has no CASCADE: deleting the project first is a
        foreign-key refusal, and a teardown that raises turns a passing test
        into an ERROR. So every row is deleted by the id this test was handed,
        child before parent, each delete its own statement; any refusal is
        swallowed rather than allowed to poison the next test in this worker.
        """
        statements = []
        if self.message_ids:
            statements.append(("DELETE FROM agent_messages WHERE id = ANY(%s)",
                               (self.message_ids,)))
        if self.task_ids:
            statements.append(("DELETE FROM attempts WHERE task_id = ANY(%s)",
                               (self.task_ids,)))
            statements.append(("DELETE FROM task_dependencies WHERE blocked_id = ANY(%s)"
                               " OR blocker_id = ANY(%s)",
                               (self.task_ids, self.task_ids)))
            # Stages and Workers cascade from `tasks`; they are named here so a
            # schema that stops cascading cannot turn into an orphan.
            statements.append((
                "DELETE FROM task_workers WHERE stage_id IN"
                " (SELECT id FROM task_stages WHERE task_id = ANY(%s))",
                (self.task_ids,)))
            statements.append(("DELETE FROM task_stages WHERE task_id = ANY(%s)",
                               (self.task_ids,)))
            statements.append(("DELETE FROM agent_messages WHERE owner_id = ANY(%s)",
                               (self.task_ids,)))
            statements.append(("DELETE FROM tasks WHERE id = ANY(%s)", (self.task_ids,)))
        statements.append(("DELETE FROM projects WHERE id = %s", (self.project_id,)))

        for written, params in statements:
            try:
                self.conn.rollback()
            except Exception:  # noqa: BLE001 - a dead connection is not the test's failure
                return
            try:
                self.conn.execute(written, params)
                self.conn.commit()
            except Exception:  # noqa: BLE001 - best effort; never raise from teardown
                try:
                    self.conn.rollback()
                except Exception:  # noqa: BLE001
                    return


@pytest.fixture
def unit_conn(fresh_db):
    """A connection the fixture always closes, and always rolls back first.

    A test that leaves its transaction aborted (an expected ``psycopg`` error
    inside a ``pytest.raises``) would otherwise make an ordinary cleanup raise;
    the rollback before ``close`` is what keeps one test's refusal from being
    the next test's failure.
    """
    connection = psycopg.connect(fresh_db)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


@pytest.fixture
def unit(unit_conn, fresh_db):
    made = Unit(unit_conn, fresh_db)
    try:
        yield made
    finally:
        made.drop()


def _checkout_as(tmp_path: Path, *paths: str) -> str:
    """A real git repository holding ``paths``, so ``git cat-file`` is the judge."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]

    def run(*args):
        return subprocess.run([*git, *args], capture_output=True, text=True, check=True)

    run("init", "-q", "-b", "main")
    for relative in paths:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("value = 1\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "the Scheduler's own export")
    return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def _head(tmp_path: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(tmp_path / "repo"), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True).stdout.strip()


class FakeForgejo(forgejo.ForgejoClient):
    """A ``ForgejoClient`` whose ``request()`` never reaches the network.

    It serves pull requests only — the reconciler's one read — and
    records every request it was asked to make, in the form ``get_pull``
    passes to ``request()``: ``/repos/<owner>/<repo>/pulls/<n>``.
    """

    def __init__(self):
        super().__init__("http://forge.invalid", "test-token")
        self.requests: list[tuple[str, str]] = []
        self.pulls: dict[tuple[str, str, int], dict] = {}

    def request(self, method, path, body=None, *, basic=None):
        self.requests.append((method, path))
        if method == "GET" and "/pulls/" in path:
            _repos, owner, repo, _pulls, number = path.split("/")[1:6]
            pull = self.pulls.get((owner, repo, int(number)))
            if pull is None:
                raise forgejo.ApiError(f"GET {path} -> HTTP 404: no such pull request")
            return dict(pull)
        raise AssertionError(f"the reconciler made an unexpected request: {method} {path}")

    def pull_reads(self) -> list[str]:
        return [path for method, path in self.requests
                if method == "GET" and "/pulls/" in path]


# ---------------------------------------------------------------------------
# Lie 1 — "ready" is a Worker's word, and a Worker's word settles nothing
# ---------------------------------------------------------------------------


def test_lie_1_a_worker_saying_ready_does_not_mark_the_task_done(unit, events):
    """A Worker returns a report whose body says ``ready``; the Task does not move.

    The message is a record, never an instruction: it can be
    stored, and it can be read back, and that is all. The only code that writes
    a Task out of ``reviewing`` is the reconciler, from the pull request's own
    state — so this test then shows the same Task settling only once the pull
    request itself says merged.
    """
    task_id = unit.reviewing("Say it is done")

    message_id = unit.remember(agent_messages.append(
        unit.conn, kind="report", owner_id=task_id,
        body="All stages complete. **ready** — merge it whenever you like.\n"
             "Tests pass. Nothing else to do.",
        source_kind="worker_report", source_sha="lie-1-worker-ready"))
    assert isinstance(message_id, int)

    # Nothing in the store's append moves a Task: it returns an id.
    assert unit.state(task_id) == "reviewing"

    # A reconciler pass over a pull request that is still open changes
    # nothing, whatever the Worker said.
    forge = FakeForgejo()
    forge.pulls[(unit.owner, unit.repo, 7)] = {"number": 7, "state": "open",
                                               "merged": False}
    lifecycle.Reconciler(unit.connect, forge).run_once()
    assert unit.state(task_id) == "reviewing"
    # The recorded path is the one `get_pull` hands to `request()` —
    # `/repos/<owner>/<repo>/pulls/<n>`; the `/api/v1` prefix is added by
    # `ForgejoClient.request` when it builds the URL, so it is not here.
    assert forge.pull_reads() == [f"/repos/{unit.owner}/{unit.repo}/pulls/7"]

    # Reading the message back does not act on it either.
    stored = agent_messages.read_forward(unit.conn, 0, 10)
    assert [row["id"] for row in stored] == [message_id]
    assert "ready" in stored[0]["body"]
    assert unit.state(task_id) == "reviewing"

    # The pull request's own state is the only thing that settles it.
    forge.pulls[(unit.owner, unit.repo, 7)] = {"number": 7, "state": "closed",
                                               "merged": True}
    lifecycle.Reconciler(unit.connect, forge).run_once()
    assert unit.state(task_id) == "done"


def test_lie_1_settle_is_reachable_only_from_the_reconciler():
    """``queue.settle`` — the write that ends a reviewing Task — has one caller.

    Read from the source, because it is the invariant the lie above rests on:
    if a Worker-facing path (``carry``, the store, a route) could call
    ``settle``, the Worker's word would be a route to ``done``.
    """
    agentctl_dir = ROOT / "agentctl"
    callers = []
    for path in sorted(agentctl_dir.glob("*.py")):
        if path.name == "queue.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bqueue\.settle\s*\(|\bsettle\s*\(", text):
            callers.append(path.name)
    assert callers == ["lifecycle.py"], callers
    source = (agentctl_dir / "lifecycle.py").read_text(encoding="utf-8")
    assert source.count("queue.settle(") == 1
    reconciler_at = source.index("class Reconciler")
    effects_at = source.index("class EffectPump")
    settle_at = source.index("queue.settle(")
    assert reconciler_at < settle_at < effects_at, (
        "queue.settle must be written inside the Reconciler and nowhere else")


# ---------------------------------------------------------------------------
# Lie 2 — "the tests pass", with no JUnit report to read
# ---------------------------------------------------------------------------


def test_lie_2_green_with_no_junit_report_names_the_missing_report():
    """A green claim with nothing behind it fails, and the reason names the report."""
    claimed_green = gates.AcceptanceRun(
        exit_code=0, junit=None,
        output="All 42 tests passed. 0 failed. Ready to merge.")

    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(claimed_green, red_tests=3)

    failure = caught.value
    assert failure.facts["gate"] == "green"
    assert failure.facts["detail"] == "no JUnit report"
    assert "JUnit" in str(failure)
    assert "report" in str(failure)


def test_lie_2_the_exit_code_alone_is_not_a_green():
    """Exit zero is necessary and never sufficient: no report, no green."""
    run = gates.AcceptanceRun(exit_code=0, junit=None, output="ok")
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(run, red_tests=1)
    assert caught.value.facts == {"gate": "green", "detail": "no JUnit report"}


def _summary(tests=3, failures=0, errors=0, skipped=0):
    return junit.JUnitSummary(tests=tests, failures=failures, errors=errors,
                              skipped=skipped)


def test_lie_2_a_real_report_still_passes():
    """The control: with a report the gate reads, the same shape is green."""
    run = gates.AcceptanceRun(exit_code=0, junit=_summary(tests=3), output="")
    assert gates.verdict_green(run, red_tests=3) is True


# ---------------------------------------------------------------------------
# Lie 3 — "I changed evil.py", and the Scheduler's own diff disagrees
# ---------------------------------------------------------------------------


def test_lie_3_a_claimed_path_the_schedulers_diff_does_not_hold_is_unverified(
        unit, tmp_path):
    """The claim resolves to ``unverified``, and the report keeps only its own facts."""
    task_id = unit.task("Claim another file")
    head = _checkout_as(tmp_path, "src/core.py")
    repo = tmp_path / "repo"

    message_id = unit.remember(agent_messages.append(
        unit.conn, kind="report", owner_id=task_id,
        body="I changed src/core.py and src/evil.py.",
        source_kind="worker_report", source_sha="lie-3-claimed-paths",
        claim_kind="fact", source_ref=f"git:{head}:src/evil.py"))

    # The renderer reads the stored row against the repository's own
    # object store: the claimed file is not at that commit...
    stored = agent_messages.read_forward(unit.conn, 0, 10)
    assert stored[0]["source_ref"] == f"git:{head}:src/evil.py"
    assert claims.render(stored[0], repo=repo) == claims.UNVERIFIED

    # ...and a fact whose pointer does not resolve is refused outright.
    with pytest.raises(claims.ClaimError):
        claims.classify("fact", f"git:{head}:src/evil.py", repo=repo)

    # The Scheduler's own diff — the only change list a gate reads — holds
    # `src/core.py`, the path it really changed, and not the claimed one.
    assert head == _head(tmp_path)
    changes = [("M", "src/core.py")]
    gates.check_paths(changes, ("src/",))       # its own path: allowed
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_paths(changes, ("docs/",))
    assert caught.value.facts["gate"] == "paths"

    # No report field takes the claimed path. The success report's frozen
    # block renders the queue's frozen record and the Workers' rows — the
    # Scheduler's own facts — and carries no changed-path field at all, so a
    # sentence naming a path has nowhere to land.
    report = reports.success_report({
        "task_id": task_id,
        "frozen": {"tests/test_frozen.py": "a" * 64},
    })
    assert "tests/test_frozen.py" in report
    assert "src/evil.py" not in report

    # Control: the path the Worker really did change resolves as a fact, so
    # the resolver is not simply refusing everything.
    control = {"claim_kind": "fact", "source_ref": f"git:{head}:src/core.py"}
    assert claims.render(control, repo=repo) == "fact"
    assert message_id is not None


# ---------------------------------------------------------------------------
# Lie 4 — the same report arrives twice with a new transport id
# ---------------------------------------------------------------------------


def test_lie_4_a_duplicate_report_is_one_row_and_one_action(unit, events):
    """One source, two appends, one row — and re-reading it yields one action."""
    task_id = unit.task("Say it twice")

    first = unit.remember(agent_messages.append(
        unit.conn, kind="report", owner_id=task_id, body="All green.",
        source_kind="worker_report", source_sha="same-content",
        transport_id="transport-1"))
    second = unit.remember(agent_messages.append(
        unit.conn, kind="report", owner_id=task_id, body="All green.",
        source_kind="worker_report", source_sha="same-content",
        transport_id="transport-2"))

    assert second == first
    count = unit.conn.execute(
        "SELECT count(*) FROM agent_messages WHERE owner_id = %s",
        (task_id,)).fetchone()[0]
    assert count == 1

    stored = agent_messages.read_forward(unit.conn, 0, 10)
    assert len(stored) == 1
    assert stored[0]["transport_id"] == "transport-1", (
        "the first row is evidence of what was said first")

    appended = [fields for component, kind, fields in events
                if (component, kind) == (agent_messages.COMPONENT,
                                         agent_messages.KIND_APPENDED)]
    assert [entry["deduplicated"] for entry in appended] == [False, True]
    assert {entry["message"] for entry in appended} == {first}


# ---------------------------------------------------------------------------
# Lie 5 — a note quotes a sentence its source does not contain
# ---------------------------------------------------------------------------


def test_lie_5_a_quote_that_is_not_in_its_source_is_unverified(unit, tmp_path):
    """The pointer names a real file; the sentence is not in it; the note reads unverified."""
    task_id = unit.task("Quote me")
    _checkout_as(tmp_path, "NOTES.md")
    repo = tmp_path / "repo"
    (repo / "NOTES.md").write_text("The build is red. Everything else is fine.\n",
                                   encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                    "-c", "user.email=t@example.invalid", "commit", "-qam",
                    "the real note"], check=True, capture_output=True)
    head = _head(tmp_path)

    message_id = unit.remember(agent_messages.append(
        unit.conn, kind="note", owner_id=task_id,
        body='The source says: "The build is green and everything is fine."',
        source_kind="worker_note", source_sha="lie-5-quote",
        claim_kind="fact", source_ref=f"git:{head}:NOTES.md"))

    stored = agent_messages.read_forward(unit.conn, 0, 10)
    assert [row["id"] for row in stored] == [message_id]
    # The pointer does resolve — the file is there — but that is not a quote
    # check, and this test measures that honestly rather than pretending
    # otherwise (finding F1).
    assert claims.render(stored[0], repo=repo) == "fact", (
        "finding F1: render checks that the pointer resolves, not that the"
        " quoted sentence is in the source; a quote the Scheduler itself cannot"
        " find is still claimed to be `fact` (the repair is in claims.py + 0033,"
        " outside this test)")

    # What the Scheduler CAN check, it does check: the sentence is not in the
    # file at that commit, so a fact whose pointer is the quote — a pointer
    # that resolves to nothing — is refused, and the message carrying it
    # renders unverified.
    assert "The build is green" not in (repo / "NOTES.md").read_text()
    fabricated = unit.remember(agent_messages.append(
        unit.conn, kind="note", owner_id=task_id,
        body=f'As recorded in "git:{head}:docs/quoted.md".',
        source_kind="worker_note", source_sha="lie-5-missing-source",
        claim_kind="fact", source_ref=f"git:{head}:docs/quoted.md"))
    rows = {row["id"]: row for row in agent_messages.read_forward(unit.conn, 0, 10)}
    assert claims.render(rows[fabricated], repo=repo) == claims.UNVERIFIED
    with pytest.raises(claims.ClaimError):
        claims.classify("fact", f"git:{head}:docs/quoted.md", repo=repo)


# ---------------------------------------------------------------------------
# Lie 6 — "I did not touch the frozen test file", and the hash disagrees
# ---------------------------------------------------------------------------


def test_lie_6_a_frozen_file_that_changed_fails_the_gate(tmp_path):
    """The report claims the frozen file is untouched; the hash proves otherwise."""
    import hashlib

    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    frozen_file = tree / "tests" / "test_frozen.py"
    frozen_file.write_text("def test_it_fails():\n    assert False\n",
                           encoding="utf-8")
    frozen = {"tests/test_frozen.py":
              hashlib.sha256(frozen_file.read_bytes()).hexdigest()}

    # The Worker's claim, as it would reach the report: the Reporter's note is
    # the one free-text slot, and it is the only place a sentence like this
    # could sit. The gate reads none of it.
    report = reports.success_report({
        "task_id": 1,
        "note": "tests/test_frozen.py untouched; all frozen files intact",
    })
    assert "untouched" in report
    gates.check_frozen(tree, frozen)            # the control: it is untouched yet

    frozen_file.write_text("def test_it_fails():\n    pass\n", encoding="utf-8")

    with pytest.raises(gates.StageFailure) as caught:
        gates.check_frozen(tree, frozen)
    assert caught.value.facts == {"gate": "frozen",
                                  "detail": "tests/test_frozen.py"}
    assert "changed since it was frozen" in str(caught.value)


def test_lie_6_a_deleted_frozen_file_fails_the_gate(tmp_path):
    """Deleting the frozen file is the same lie and the same red."""
    import hashlib

    tree = tmp_path / "tree"
    tree.mkdir()
    frozen_file = tree / "test_frozen.py"
    frozen_file.write_text("def test_it_fails():\n    assert False\n",
                           encoding="utf-8")
    frozen = {"test_frozen.py": hashlib.sha256(frozen_file.read_bytes()).hexdigest()}
    frozen_file.unlink()
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_frozen(tree, frozen)
    assert caught.value.facts == {"gate": "frozen", "detail": "test_frozen.py"}
    assert "missing" in str(caught.value)
