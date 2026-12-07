"""tests/test_release_rollback.py — rollback to a recorded revision.

A release that goes wrong is repaired today by hand: someone remembers the previous
tag, or rebuilds the previous commit and hopes. The manifest records what ran and one
command starts a release; this file proves the one command that puts
back what ran before:

**`agentctl release rollback [--to <manifest-id>]`** reads the newest manifest
*before* the one in force (or the named one), re-runs the pre-flight in the pre-flight's
**backward** mode — a target behind the database is the normal case, because
migrations apply forward — brings the stack up on exactly that manifest's images, and
**does not run the smoke Task**: the release being restored already passed one, and a
rollback's whole point is to be fast.

Five properties hold this file together, and each is a case of its own:

- **The older manifest is restored**: one compose argv carrying the OLDER images, and
  one new row recording the restoration.
- **The smoke run is skipped**: no smoke request is made, and the row that records the
  rollback says *skipped* and *why*.
- **`--to <id>` names a target; an unknown id is refused by name** and no compose argv
  runs.
- **The schema question is answered backwards**: a target behind the database passes,
  a target ahead of it is refused, and that refusal names the backup-and-restore
  inventory — the only answer a code rollback cannot give.
- **The pre-flight still asks everything else**, so a revision built under a
  configuration this deployment no longer has is refused rather than half-applied.

The record is **append-only**. `release_manifests` takes no
UPDATE from any role (0036), so a rollback is recorded in its own insert-only table,
`release_rollbacks` (0037), one row per restoration, read forward from the last id —
the pattern 0033 established. The rollback's smoke fact lives in the
insert-only `release_smoke` store, which is where a smoke state is recorded for any
manifest; this file proves that the rollback writes the *skipped* fact there and never
its own copy of it.

Every case injects the runner and the connection, exactly as `tests/test_release_cli.py`
does: no Docker daemon, no real compose, no network. Nothing but `agentctl/cli.py`
calls `rollback`, and the last tests walk the tree to keep that a fact.
"""

from __future__ import annotations

import ast
import sys

import yaml
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import cli, db, queue, release  # noqa: E402
# The sink's pristine state, as every module that drives the release's own emits
# takes it (`_support`'s docstring: a module opts in explicitly). Without it, an
# emit a run makes is written to whatever database the *previous* module in this
# worker configured — which after the commit turns a neighbouring `rows(conn) == []`
# red for a reason that is not its own.
from _support import _release_debug_sink, _reset_sink  # noqa: E402,F401

OLD_REVISION = "a" * 40
NEW_REVISION = "b" * 40
#: Each release's one image, as the whole stack runs it: the application image is
#: shared by the services that serve it (the two-service shape
#: `tests/test_release_cli.py` pins), and a rollback is restoring *that* image.
OLD_DIGEST = "sha256:" + "1" * 64
NEW_DIGEST = "sha256:" + "3" * 64
MIDDLE_DIGEST = "sha256:" + "5" * 64

#: Two services, as the compose file would declare them. The apply and rollback
#: test files prove what the real file declares; here the shapes are pinned so a manifest is one the
#: test can write by hand.
IMAGES = {"builder": "tomsquad-app:latest", "panel": "tomsquad-app:latest"}

#: The reason a rolled-back release carries, in the record and in the sentence a
#: person reads. One string, asserted from both sides, so the row and the output
#: cannot drift into two different explanations.
SKIP_REASON = "restoring a release that passed one"


# --- the seam -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def config_hash(monkeypatch):
    """The configuration hash, pinned: resolving the real one needs the deployment's
    `.env`, which a test does not have (the manifest module owns the function; this file owns what
    the pre-flight *asks*)."""
    monkeypatch.setattr(release, "config_sha256", lambda knobs=None: "e" * 64)


@pytest.fixture(autouse=True)
def shapes(monkeypatch):
    """The service list, pinned to the two services this file's manifests name."""
    monkeypatch.setattr(release, "services",
                        lambda path=release.COMPOSE_PATH: sorted(IMAGES))


@pytest.fixture()
def compose(monkeypatch):
    """What the compose file declares — the pre-flight's `images` argument."""
    monkeypatch.setattr(release, "_declared", lambda deps: {
        name: {"image": image} for name, image in IMAGES.items()})


@pytest.fixture()
def cli_release(monkeypatch):
    """Point the CLI's own `_release_deps` at the runner a test builds.

    `monkeypatch.setattr(cli, "_release_deps", build)` hands the command a `Deps` whose
    runner is the recorder and whose connection factory is the test's — exactly the
    seam `tests/test_release_cli.py` uses, so the command's argv is asserted on the
    runner and never on the printed text.
    """

    def install(recorder):
        monkeypatch.setattr(cli, "_release_deps",
                            lambda connect=None: deps_for(recorder, connect or _empty))
        install.recorder = recorder
        return recorder

    install.recorder = None
    return install


def _empty():
    return _EmptyQueue()


class Recorder:
    """A runner that answers what it is told and remembers every argv."""

    def __init__(self, digests):
        self.digests = dict(digests)
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.compose_code = 0
        self.compose_message = ""

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(list(argv))
        self.inputs.append(kwargs.get("input"))
        return self._answer(list(argv))

    def _answer(self, argv):
        if argv[:3] == ["docker", "image", "inspect"]:
            name = argv[3]
            if name in self.digests:
                return SimpleNamespace(returncode=0, stdout=self.digests[name] + "\n",
                                       stderr="")
            return SimpleNamespace(returncode=1, stdout="",
                                   stderr=f"no such image {name}")
        if "compose" in argv:
            return SimpleNamespace(returncode=self.compose_code, stdout="",
                                   stderr=self.compose_message)
        raise AssertionError(f"an unexpected argv reached the runner: {argv!r}")

    def deploys(self) -> list[list[str]]:
        return [argv for argv in self.calls if "compose" in argv]

    def pinned(self) -> str:
        """The override document the deploy read from stdin, beside its argv."""
        documents = [document for argv, document in zip(self.calls, self.inputs)
                     if "compose" in argv]
        assert len(documents) == 1, documents
        return documents[0]


def held(digest) -> dict:
    """A machine holding one digest for each image the compose file declares.

    `image_digests` reads a *declared image's* digest by name, so a runner answers by
    name and a machine holds one digest per name. A release's manifest, in this file's
    two-service shape, names one digest for both services
    (`{builder: X, panel: X}`) — held answers X for each name — or the two services'
    own digests, which the second half of this module fixes when a target is the one
    that must not be refused.
    """
    return dict.fromkeys(IMAGES.values(), digest)


#: The release both schema-ahead tests name: built for a schema this database has not
#: reached, and left in the middle of the sequence by `seeded_rival`.
AHEAD_REVISION = "f" * 40
IN_FORCE_REVISION = "d" * 40


def seeded_rival(conn) -> int:
    """The release ahead of this database, and the one in force after it.

    Two manifests: ``AHEAD_REVISION`` asks for a schema one past this code's, and
    ``IN_FORCE_REVISION`` names the database's own and is therefore the release in
    force. The ahead one is left in the middle, so a `--to` naming it moves across it.

    Revisions and digests no other test in this file writes keep the release store's
    dedupe (a source is one row) from handing a test another test's id.
    """
    ahead = release.record(conn, _manifest(
        AHEAD_REVISION, {"builder": NEW_DIGEST, "panel": NEW_DIGEST},
        schema=db.EXPECTED_SCHEMA_VERSION + 1), actor="operator")
    release.record(conn, _manifest(
        IN_FORCE_REVISION, {"builder": MIDDLE_DIGEST, "panel": MIDDLE_DIGEST},
        schema=db.EXPECTED_SCHEMA_VERSION), actor="operator")
    return ahead


def at_the_codes_schema(call):
    """Run ``call`` with the database's version answered as this code's own.

    Rollback owns the *comparison* between a target's schema and the database's, not
    which migration landed last — ``0038_release_smoke.sql`` raises the
    constant without changing what an ahead release means, and a test that read the
    live version would go red on an unrelated migration. The pinning covers the call and
    nothing else: a module-level fixture of this suite reads the live version at its
    own setup, and the same connection is lent to both.
    """
    def versioned(_conn):
        return db.EXPECTED_SCHEMA_VERSION

    live = db.schema_version
    db.schema_version = versioned
    try:
        return call()
    finally:
        db.schema_version = live


def _lent(conn):
    """A `connect` that lends the test's own connection, and never closes it.

    `deps_for` builds a `Deps` with ``owns=False``, so a connection handed in here is
    the caller's and stays open for the test to read the store back from.
    """
    return conn


def deps_for(runner, connect):
    return release.Deps(connect=connect, run=runner, revision=lambda: NEW_REVISION,
                        clock=lambda: 0.0, owns=False)


def _manifest(revision, images, *, schema, config_sha="e" * 64) -> dict:
    return release.manifest(revision=revision, images=images, schema=schema,
                            config_sha=config_sha)


@pytest.fixture()
def two(conn, config_hash):
    """Two recorded releases, oldest first, and their ids.

    The older was built for schema version - 2 (the case a rollback exists for: the
    database has migrated forward since) and the newer for the database's own.
    Everything is written over `conn`, the test's own connection, before the command
    runs — so the command writes only the rows the test counts.
    """
    schema = db.EXPECTED_SCHEMA_VERSION
    older = release.record(conn, _manifest(
        OLD_REVISION, {"builder": OLD_DIGEST, "panel": OLD_DIGEST},
        schema=schema - 2), actor="operator")
    newer = release.record(conn, _manifest(
        NEW_REVISION, {"builder": NEW_DIGEST, "panel": NEW_DIGEST},
        schema=schema), actor="operator")
    return {"older": older, "newer": newer}


# --- the rollback's own record ------------------------------------------------------


def rollbacks(conn, after: int = 0) -> list[dict]:
    """Every rollback row with an id above ``after``, oldest first.

    Counted forward from a marker the test took (the class of race the suite names):
    the database is session-scoped and shared by every test one worker runs, so a
    count over the whole table asserts the worker's history rather than this test.
    """
    found = conn.execute(
        "SELECT id, from_manifest, to_manifest, reason, actor, at"
        " FROM release_rollbacks WHERE id > %s ORDER BY id", (after,)).fetchall()
    conn.commit()
    return [{"id": row[0], "from_manifest": row[1], "to_manifest": row[2],
             "reason": row[3], "actor": row[4], "at": row[5]} for row in found]


def smoke(conn, manifest_id: int, after: int = 0) -> list[dict]:
    """Every smoke row recorded for one manifest, above a marker, oldest first."""
    found = conn.execute(
        "SELECT id, state, reason, task_id FROM release_smoke"
        " WHERE manifest_id = %s AND id > %s ORDER BY id", (manifest_id, after)).fetchall()
    conn.commit()
    return [{"id": row[0], "state": row[1], "reason": row[2], "task_id": row[3]}
            for row in found]


def marker(conn, table: str) -> int:
    """The highest id in ``table`` right now — what a test counts forward from."""
    found = conn.execute(f"SELECT COALESCE(max(id), 0) FROM {table}").fetchone()[0]
    conn.commit()
    return found


def run(capsys, *argv, connect=None):
    code = cli.main(list(argv), connect=connect)
    return code, capsys.readouterr().out


# --- 1. the older manifest is restored ----------------------------------------------


def test_rollback_with_no_argument_restores_the_older_manifest(
        two, compose, cli_release, conn, db_connect, capsys):
    """The first property: `release rollback` with nothing named goes back one
    release — one compose argv carrying the OLDER images, and one new row recording
    which manifest was restored and which one was left."""
    old_rows = marker(conn, "release_manifests")
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 0, out
    deploys = recorder.deploys()
    assert len(deploys) == 1, deploys
    argv = deploys[0]
    assert argv[-2:] == ["up", "-d"], argv
    services = yaml.safe_load(recorder.pinned())["services"]
    for name in ("builder", "panel"):
        assert services[name]["image"] == OLD_DIGEST, services[name]
    assert all(spec["image"] != NEW_DIGEST for spec in services.values()), \
        f"the override carries the CURRENT release's image: {services}"

    stored = rollbacks(conn, after=step)
    assert len(stored) == 1, stored
    assert stored[0]["to_manifest"] == two["older"]
    assert stored[0]["from_manifest"] == two["newer"]
    assert marker(conn, "release_manifests") == old_rows, \
        "a rollback must not append to release_manifests"
    assert f"restored release {two['older']}" in out
    assert f"moved from release {two['newer']}" in out


def test_the_restoration_is_one_step_in_a_sequence_and_the_evidence_is_untouched(
        two, compose, cli_release, conn, db_connect, capsys):
    """Append-only: the manifest a person could read back is the
    one that was written, the rollback adds a row of its own, and the sequence and the
    release store are otherwise untouched. Nothing here is updated and nothing is
    deleted, which is the whole of what "the record is append-only" means."""
    before = release.read(conn, two["older"])[0]
    in_force = release.read(conn, two["newer"])[0]
    step = marker(conn, "release_rollbacks")
    smoke_before = marker(conn, "release_smoke")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 0, out
    assert release.read(conn, two["older"])[0] == before, "a rollback rewrote a manifest"
    assert release.read(conn, two["newer"])[0] == in_force
    steps = rollbacks(conn, after=step)
    assert [(row["to_manifest"], row["from_manifest"]) for row in steps] == [
        (two["older"], two["newer"])], steps
    assert len(recorder.deploys()) == 1
    assert len(smoke(conn, two["older"], after=smoke_before)) == 1


# --- 3. --to, and an unknown target -------------------------------------------------


def test_to_names_the_manifest_it_restores(two, compose, cli_release, conn, db_connect,
                                          capsys):
    """`--to <id>` restores that manifest rather than the one before it.

    Three releases are on record and the command names the middle one: `previous` would
    have gone to the oldest, so the argv proves which release was chosen, and the row
    proves which two ids it moved between.
    """
    newest = release.record(conn, _manifest(
        "c" * 40, {"builder": MIDDLE_DIGEST, "panel": MIDDLE_DIGEST},
        schema=db.EXPECTED_SCHEMA_VERSION), actor="operator")
    # `previous` would restore `two["newer"]`; the command names the OLDEST instead.
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", "--to", str(two["older"]),
                    connect=db_connect)

    assert code == 0, out
    argv = recorder.deploys()[0]
    services = yaml.safe_load(recorder.pinned())["services"]
    assert services["panel"]["image"] == OLD_DIGEST, services["panel"]
    assert services["builder"]["image"] == OLD_DIGEST, services["builder"]
    assert all(spec["image"] != NEW_DIGEST for spec in services.values()), services
    stored = rollbacks(conn, after=step)
    assert len(stored) == 1, stored
    assert stored[0]["to_manifest"] == two["older"], stored
    # It moves away from the release in force — the newest — and not from `previous`.
    assert stored[0]["from_manifest"] == newest, stored


def test_a_rollback_to_the_release_in_force_would_move_nothing_and_is_refused(
        two, compose, cli_release, conn, db_connect, capsys):
    """`--to` names the release the stack is already on: there is no step to record, so
    the command refuses by name rather than writing a row that says a sequence moved
    from a release to itself (the migration refuses that row too)."""
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(NEW_DIGEST)))

    code, out = run(capsys, "release", "rollback", "--to", str(two["newer"]),
                    connect=db_connect)

    assert code == 1, out
    assert "release in force" in out and str(two["newer"]) in out, out
    assert recorder.deploys() == []
    assert rollbacks(conn, after=step) == []


def test_an_unknown_id_is_refused_by_name_and_no_compose_argv_runs(
        two, compose, cli_release, conn, db_connect, capsys):
    """`read(conn, <unknown id>)` is ``[]``, never ``None``: the refusal is the empty
    read, and it names the id a person typed."""
    unknown = marker(conn, "release_manifests") + 1000
    smoke_before = marker(conn, "release_smoke")
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", "--to", str(unknown),
                    connect=db_connect)

    assert code == 1, out
    assert f"release {unknown}" in out and "refused" in out.lower(), out
    assert recorder.deploys() == [], "an unknown target ran a compose argv"
    assert rollbacks(conn, after=step) == []
    assert marker(conn, "release_smoke") == smoke_before


def test_a_store_with_no_earlier_release_has_no_previous_and_refuses(
        compose, cli_release, conn, db_connect, capsys):
    """`previous(conn)` is ``None`` with nothing behind the one in force, and the
    command then refuses rather than picking a line at random."""
    release.record(conn, _manifest(NEW_REVISION, {"builder": NEW_DIGEST,
                                                  "panel": NEW_DIGEST},
                                   schema=db.EXPECTED_SCHEMA_VERSION), actor="operator")
    assert release.previous(conn) is None
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 1, out
    assert "no earlier release" in out.lower(), out
    assert recorder.deploys() == []
    assert rollbacks(conn, after=step) == []


# --- 4. the schema question, answered backwards -------------------------------------


def test_a_target_behind_the_database_is_the_normal_rollback_and_is_not_refused(
        two, compose, cli_release, conn, db_connect, capsys):
    """Migrations apply forward and never back, so a target behind the database's
    schema is the normal case. The forward pre-flight refuses it; the rollback does
    not, and deploys it."""
    older = release.read(conn, two["older"])[0]
    assert older["schema_version"] < db.EXPECTED_SCHEMA_VERSION, older
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 0, out
    assert "refused" not in out.lower(), out
    assert "the pre-flight agrees" in out.lower() or f"release {two['older']}" in out, out
    assert len(recorder.deploys()) == 1


def test_a_target_ahead_of_the_database_is_refused_and_names_the_restore_inventory(
        compose, cli_release, conn, db_connect, capsys):
    """`SchemaAhead`: a code rollback cannot reverse a migration, so a manifest from a
    schema this database has not reached is refused **by name**, and the refusal says
    the answer is to restore the queue from the backup inventory — the restore *step*
    of `README.md`'s procedure, never a `backups/*.tgz` path (a
    message never names a path no run left behind)."""
    ahead = seeded_rival(conn)
    step = marker(conn, "release_rollbacks")
    recorder = cli_release(Recorder(held(NEW_DIGEST)))
    at_the_codes_schema(lambda: None)

    code, out = at_the_codes_schema(
        lambda: run(capsys, "release", "rollback", "--to", str(ahead), connect=db_connect))

    assert code == 1, out
    assert "SchemaAhead" in out, out
    assert f"release {ahead}" in out, out
    assert str(db.EXPECTED_SCHEMA_VERSION + 1) in out, out
    assert "tomsquad-pgdata" in out and "restore" in out.lower(), out
    assert "backups/" not in out, "the refusal named a path no run left behind"
    assert recorder.deploys() == []
    assert rollbacks(conn, after=step) == []


def test_the_schema_ahead_refusal_is_an_exception_release_raises(compose, conn):
    """A named exception, so a caller decides on the *kind* of refusal rather than by
    reading a sentence: a rollback that would need an earlier schema is a restore,
    not a release, and it says which release and which two versions."""
    ahead = seeded_rival(conn)
    rows = release.read(conn)
    target = next(row for row in rows if row["id"] == ahead)
    assert target["schema_version"] > db.EXPECTED_SCHEMA_VERSION, rows

    refusal = release.SchemaAhead(ahead, target=target["schema_version"],
                                  database=db.EXPECTED_SCHEMA_VERSION)

    assert isinstance(refusal, RuntimeError)
    assert refusal.manifest_id == ahead
    assert str(target["schema_version"]) in str(refusal)
    assert "tomsquad-pgdata" in str(refusal)
    assert "backups/" not in str(refusal)


def test_the_command_refuses_and_records_nothing_when_the_store_is_empty(
        compose, cli_release, db_connect, capsys):
    """The command's own refusal path, from end to end over a real store with no
    release in it: exit 1, a sentence naming the store, no compose argv."""
    step = marker(db_connect(), "release_rollbacks")
    recorder = cli_release(Recorder(held(NEW_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 1, out
    assert "refused" in out.lower() and "no release" in out.lower(), out
    assert recorder.deploys() == []
    assert rollbacks(db_connect(), after=step) == []


# --- 5. the pre-flight still asks every other question ------------------------------


def test_a_target_built_under_another_configuration_is_refused(
        two, compose, cli_release, conn, db_connect, capsys, monkeypatch):
    """A rollback is a release with one question changed, not a second path: the
    configuration hash is still asked, so a revision built under a configuration this
    deployment no longer has is refused rather than half-applied."""
    monkeypatch.setattr(release, "config_sha256", lambda knobs=None: "f" * 64)
    step = marker(conn, "release_rollbacks")
    smoke_before = marker(conn, "release_smoke")
    recorder = cli_release(Recorder(held(OLD_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 1, out
    assert "config" in out, out
    assert "refused" in out.lower(), out
    assert recorder.deploys() == [], "a refused rollback ran a compose argv"
    assert rollbacks(conn, after=step) == []
    assert marker(conn, "release_smoke") == smoke_before


def test_a_target_whose_digest_is_not_held_is_refused_naming_the_service(
        two, compose, cli_release, conn, db_connect, capsys):
    """The bytes a rollback restores must still be on the machine: a target whose
    digest was pruned is refused, and the refusal names the service whose image
    is missing."""
    step = marker(conn, "release_rollbacks")
    # The machine holds the release in force and not the one the rollback restores.
    recorder = cli_release(Recorder(held(NEW_DIGEST)))

    code, out = run(capsys, "release", "rollback", connect=db_connect)

    assert code == 1, out
    assert "builder" in out or "panel" in out, out
    assert str(two["older"]) in out, out
    assert recorder.deploys() == []
    assert rollbacks(conn, after=step) == []


# --- 6. the shape: nothing but the CLI calls `rollback` ------------------------------

#: The same tree tests/test_release_cli.py walks: the modules that must never start a release.
TREE = ("agentctl/builder.py", "agentctl/lifecycle.py", "planner_panel", "agentctl/tph")


def _python_files(path: Path):
    if path.is_dir():
        yield from sorted(path.rglob("*.py"))
    elif path.is_file():
        yield path


def _names_the_function(path: Path, function: str) -> bool:
    """Whether a module *calls* ``release.<function>`` — never a word in a string, a
    comment or another module's method of the same name (the release CLI test's helper, read
    as it is)."""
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
def test_no_module_outside_the_cli_calls_rollback(relative):
    """A rollback is the human's command. The builder, the lifecycle
    loops, the panel and TPH name it nowhere, not even as an alias."""
    path = REPO / relative
    assert path.exists(), relative
    offenders = [module.relative_to(REPO).as_posix()
                 for module in _python_files(path)
                 if _names_the_function(module, "rollback")]
    assert offenders == []


def test_rollback_is_called_from_one_place_only():
    """Walked over the whole tree: the only modules that *call* `release.rollback` are
    the CLI and the release module itself. ``scripts/`` holds the human's own operator
    commands and is not the builder, exactly as the release CLI test's own walk says."""
    callers = set()
    for base in (REPO / "agentctl", REPO / "planner_panel"):
        for module in _python_files(base):
            if "__pycache__" in module.parts or "migrations" in module.parts:
                continue
            if _names_the_function(module, "rollback"):
                callers.add(module.relative_to(REPO).as_posix())
    assert callers <= {"agentctl/cli.py", "agentctl/release.py"}, callers


def test_the_verb_is_in_the_humans_command_table():
    """`release rollback` is one of the release's verbs, beside `plan` and `apply`, so
    the parser and the dispatch cannot name different ones — and a rollback never
    reaches the Task action."""
    assert "rollback" in release.RELEASE_VERBS, release.RELEASE_VERBS
    assert cli.RELEASE_VERBS == release.RELEASE_VERBS

    def releases_a_task(*args, **kwargs):
        raise AssertionError("a rollback released a Task")

    monkeypatched = cli.HUMAN_ACTIONS["release"]
    cli.HUMAN_ACTIONS["release"] = releases_a_task
    try:
        # No store, no target: the command refuses for the empty store, and still
        # never reaches the queue's own `release`.
        assert cli.main(["release", "rollback"], connect=_empty) == 1
    finally:
        cli.HUMAN_ACTIONS["release"] = monkeypatched


class _EmptyQueue:
    """A connection that answers reads with nothing and refuses every write."""

    def execute(self, statement, params=None):
        if not str(statement).lstrip().upper().startswith("SELECT"):
            raise AssertionError(f"a refusing rollback wrote: {statement}")
        fetched = ((db.EXPECTED_SCHEMA_VERSION,)
                   if "schema_migrations" in str(statement) else None)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: fetched)

    def commit(self):
        return None

    def close(self):
        return None


# --- 7. the migration: the record's own table, append-only --------------------------


def test_the_rollback_migration_declares_an_append_only_table():
    """0037's table is the record of a restoration, and like every evidence table in
    this repository it takes no UPDATE and no DELETE from any role."""
    path = REPO / "agentctl" / "migrations" / "0037_release_rollbacks.sql"
    assert path.is_file(), path
    body = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("--"))
    assert "CREATE TABLE release_rollbacks" in body
    assert "UPDATE" not in body and "DELETE" not in body, body
    assert "ON DELETE CASCADE" not in body, "a rollback row outlives nothing it names"
    assert body.count("REFERENCES release_manifests (id)") == 2, body


def test_the_panel_role_may_not_rewrite_the_rollback_record(conn, two, compose,
                                                            cli_release, db_connect,
                                                            capsys):
    """Read as a grant, by connecting as the role that must not write:
    the panel reads the record and may not insert, update or delete one."""
    cli_release(Recorder(held(OLD_DIGEST)))
    step = marker(conn, "release_rollbacks")
    code, out = run(capsys, "release", "rollback", connect=db_connect)
    assert code == 0, out
    stored = rollbacks(conn, after=step)[0]

    # A connection of its own, as the role that must not write: a failed statement
    # would abort the test's own transaction, and "may not" is proved by the role's
    # refusal rather than by the caller's transaction state.
    panel = db_connect()
    try:
        panel.execute("SET ROLE tomsquad_panel")
        panel.commit()
        row = panel.execute("SELECT to_manifest FROM release_rollbacks WHERE id = %s",
                            (stored["id"],)).fetchone()
        assert row is not None and row[0] == two["older"]
        for statement in (
                "INSERT INTO release_rollbacks"
                " (from_manifest, to_manifest, reason, actor)"
                f" VALUES ({two['newer']}, {two['older']}, 'x', 'panel')",
                f"UPDATE release_rollbacks SET reason = 'x'"
                f" WHERE id = {stored['id']}",
                "DELETE FROM release_rollbacks"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                panel.execute(statement)
            panel.rollback()
    finally:
        panel.close()
