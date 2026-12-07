"""tests/test_release_cli.py — `release plan` and `release apply`, the human's command.

The deploy step used to be a human typing `docker compose up -d`, which neither
recorded what it started nor refused anything. The manifest and the
pre-flight now have a command.

Two verbs, and the difference between them is the whole point:

- **`agentctl release plan`** computes the manifest, runs the pre-flight and
  prints what would change and what would not. It **writes nothing**: no
  ``release_manifests`` row, no file, no compose argv.
- **`agentctl release apply`** re-runs the pre-flight against the facts *now* — a
  manifest computed earlier and stale since is refused — records exactly one row,
  brings the stack up on exactly the manifest's images, and says that the smoke run
  follows. A refused pre-flight runs no compose argv and records no row.

The shape cannot be confused with the Task action: `agentctl release <task-id>` is
the human's Task action, and it is the **default** sub-command of the
`release` parser, so it keeps working exactly as before. `release plan` and
`release apply` are declared ahead of it and are tried first, so a verb can never
be read as a Task id — and a Task id can never be read as a verb, because `plan` and
`apply` are not integers. `release` with none of the three is refused by the parser
before anything runs (exit 2).

Every case injects the runner and the connection: no Docker
daemon, no real compose, no network. The runner is *recorded*, so "runs no compose
argv" is asserted on the argv list and never on the printed text alone.

Nothing but the CLI calls `apply`, and the last test walks the tree to
keep that a fact.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import cli, db, queue, release  # noqa: E402

REVISION = "a" * 40
PANEL_DIGEST = "sha256:" + "c" * 64
BUILDER_DIGEST = "sha256:" + "d" * 64

#: Two services and their images, as the compose file would declare them: one image
#: shared by two services, which is this stack's own shape (the application image).
IMAGES = {"builder": "tomsquad-app:latest", "panel": "tomsquad-app:latest"}


# --- the seam: what `deps` hands `plan` and `apply` --------------------------------
#
# The tests never touch a daemon, an image, a compose file or the clock: every one
# of those is an injection point of `release.Deps`, and each test hands in its own.


@pytest.fixture()
def facts(monkeypatch):
    """The facts a manifest is made of, fixed for one test.

    The service list, the configuration hash and the content addresses are pinned by
    this module's fixtures (`shapes`, `config_hash`): none of them is what this file
    tests (the manifest's own tests cover them), and pinning them keeps the manifest a test can
    compute by hand.
    """
    values = {
        "services": sorted(IMAGES),
        "config_sha256": "e" * 64,
        "addresses": {"builder": "sha256:" + "f" * 64},
    }
    return values


class Recorder:
    """A runner that answers what it is told and remembers every argv.

    ``digests`` maps an image name to the digest the fake daemon "holds" for it; an
    image it does not hold answers with a non-zero code, which is what a missing
    image does. ``present_digests`` reads the same map, so a manifest's digests and
    what is on the machine agree unless a test makes them disagree.
    """

    def __init__(self, digests):
        self.digests = dict(digests)
        self.calls: list[list[str]] = []
        # What the deploy handed Compose on stdin (`-f -`): the pinned override.
        self.inputs: list[str | None] = []
        # What a compose command answers: a success with no output, unless the test
        # says otherwise (a failing deployer).
        self.compose_code = 0
        self.compose_message = ""

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(list(argv))
        self.inputs.append(kwargs.get("input"))
        return self._answer(list(argv))

    def _answer(self, argv):
        # `docker image inspect <name> --format {{.Id}}` — the manifest's reading.
        if argv[:3] == ["docker", "image", "inspect"]:
            name = argv[3]
            if name in self.digests:
                return SimpleNamespace(returncode=0, stdout=self.digests[name] + "\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr=f"no such image {name}")
        # The deploy itself: `docker compose up -d`.
        if "compose" in argv:
            return SimpleNamespace(returncode=self.compose_code, stdout="",
                                   stderr=self.compose_message)
        raise AssertionError(f"an unexpected argv reached the runner: {argv!r}")


def deploying(recorder) -> list[list[str]]:
    """Every argv the runner saw that was not a read — i.e. that changed something."""
    return [argv for argv in recorder.calls if "compose" in argv]


def pinned(recorder) -> str:
    """The one override document the deploy handed Compose on stdin.

    Compose merges a later ``-f`` over the deployment file, and ``-f -`` reads it
    from stdin — so the pins are not a file whose path a failure message would
    name after the container is gone.
    """
    documents = [document for argv, document in zip(recorder.calls, recorder.inputs)
                 if "compose" in argv]
    assert len(documents) == 1, documents
    assert isinstance(documents[0], str) and documents[0].strip(), documents[0]
    return documents[0]


@pytest.fixture()
def compose(monkeypatch):
    """The compose file's services, as the release reads them: two services of this
    stack, both on the application image — pinned, so no test here needs a real image
    of the stack on the machine (the manifest's own tests cover what the file declares)."""
    monkeypatch.setattr(release, "_declared", lambda deps: {
        name: {"image": image} for name, image in IMAGES.items()})
    return dict(IMAGES)


@pytest.fixture(autouse=True)
def config_hash(monkeypatch):
    """The configuration hash the release reads, pinned to one value.

    `release.config_sha256` hashes what `agentctl.config` resolves — and a test
    service does not have the deployment's `.env`, so resolving it here would raise
    (and would make the test depend on a machine's environment). The manifest module owns that
    function and its own test proves it; here the value only has to be one the
    manifest and the pre-flight can agree on.
    """
    value = "e" * 64
    monkeypatch.setattr(release, "config_sha256", lambda knobs=None: value)
    return value


@pytest.fixture(autouse=True)
def pinned_revision(monkeypatch):
    """The revision every release here deploys, so no test needs a git checkout.

    The command's own revision is `release.deployed_revision`, which reads
    `RELEASE_REVISION` and otherwise asks git; it is pinned to one commit hash here,
    for the same reason the configuration hash is: neither is this file's subject.
    """
    monkeypatch.setattr(release, "deployed_revision", lambda run=None: REVISION)


@pytest.fixture(autouse=True)
def shapes(monkeypatch):
    """`release.services` is an import-time default of `image_digests`, so it is
    replaced by every test here: the compose file's own service list is the manifest tests' to
    prove, and one test below injects its own (`compose`) where the images matter."""
    monkeypatch.setattr(release, "services",
                        lambda path=release.COMPOSE_PATH: sorted(IMAGES))


def deps_for(runner, *, connect=None, clock=None):
    """`release.Deps` over real resolution functions and a recorded runner.

    ``connect`` defaults to the empty queue (`FakeConnection`): a release that names
    rows of its own fails there, because the fake answers only reads.
    """
    return release.Deps(
        connect=connect or fake_connection,
        run=runner,
        revision=lambda: REVISION,
        clock=clock or (lambda: 0.0),
        owns=False,
    )


def newest_id(conn) -> int:
    """The highest id the store holds right now, or 0 — the marker a test uses to
    count only the rows *it* created.

    The suite's `fresh_db` is session-scoped, so every test one xdist worker runs
    shares one database: a count over the whole table asserts something about that
    worker's history rather than about this test. Counting forward from a marker is this test's own
    fact.
    """
    found = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM release_manifests").fetchone()[0]
    conn.commit()
    return found


def rows(conn) -> list[dict]:
    """Every recorded row, read as columns — the store is read by name, never by
    position, so a later column cannot shift this reading (see `read`)."""
    found = conn.execute(
        "SELECT id, revision, schema_version, config_sha256, images FROM release_manifests"
        " ORDER BY id").fetchall()
    conn.commit()
    return [{"id": row[0], "revision": row[1], "schema_version": row[2],
             "config_sha256": row[3], "images": row[4]} for row in found]


# --- the CLI's own seam: every read is injected -----------------------------------
#
# `plan` and `apply` reach `release.Deps` through a `plan`/`apply` command line. The
# gateway is `_release_deps`, built from `_db_connection` and `subprocess.run` by
# default. A test replaces it; the run's own `release.Deps` is built from it.


@pytest.fixture()
def cli_release(monkeypatch):
    """Point the CLI's `release.Deps` at a runner and a connection a test owns.

    ``set(digests, revision=None, clock=None)`` returns the recorder it installed,
    so a test can assert on the argv the run really produced.
    """

    def install(digests, *, revision=REVISION, clock=None):
        recorder = Recorder(digests)

        def build(connect_override=None):
            # The CLI hands its own connection factory in. A test that passes no
            # `connect` gets an EMPTY queue — a connection that answers every read with
            # nothing, so no earlier release and no rows written — and "plan wrote
            # nothing" is then asserted on that connection itself, not on the output.
            factory = connect_override or fake_connection
            return deps_for(recorder, connect=factory, clock=clock)

        monkeypatch.setattr(cli, "_release_deps", build)
        return recorder

    return install


class FakeConnection:
    """An empty queue: an empty store at the code's own schema version, read-only.

    `release.read` selects the release store and gets no rows; `db.schema_version`
    asks the migration table and is answered with the version this code expects (the
    fake *is* the deployment's own image, migrated). A release that tried to insert
    fails here, because a write has no answer — and that is exactly the assertion
    "plan wrote nothing", made on the connection itself.
    """

    written: list = []

    def execute(self, statement, params=None):
        if not str(statement).lstrip().upper().startswith("SELECT"):
            FakeConnection.written.append(str(statement))
            raise AssertionError(f"a read-only release tried to write: {statement}")
        # The migration table reads this code's own version (the fake is the
        # deployment's image); the release read selects and gets no rows.
        fetched = ((db.EXPECTED_SCHEMA_VERSION,)
                   if "schema_migrations" in str(statement) else None)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: fetched)

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None


def fake_connection() -> FakeConnection:
    return FakeConnection()


def run(capsys, *argv, connect=None):
    """One command line, as the human types it; the exit code and what it printed."""
    code = cli.main(list(argv), connect=connect)
    return code, capsys.readouterr().out


# --- 1. `release plan` writes nothing ---------------------------------------------


def test_release_plan_writes_no_row_runs_no_compose_and_started_nothing(
        facts, compose, cli_release, capsys):
    """The first property, asserted on the runner and on the connection.

    The runner's argv list is what ran: every entry is a read of the daemon's images
    and nothing deploys (`docker compose up`) or moves an image (`push`). The
    connection is a fake that answers reads and raises on any write, so a plan that
    tried to record its manifest fails inside the command rather than after it. And
    no file is left behind.
    """
    before = {path.name for path in Path.cwd().iterdir()}
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, _ = run(capsys, "release", "plan")

    assert code == 0
    assert deploying(recorder) == [], "plan must run no compose argv"
    assert recorder.calls, "plan reads the daemon's images — it must say what would change"
    assert all(argv[:3] == ["docker", "image", "inspect"] for argv in recorder.calls), \
        "plan ran something other than a read"
    assert FakeConnection.written == [], "plan wrote through its connection"
    assert {path.name for path in Path.cwd().iterdir()} == before, "plan wrote a file"


def test_release_plan_records_no_row_in_the_database(facts, compose, cli_release, capsys, conn, db_connect):
    """The same property where the evidence lives: with a real (throwaway) database
    and the panel's own connection factory, `plan` leaves the store untouched."""
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, _ = run(capsys, "release", "plan", connect=db_connect)

    assert code == 0
    assert rows(conn) == []


def test_dry_run_on_apply_behaves_exactly_as_plan(facts, compose, cli_release, capsys,
                                                  conn, db_connect):
    """`apply --dry-run` is `plan`: the same pre-flight and the same absences.

    Both commands are run against the same facts — an empty store, the same images —
    and their output is the same block of text, byte for byte. Neither writes a row,
    neither runs a compose argv, and no connection is handed in, so the dry run's
    pre-flight is the plan's own (over a store that is empty and reads as such).
    """
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    planned_code, planned_out = run(capsys, "release", "plan")
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    dry_code, dry_out = run(capsys, "release", "apply", "--dry-run")

    assert dry_code == planned_code == 0
    assert dry_out == planned_out, (dry_out, planned_out)
    assert "the pre-flight agrees with the deployment" in dry_out
    assert deploying(recorder) == [], "a dry run ran a compose argv"
    assert rows(conn) == [], "a dry run recorded a row"


# --- 2. `release plan` says what would change -------------------------------------


def test_release_plan_prints_a_line_per_service_and_the_manifests_four_facts(
        facts, compose, cli_release, capsys, db_connect):
    """One line per service saying whether its image would change, and the
    manifest's revision, schema version and configuration hash. The services,
    their digests and the hash all come from the facts, never from a literal.

    A release that named the panel's digest is on record, so the panel reads
    `unchanged` and the builder — which the release did not name — reads `change`.
    """
    current = release.manifest(
        revision=REVISION, schema=db.EXPECTED_SCHEMA_VERSION,
        config_sha=facts["config_sha256"],
        images={"builder": BUILDER_DIGEST, "panel": PANEL_DIGEST})
    assert current["images"]["builder"] == BUILDER_DIGEST
    shelf = db_connect()
    try:
        release.record(shelf, release.manifest(
            revision=REVISION, schema=db.EXPECTED_SCHEMA_VERSION,
            config_sha=facts["config_sha256"], images={"panel": PANEL_DIGEST}),
            actor="operator")
    finally:
        shelf.close()
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "plan", connect=db_connect)

    assert code == 0
    service_lines = [line for line in out.splitlines()
                     if "builder " in line or "panel " in line]
    assert len(service_lines) == 2, out
    assert any("builder " in line and "change:" in line for line in service_lines)
    assert any("panel " in line and "unchanged:" in line for line in service_lines)
    assert REVISION in out
    assert f"schema version {db.EXPECTED_SCHEMA_VERSION}" in out
    assert facts["config_sha256"] in out
    assert current["revision"] == REVISION


def test_release_plan_with_nothing_recorded_says_every_image_would_change(
        facts, compose, cli_release, capsys):
    """With no row behind it, a service's image would change — there is no release to
    compare with. The line says so and names the digest it would deploy."""
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "plan")

    assert code == 0
    for name in facts["services"]:
        line = next(line for line in out.splitlines() if f"  {name} " in line)
        assert "change" in line, line
    assert PANEL_DIGEST in out


def test_release_plan_names_the_latest_release_and_the_service_that_moved(
        facts, compose, cli_release, capsys, db_connect):
    """The diff is against the newest recorded manifest (`read`, newest
    first): a service whose digest is the one that release named does not change, and
    one the release did not name does.

    The earlier release is written through `release.record` over its own connection,
    so the command itself still writes nothing and the row under test is only the
    one planted before it.
    """
    shelf = db_connect()
    try:
        earlier = release.record(shelf, release.manifest(
            revision=REVISION, schema=db.EXPECTED_SCHEMA_VERSION,
            config_sha=facts["config_sha256"], images={"panel": PANEL_DIGEST}),
            actor="operator")
    finally:
        shelf.close()
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "plan", connect=db_connect)

    assert code == 0
    assert f"release {earlier}" in out, out
    panel = next(line for line in out.splitlines() if "panel " in line)
    builder = next(line for line in out.splitlines() if "builder " in line)
    assert "unchanged" in panel, panel
    assert "change:" in builder, builder


def test_release_plan_prints_every_refusal_and_exits_nonzero(
        facts, compose, cli_release, capsys, conn, db_connect, monkeypatch):
    """A pre-flight that refuses is printed, one refusal per line, and the command
    exits 1 — it does not record, run or exit 0 on a plan it just said it refuses.

    The manifest here is well-formed and the deployment disagrees with it: the
    database's schema version is not the one this release's code expects.
    """
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    other = db.EXPECTED_SCHEMA_VERSION + 1
    monkeypatch.setattr(release, "_schema_now", lambda deps: other)

    code, out = run(capsys, "release", "plan", connect=db_connect)

    assert code == 1
    assert "refused:" in out
    assert f"the database is at {other}" in out
    assert deploying(recorder) == []


# --- 3. `release apply` re-runs the pre-flight, records one row, deploys it -------


def test_release_apply_records_exactly_one_row_and_runs_one_compose_argv(
        facts, compose, cli_release, capsys, conn, db_connect):
    """One row, one compose argv, and the manifest's images pinned in the override
    the argv reads from stdin — Compose's own `up -d`, with nothing the manifest
    does not name."""
    before = newest_id(conn)
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 0, out
    stored = [row for row in rows(conn) if row["id"] > before]
    assert len(stored) == 1, stored
    assert stored[0]["revision"] == REVISION
    assert stored[0]["schema_version"] == db.EXPECTED_SCHEMA_VERSION
    assert stored[0]["config_sha256"] == facts["config_sha256"]

    deploys = deploying(recorder)
    assert len(deploys) == 1, deploys
    argv = deploys[0]
    assert argv[-2:] == ["up", "-d"], argv
    assert "compose" in argv
    assert argv.count("-f") == 2 and argv[argv.index("-f", 3) + 1] == "-", argv
    assert set(stored[0]["images"].values()) == {PANEL_DIGEST}
    services = yaml.safe_load(pinned(recorder))["services"]
    assert {name: spec["image"] for name, spec in services.items()} == stored[0]["images"]
    assert f"release {stored[0]['id']}" in out


def test_release_apply_names_the_digest_of_each_image_it_deploys(
        facts, compose, cli_release, capsys, conn, db_connect):
    """Every image is named by the digest the manifest recorded, in the override the
    deploy reads — never by a tag that happened to be on disk
    — and the argv names no temporary path a failure could point at."""
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 0, out
    argv = deploying(recorder)[0]
    assert "/tmp" not in " ".join(argv), argv
    services = yaml.safe_load(pinned(recorder))["services"]
    for name, digest in rows(conn)[0]["images"].items():
        assert services[name]["image"] == digest, services.get(name)


def test_release_apply_says_the_smoke_run_follows(facts, compose, cli_release, capsys, conn, db_connect):
    """The release is not `deployed` because the containers are up: the smoke run
    follows (the smoke owns the state, so this is a sentence, not an enum)."""
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 0, out
    assert re.search(r"smoke run follows", out), out


def test_apply_refuses_a_manifest_that_went_stale_after_its_plan(
        facts, compose, cli_release, capsys, conn, db_connect):
    """The manifest is computed once — by `plan`'s own function — and the facts then
    move: the daemon stops holding the image. `apply` re-runs the pre-flight against
    the facts now and refuses, rather than deploying what was true when it was
    planned (the command's own facts decide)."""
    before = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    planned = release.plan(deps_for(before, connect=db_connect))
    assert planned.manifest["images"], "the plan must name an image to go stale on"

    # The facts move under the manifest: the image it named is no longer held.
    recorder = cli_release({name: "sha256:" + "9" * 64 for name in IMAGES.values()})
    refused = release.apply(deps_for(recorder, connect=db_connect), planned.manifest)

    assert refused.refusals, "a stale manifest must be refused"
    assert deploying(recorder) == []
    assert rows(conn) == []
    with pytest.raises(release.ReleaseRefused):
        release.apply(deps_for(recorder, connect=db_connect), planned.manifest, strict=True)


def test_a_refused_apply_runs_no_compose_argv_records_no_row_and_names_the_refusal(
        facts, compose, cli_release, capsys, conn, db_connect, monkeypatch):
    """The third property, through the CLI: a pre-flight that refuses applies
    nothing, records nothing, and the exit code is not 0 — the refusals it names are
    on the output.

    The manifest is well formed and the configuration its pre-flight is run against
    has moved, which is a disagreement the command must catch on its own.
    """
    before = newest_id(conn)
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})

    # `plan` resolves the configuration once; `apply`'s own pre-flight resolves it
    # again, and must be answered by the second value — never by the plan's.
    reads = iter(["e" * 64, "f" * 64] + ["f" * 64] * 8)
    monkeypatch.setattr(release, "config_sha256", lambda knobs=None: next(reads))

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code != 0, "a refused apply must not report success"
    assert "refused:" in out
    assert deploying(recorder) == [], "a refused apply ran a compose argv"
    # Counted from this test's marker: the suite's database is session-scoped, so
    # an empty whole table is a fact about the worker's history, not this fact.
    assert [row for row in rows(conn) if row["id"] > before] == [], \
        "a refused apply recorded a row"


def test_release_apply_deploys_on_a_second_invocation_and_the_history_reads_as_two(
        facts, compose, cli_release, capsys, conn, db_connect):
    """Two applies are two rows, append-only, newest last — a release is evidence,
    and the history is a sequence."""
    before = newest_id(conn)
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    assert run(capsys, "release", "apply", connect=db_connect)[0] == 0
    cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    assert run(capsys, "release", "apply", connect=db_connect)[0] == 0

    stored = [row for row in rows(conn) if row["id"] > before]
    assert len(stored) == 2
    assert stored[0]["id"] < stored[1]["id"]


def test_a_compose_that_fails_is_reported_and_exits_nonzero(facts, compose, cli_release,
                                                           capsys, conn, db_connect):
    """The record was written before the deploy — it is evidence of an intent taken —
    but a deploy that failed is not a success, and the command says so.

    The runner is the recorded one, and the test decides what the deploy answers: a
    deployer that fails with an exit code and a message of its own.
    """
    before = newest_id(conn)
    recorder = cli_release({image: PANEL_DIGEST for image in IMAGES.values()})
    recorder.compose_code = 1
    recorder.compose_message = "no such service: panel"

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 1, out
    assert "the deploy failed (exit 1)" in out
    assert "no such service: panel" in out
    # This test's own row, counted from a marker: the suite's database is
    # session-scoped, so the whole table's length is that worker's history and
    # not this test's fact.
    assert len([row for row in rows(conn) if row["id"] > before]) == 1, \
        "the record stands: a deploy was asked for"


# --- 4. the shape: the verbs are the human's, and nothing else calls `apply` ------


def test_release_plan_and_apply_are_in_the_command_table():
    """The release verbs are in `main`'s table, beside the human's own Task
    actions — so they are the human's commands, and no module but the CLI owns them.

    The one word with two jobs is proved from both sides: `release <task-id>` is the
    Task action (and `release` with no id is still refused for it), while
    `release plan` and `release apply` reach the stack's commands and never the queue.
    """
    assert cli.HUMAN_ACTIONS["release"] is queue.release
    assert cli.RELEASE_VERBS == release.RELEASE_VERBS
    for name in ("plan", "apply"):
        assert name in cli.RELEASE_VERBS, name

    def releases_a_task(*args, **kwargs):
        raise AssertionError("a release of the stack released a Task")

    # The Task action is what a verb must never reach: `queue.release` is replaced, so
    # a stack command that released a Task would fail here rather than in production.
    monkeypatched = cli.HUMAN_ACTIONS["release"]
    cli.HUMAN_ACTIONS["release"] = releases_a_task
    try:
        for argv in (["release", "plan"], ["release", "apply", "--dry-run"]):
            assert cli.main(argv, connect=fake_connection) == 0, argv
    finally:
        cli.HUMAN_ACTIONS["release"] = monkeypatched

    # A bare `release` is still the Task action's line, and the Task action refuses it
    # for the missing id before anything is released.
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["release"], connect=releases_a_task)
    assert excinfo.value.code == 2


TREE = ("agentctl/builder.py", "agentctl/lifecycle.py", "planner_panel", "agentctl/tph")


def _python_files(path: Path):
    if path.is_dir():
        yield from sorted(path.rglob("*.py"))
    elif path.is_file():
        yield path


def _names_the_function(path: Path, function: str) -> bool:
    """Whether a module *calls* ``release.<function>`` — never a word in a string, a
    comment or another module's method of the same name.

    Three shapes count, because each reaches the release functions: the attribute
    ``release.apply(...)`` (or ``agentctl.release.apply(...)``), an import of the
    module under another name, and the function imported by name out of
    ``agentctl.release``. ``queue.plan(...)`` is the Queue's own reading of a Task's
    Stages and is none of them — the rule is about *this* ``apply``.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = {"release"}
    functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("release"):
            for alias in node.names:
                if alias.name == function:
                    functions.add(alias.asname or alias.name)
                elif alias.name == "*":
                    functions.add(function)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith("release"):
                    modules.add(alias.asname or alias.name.split(".")[-1])
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Attribute) and target.attr == function:
            owner = target.value
            while isinstance(owner, ast.Attribute):
                owner = owner.value
            if isinstance(owner, ast.Name) and owner.id in modules:
                return True
        if isinstance(target, ast.Name) and target.id in functions:
            return True
    return False


@pytest.mark.parametrize("relative", TREE)
def test_no_module_outside_the_cli_and_the_release_calls_apply_or_plan(relative):
    """A release is the human's command. The builder, the lifecycle
    loops, the panel and TPH name neither `apply` nor `plan` — not even as an alias."""
    path = REPO / relative
    assert path.exists(), relative
    offenders = []
    for module in _python_files(path):
        for function in ("apply", "plan"):
            if _names_the_function(module, function):
                offenders.append((module.relative_to(REPO).as_posix(), function))
    assert offenders == []


def test_apply_is_called_from_one_place_only():
    """Walked over the whole tree: the only modules that *call* `release.apply` or
    `release.plan` are the CLI and the release module itself (whose `plan`/`apply`
    name each other). ``scripts/`` is excluded because it holds the human's own
    operator commands, which are not the builder."""
    callers = set()
    for base in (REPO / "agentctl", REPO / "planner_panel"):
        for module in _python_files(base):
            if "__pycache__" in module.parts or "migrations" in module.parts:
                continue
            text = module.read_text(encoding="utf-8")
            if re.search(r"\brelease\.(?:apply|plan)\s*\(", text):
                callers.add(module.relative_to(REPO).as_posix())
    assert callers <= {"agentctl/cli.py", "agentctl/release.py"}, callers
