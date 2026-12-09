"""agentctl/release.py — the release manifest and its pre-flight.

A deployment that starts without a record answers no question. `docker compose up -d`
starts whatever images are on disk; a service that meets a schema it does not expect
refuses at its first write, which is honest and too late to be a release. So a release
begins with a **manifest** — the git revision, every service's image digest, the schema
version the code expects and one hash of the configuration it was built against — and a
**pre-flight** that refuses to proceed when any of those disagrees with the deployment.

Four rules this module keeps, each of them somebody else's:

- **The facts are read, never typed**. The services come from the compose file
  and the configuration hash from ``agentctl.config``'s own resolution; nothing in this
  module holds a port, a service name, a version or an image tag of its own.
- **The pre-flight changes nothing**. It reads facts the caller hands it — the
  database's schema version, the configuration's hash, the images present — and returns
  a list of refusals. It opens no connection, no socket and no daemon of its own, which
  is what makes every refusal a case a test can drive on its own.
- **Every disagreement is named at once.** One refusal per fact, so an operator fixes
  them in one pass rather than one restart per discovery; the plan tools' one-refusal
  convention is the same rule.
- **The row is evidence, so it is append-only.** ``record`` inserts and never updates;
  the migration grants the panel a SELECT and no write at all.

The manifest is written by the release and never by a model. No model reaches this
module: it is not on any profile's tool list, and the queue's roles have no path here.

There are two verbs, and the only authority either has is the human's:

- **``plan(deps)``** computes the manifest, runs the pre-flight and says what would
  change. It writes nothing — no row, no file, no compose argv — and it opens no
  connection unless it was handed one, because it only *reads* the last release.
- **``apply(deps, manifest)``** re-runs the pre-flight against the facts *now* (a
  manifest planned hours ago and stale since is refused, never trusted), records
  exactly one row, brings the stack up with Compose's own ``up -d`` on exactly the
  manifest's images, and asks for the smoke run.

The deploy is Compose's own command, so no second deployment path exists,
and nothing calls ``apply`` but ``agentctl/cli.py`` — no trigger, no hook,
no loop, no route. ``Deps`` is the seam that makes both verbs testable: every
fact a release touches — the connection, the compose runner, the image inspector, the
revision, the clock — is something a test hands in, and its defaults are the real
ones. So a test drives a whole release with no daemon, no compose and no network.

The smoke run follows, and with it the one answer to "is this release
deployed?" that ``up -d`` cannot give:

- **``smoke(deps, manifest)``** files an ordinary code Task from the committed intent
  ``config/release/smoke-task.yaml`` in the smoke project (``config/projects/smoke.yaml``
  — one loop, concurrency 1), through the panel's own door
  ``tomsquad_file_smoke_task`` (0038), and appends the ``progressing`` row naming it.
  **It does not release the Task.** Release is the human's function,
  and this module calls no release function at all — the SQL behind the human's
  release is not in this file, and ``agentctl/cli.py`` reaches it only through its
  ``HUMAN_ACTIONS`` table.
- **The consequence is real, and it is stated rather than hidden.** An unattended
  release — one with nobody to press release — stays ``progressing`` for ever, and
  ``await_smoke`` reads ``timeout`` when its deadline passes. That is not a defect of
  this module: a release whose smoke only the human can start is a release whose
  *deployed* answer is the human's to give as well.
- **``await_smoke(conn, task_id, *, deadline=…, timeout=…)``** polls the queue —
  nothing observes a Task *arriving* at ``reviewing``, because the reconciler only
  settles one *leaving* it — and answers ``reviewing``, ``failed`` or ``timeout``. The
  release is ``deployed`` only once its Task is ``reviewing`` with its one open pull
  request; ``degraded`` when the Task failed, and the row names the gate.
- **``smoke_state(conn, manifest_id)``** reads the last appending row for a manifest
  and returns it, or ``None`` for a manifest no smoke has touched — which is the
  ``not smoked`` that the panel shows, not a state stored anywhere.
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from . import config, db, debuglog, queue, stages

COMPONENT = "release"

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"

#: The services a manifest does not cover, and why each is out.
#:
#: - ``app-deps`` and ``browser`` are the **gate's own** — built and started only by
#:   ``--browser`` — so a release has no bytes of theirs to answer for (the one
#:   compose project).
#: - ``check`` is the gate itself: it builds the application image and runs the suite,
#:   and it is never part of a deployment.
#: - ``searxng`` declares no ``image:`` at all: the Dockerfile builds it in place from
#:   this tree, so it has a digest only after the build and the manifest names the
#:   images a deployment *pulls or tags*, which the compose file is the source of.
NOT_RELEASED = frozenset({"app-deps", "browser", "check", "searxng"})

#: The four keys, and nothing else: a manifest that could carry a fifth would let a
#: release be described by something no pre-flight checks.
KEYS = ("revision", "schema_version", "config_sha256", "images")

_REVISION = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

#: The schema version this code expects. It is ``db``'s constant under a name this
#: module reads, so the two cannot drift (one rule, one place).
EXPECTED = db.EXPECTED_SCHEMA_VERSION


#: The two questions a pre-flight can ask about a manifest's schema. A
#: **forward** release requires the manifest's schema to be the database's exactly;
#: a **rollback** requires only that it is not ahead of it. Named rather than
#: spelled as a boolean, because "which release is this" is the fact the
#: command is answering.
FORWARD = "forward"
BACKWARD = "backward"
MODES = (FORWARD, BACKWARD)


class ReleaseError(ValueError):
    """A manifest that cannot be formed at all — a malformed revision or digest."""


# --- the facts a manifest is made of -----------------------------------------------


def services(path: Path = COMPOSE_PATH) -> list[str]:
    """Every service the compose file declares that a release covers.

    Read from the file rather than listed here: a service added to the stack
    is covered by the next release without a second list to keep, and a service
    removed from it stops being asked for a digest.
    """
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    declared = (data or {}).get("services") or {}
    return sorted(name for name in declared if name not in NOT_RELEASED)


def config_sha256(knobs: dict | None = None) -> str:
    """One sha256 of the configuration this code resolves.

    The canonical form is the sorted ``name=value`` pairs joined with newlines: key
    order cannot change the hash, a different value does, and the value never leaves
    this function — a hash cannot be read back into a secret. ``knobs`` is the
    caller's own mapping; with none it is :func:`current_config`, which is the
    deployment's environment.
    """
    values = current_config() if knobs is None else {
        str(name): "" if value is None else str(value)
        for name, value in knobs.items()}
    lines = [f"{name}={values[name]}" for name in sorted(values)]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def current_config() -> dict:
    """The configuration values a release is built against, as they resolve now.

    Every knob ``agentctl.config`` resolves, read through its own functions, so a
    value that changed under a new name is caught here. A knob this
    deployment leaves unset reads as the documented default, which is what the
    running service would use too.
    """
    knobs: dict = {}
    for name in ("POSTGRES_USER", "POSTGRES_DB", "POSTGRES_HOST"):
        knobs[name] = config.optional(name, "")
    for settings in (config.worker_model(), config.engine(), config.forgejo()):
        for key, value in vars(settings).items():
            if key.startswith("_"):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                knobs[f"{type(settings).__name__}.{key}"] = value
    return knobs


def addresses() -> dict[str, str]:
    """The content address of every image this deployment builds.

    The manifest keys its images by these, so a release records *which source* it
    ran rather than which fixed tag happened to be on disk. Read from
    :mod:`agentctl.images`, which is the one place an address is computed.
    """
    from . import images

    return images.addresses()


def image_digests(path: Path = COMPOSE_PATH, *, inspect=None,
                  run=None, declared: dict | None = None) -> dict[str, str]:
    """Each covered service's image, resolved to the digest present locally.

    ``inspect`` is the runner (``subprocess.run`` by default) so a test can hand in
    its own answer: this is the one place a daemon is read, and the pre-flight never
    needs one. A service whose image is not present is left out, and the pre-flight
    then refuses it by name.

    ``run`` is a whole command line's runner, handed in once, so a release's
    ``plan`` and ``apply`` read the daemon through the same seam its deploy runs
    through. ``inspect`` stays, and when given it is the one that wins.

    The key carries the image's content address beside the service, so a
    manifest answers "which source" and not only "which digest is on disk".
    ``declared`` is the services as the caller already read them, so a
    release reads the compose file once and a test hands in its own mapping. It is
    read from ``path`` when it is not given, which is every other caller.
    """
    if declared is None:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        declared = (data or {}).get("services") or {}
    run = inspect if inspect is not None else (subprocess.run if run is None else run)
    found: dict[str, str] = {}
    for name in services(path):
        image = (declared.get(name) or {}).get("image")
        if not image:
            continue
        result = run(["docker", "image", "inspect", image, "--format", "{{.Id}}"],
                     capture_output=True, text=True)
        if getattr(result, "returncode", 1) != 0:
            continue
        digest = (result.stdout or "").strip()
        if _DIGEST.match(digest):
            found[name] = digest
    return found


def present_digests(*, inspect=None, run=None, declared: dict | None = None) -> set[str]:
    """The digests this machine holds, as the pre-flight's ``present`` set."""
    return set(image_digests(inspect=inspect, run=run, declared=declared).values())


# --- the manifest ------------------------------------------------------------------


def manifest(*, revision: str, images: dict, schema: int,
             config_sha: str) -> dict:
    """One manifest, validated into the four keys.

    Refuses, naming the field, a revision that is not a commit hash, a digest that is
    not a sha256, or a configuration hash of the wrong shape — so a manifest that
    reaches the database is one the pre-flight can reason about.
    """
    revision = str(revision or "")
    if not _REVISION.match(revision):
        raise ReleaseError(
            f"revision {revision!r} is not a commit hash — a manifest names bytes,"
            f" not a branch (40 lower-case hex characters)")
    if not isinstance(images, dict) or not images:
        raise ReleaseError("a manifest names at least one service's digest")
    for name, digest in images.items():
        if not isinstance(digest, str) or not _DIGEST.match(digest):
            raise ReleaseError(
                f"{name}: {digest!r} is not a sha256 digest — a manifest names"
                f" `sha256:<64 hex>`, never an image tag")
    config_sha = str(config_sha or "")
    if not _SHA256.match(config_sha):
        raise ReleaseError(
            f"config_sha256 {config_sha!r} is not a sha256 of the configuration")
    if not isinstance(schema, int) or schema <= 0:
        raise ReleaseError(f"schema_version {schema!r} is not a whole number above zero")
    return {"revision": revision, "schema_version": schema,
            "config_sha256": config_sha, "images": dict(images)}


# --- the pre-flight ----------------------------------------------------------------


def preflight(manifest: dict, *, schema: int, config_sha: str, images: dict,
              present, services=None, code_schema: int | None = None,
              mode: str = FORWARD) -> list[str]:
    """Every way this manifest disagrees with the deployment, named; [] to proceed.

    ``schema`` is the **database's** version, ``config_sha`` the hash of the
    configuration resolved now, ``present`` the digests held locally, and ``services``
    the names a manifest must cover (the keys of ``images`` by default; a release
    passes the compose file's own list). ``images`` is the compose file's
    service → image declaration: it is the default for ``services``, and a service
    the file declares is asked for by name even when the manifest leaves it out. ``code_schema`` is what
    this release's code expects (``EXPECTED`` by default): the database and the code
    can disagree even when the manifest matches one of them, and that is the failure
    caught at the first write.

    **``mode`` decides the one question a rollback must ask differently**.
    A forward release (``FORWARD``, the default, what ``plan`` and ``apply`` run)
    requires the manifest's schema to be the database's exactly: the images about to
    run must expect the schema they will meet. A **rollback** (``BACKWARD``)
    re-deploys images that ran against an *earlier* schema — the database applied its
    migrations forward and never moves back, so a target behind it is the normal case
    and the only rollback that can exist. So ``BACKWARD`` refuses a target whose
    schema is **ahead** of the database's (a manifest from a deployment this one has
    not caught up with) and accepts one behind it; the ``code_schema`` leg is not
    asked at all, because a rollback replaces the images, never the Python running
    this command. Every other leg — the configuration hash, the covered services,
    the digests held locally — is identical in both modes, which is what makes a
    rollback a *release* with one question changed rather than a second path.
    """
    if mode not in MODES:
        raise ReleaseError(f"mode {mode!r} is not one of {', '.join(MODES)}")
    refusals: list[str] = []
    expected = EXPECTED if code_schema is None else code_schema
    covered = list(services) if services is not None else sorted(images or {})
    named = manifest.get("images") or {}

    if mode == BACKWARD:
        if manifest.get("schema_version", 0) > schema:
            refusals.append(
                f"schema: the manifest names {manifest.get('schema_version')!r} and"
                f" this database is at {schema} — a rollback may restore a release"
                f" behind it, never one ahead of it")
    else:
        if manifest.get("schema_version") != schema:
            refusals.append(
                f"schema: the manifest names {manifest.get('schema_version')!r} and the"
                f" database is at {schema}")
        if schema != expected:
            refusals.append(
                f"schema: the database is at {schema} and this release's code expects"
                f" {expected} — a service would fail at its first write")
    if manifest.get("config_sha256") != config_sha:
        refusals.append(
            "config: the manifest was built against another configuration — its"
            " hash is not the one resolved now")

    held = set(present or ())
    for name in covered:
        if name not in named:
            refusals.append(
                f"images: {name!r} is a service this deployment starts and the"
                f" manifest names no digest for it")
            continue
        if named[name] not in held:
            refusals.append(
                f"images: {name!r} names {named[name]} and this machine does not"
                f" hold it")
    # The verdict and every reason it gives, in one event: a release that
    # refused is the thing an operator comes back to, and a silent refusal is the
    # failure this module exists to prevent one level up.
    debuglog.emit(COMPONENT, "release.preflight", revision=manifest.get("revision"),
                  refusals=len(refusals), **({"reasons": refusals} if refusals else {}))
    return refusals


# --- the record --------------------------------------------------------------------


def record(conn, document: dict, *, actor: str) -> int:
    """Store one manifest and return its id. Insert only — the row is evidence.

    The document is validated through :func:`manifest` first, so a row the database
    holds is one the pre-flight can reason about; the migration's own constraints are
    the second lock.
    """
    checked = manifest(
        revision=document.get("revision"), images=document.get("images"),
        schema=document.get("schema_version"),
        config_sha=document.get("config_sha256"))
    row = conn.execute(
        "INSERT INTO release_manifests"
        " (revision, schema_version, config_sha256, images, created_by)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (checked["revision"], checked["schema_version"],
         checked["config_sha256"], json.dumps(checked["images"]), actor),
    ).fetchone()
    conn.commit()
    debuglog.emit(COMPONENT, "release.recorded", manifest=row[0],
                  revision=checked["revision"], image_count=len(checked["images"]))
    return row[0]


def read(conn, manifest_id: int | None = None) -> list[dict]:
    """The manifests, newest first, or the one named — read-only.

    The columns are read **by name** and not by position: a later change may add
    its own column to this table (`smoke`, the restored and moved-from ids),
    and a ``SELECT`` whose order this function assumes would read the new
    column into an old key the day one lands. Reading ``row_factory``'s tuples as a
    ``dict`` means the fetch carries no order to be wrong about.
    """
    columns = ("id", "revision", "schema_version", "config_sha256", "images",
               "created_by", "created_at")
    statement = f"SELECT {', '.join(columns)} FROM release_manifests"
    if manifest_id is None:
        rows = conn.execute(
            statement + " ORDER BY created_at DESC, id DESC").fetchall()
    else:
        rows = conn.execute(statement + " WHERE id = %s", (manifest_id,)).fetchall()
    conn.commit()
    return [dict(zip(columns, row)) for row in rows]


# --- the rollback's own record -----------------------------------------------------

#: The sentence a rollback records for the smoke run it does not make. One
#: string, read by the row the rollback writes and by the text it prints, so the
#: record and what a person is told cannot drift into two explanations.
SMOKE_SKIPPED = "skipped: restoring a release that passed one"

#: Why a rollback was refused for being ahead of the database, in the words the
#: refusal gives a person. A code rollback cannot reverse a
#: migration, so the answer is not another release: it is the restore *step* of
#: `README.md`'s procedure — the queue's own store put back from the backup, the
#: step README names by the volume it restores — and never a `backups/*.tgz` path,
#: because it must not name a path a run did not leave behind.
RESTORE_STEP = "tomsquad-pgdata"
RESTORE_ANSWER = (
    "a code rollback cannot reverse a migration: restore the queue from the backup"
    " inventory — step 2 of README.md's restoring procedure, which puts"
    f" {RESTORE_STEP} back — and release the target from there"
)

_ROLLBACK_COLUMNS = ("id", "from_manifest", "to_manifest", "reason", "actor", "at")


def _write_evidence(conn, *, from_manifest: int, to_manifest: int, reason: str,
                    actor: str) -> int:
    """The one transaction a rollback's evidence is: its step and its smoke fact.

    Two insert-only rows, written together or not at all — a restoration recorded
    without the smoke fact would read as a release that is still to be smoked, and a
    smoke fact without its step would name a restoration nothing asked for. Both are
    appends: nothing here updates or deletes.

    Returns the id of the step, read back in the same transaction.
    """
    step = conn.execute(
        "INSERT INTO release_rollbacks"
        " (from_manifest, to_manifest, reason, actor) VALUES (%s, %s, %s, %s)"
        " RETURNING id",
        (from_manifest, to_manifest, reason, actor)).fetchone()[0]
    conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, task_id, reason, actor)"
        " VALUES (%s, 'skipped', NULL, %s, %s)",
        (to_manifest, reason, actor))
    conn.commit()
    return step


def rollbacks(conn, manifest_id: int | None = None) -> list[dict]:
    """The restorations, oldest first, or every one that names ``manifest_id``.

    Read forward from the last id and by name, as :func:`read` is: 0037's store is
    insert-only, so the order is the sequence and no later column can shift a key.
    """
    statement = f"SELECT {', '.join(_ROLLBACK_COLUMNS)} FROM release_rollbacks"
    if manifest_id is None:
        rows = conn.execute(statement + " ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            statement + " WHERE from_manifest = %s OR to_manifest = %s ORDER BY id",
            (manifest_id, manifest_id)).fetchall()
    conn.commit()
    return [dict(zip(_ROLLBACK_COLUMNS, row)) for row in rows]


def previous(conn) -> dict | None:
    """The newest manifest **before** the one in force, or ``None``.

    The manifest in force is the newest recorded release (:func:`read`'s first row);
    "the previous release" is the one the release before it recorded, which is what
    a rollback with no target restores. With fewer than two rows there is
    nothing before anything, and this is ``None`` rather than a guess.
    """
    written = read(conn)
    return written[1] if len(written) > 1 else None


# --- the human's two verbs ---------------------------------------------------------


@dataclass(frozen=True)
class Deps:
    """Every fact a release touches, as one seam.

    `plan` and `apply` read and do nothing else: each of these is a hand-in point, and
    its default is the real thing, so production hands in nothing and a test hands in
    everything. There is no daemon, no compose, no network and no clock in a test run.

    - ``connect()`` — a connection as the panel's role: the CLI's own factory. `plan`
      opens one only when it was handed one (it reads the last release and writes
      nothing); `apply` always does, because it records its row.
    - ``run(argv, capture_output=..., text=...)`` — the runner every command line goes
      through: the image reads, the deploy and the dry run. ``inspect=`` is the
      same convention narrowed to one command, and it still wins where it is given.
    - ``revision()`` — the commit this release deploys, read from the tree the command
      runs in. A manifest names bytes, so this is a commit hash and never a branch.
    - ``clock()`` — seconds, as a number; used for nothing but the events' ordering.
    - ``compose_path`` — the compose file the manifest's services and images come from.
    - ``owns`` — whether the connections `connect` returns are this module's to
      close. ``True`` for the real seam (it opens and closes its own); ``False``
      (the default) when a caller hands its own in — a test's, or the CLI's — and
      closes it itself. A planned or applied release never closes a connection it
      was lent.
    """

    connect: Callable[[], Any]
    run: Callable[..., Any]
    revision: Callable[[], str]
    clock: Callable[[], float]
    compose_path: Path = COMPOSE_PATH
    owns: bool = False


#: The verbs the human's command has: `release plan` and `release apply`,
#: `release status` and `release rollback`. The CLI reads this list to
#: tell a release of the stack from its Task action of the same name, so the parser and
#: the dispatch in `agentctl/cli.py` cannot name different verbs.
RELEASE_VERBS = ("plan", "apply", "status", "rollback")

#: The smoke's own project and Task. ``SMOKE_PROJECT`` is the slug of the
#: committed ``config/projects/smoke.yaml`` — the queue's name for it, checked against
#: that file by ``tests/test_release_smoke.py``; ``SMOKE_TASK`` is the name a release
#: prints for the Task it files, whose title comes from the committed intent.
SMOKE_PROJECT = "release-smoke"
SMOKE_TASK = "release-smoke"

#: The committed intent a release files, byte for byte. It carries exactly the
#: arguments ``create_task`` accepts for one code Task and never a ``stages`` mapping:
#: the Stages are built from its paths and its size by ``stages.plan_from_intent``, the
#: same function a Planner's Task goes through.
SMOKE_INTENT = REPO_ROOT / "config" / "release" / "smoke-task.yaml"

#: How a wait for the smoke can end, and the row each outcome appends. The
#: three words are the answers ``await_smoke`` gives; the states are four of 0038's
#: five. ``not smoked`` — the fifth — is the absence of a row and is never written.
REVIEWING = "reviewing"
FAILED = "failed"
TIMEOUT = "timeout"
OUTCOMES = (REVIEWING, FAILED, TIMEOUT)
STATE_OF = {REVIEWING: "deployed", FAILED: "degraded", TIMEOUT: "timeout"}

#: What a manifest with no smoke row reads on a surface: not a sixth
#: state, and never stored — an absence is the absence of a row.
NOT_SMOKED = "not smoked"

#: A Task's states as far as a smoke cares. ``reviewing`` is the success the
#: release waits for; every other ending is a failure of the smoke; and the four in
#: ``SMOKE_RUNNING`` are the ones a smoke project cannot have two of at once.
FINISHED = frozenset({"done", "cancelled"})
SMOKE_RUNNING = ("parked", "queued", "claimed", "building")

#: How often ``await_smoke`` reads the queue again, and how long a release waits when
#: its caller names no deadline. The default is generous because a smoke is a real Task
#: through real gates; a caller with a clock to keep passes its own.
SMOKE_POLL_S = 2.0
SMOKE_TIMEOUT_S = 1800.0

#: The words a release prints when it has started the stack. A sentence and not a
#: state: `deployed` is the smoke state's word, and a second name for it here would be drift.
SMOKE_FOLLOWS = "the smoke run follows — a release is deployed only once it passes"

#: The command every deploy goes through: the compose file named by its **full
#: path**, so the argv resolves from any working directory and a `compose.yaml`
#: beside it cannot win silently; and `up -d`, because that is the deploy this
#: record names.
COMPOSE_ARGS = ("docker", "compose", "-f", str(COMPOSE_PATH))


class ReleaseRefused(RuntimeError):
    """A release the pre-flight refused. It carries every disagreement it found."""

    def __init__(self, refusals):
        self.refusals = list(refusals)
        super().__init__("\n".join(self.refusals))


@dataclass(frozen=True)
class ServiceChange:
    """One service's line: the digest it would run and the one it runs now.

    ``previous_digest`` is ``None`` when the newest recorded release does not name
    the service — a first release, or a service the stack has grown since.
    """

    service: str
    digest: str
    previous_digest: str | None

    @property
    def changes(self) -> bool:
        """Whether this service's image would change."""
        return self.previous_digest != self.digest

    def line(self) -> str:
        """One line for a person: the service, whether it changes, and what to."""
        if self.previous_digest is None:
            return f"{self.service} change: {self.digest} (not in the last release)"
        if self.changes:
            return f"{self.service} change: {self.previous_digest} -> {self.digest}"
        return f"{self.service} unchanged: {self.digest}"


@dataclass(frozen=True)
class Plan:
    """What a release would do and what it would not. Producing one has no effect.

    - ``manifest`` — the four keys of :data:`KEYS`, the document ``apply`` takes and
      ``record`` stores.
    - ``services`` — one :class:`ServiceChange` per service, the manifest's order.
    - ``previous`` — the newest recorded release the diff is against, or ``None``.
    - ``refusals`` — :func:`preflight`'s verdict: ``[]`` to proceed.
    - ``lines`` — the human-readable diff; the CLI prints it unchanged, so what a
      person reads is what the plan decided.
    """

    manifest: dict
    services: list
    previous: dict | None
    refusals: list
    lines: list

    @property
    def allowed(self) -> bool:
        """Whether the pre-flight lets this release proceed."""
        return not self.refusals

    def text(self) -> str:
        """The plan as one block of text, ending in a newline."""
        return "\n".join(self.lines) + "\n"


@dataclass(frozen=True)
class Applied:
    """What :func:`apply` did — named keys, deliberately, so it can grow.

    The smoke state is part of what a release reports, and so are the two manifest
    ids a rollback names; a key added to these is not a breaking change to a caller
    that reads one key by name, and a tuple's positions would be.

    - ``manifest_id`` — the one row recorded, or ``None`` when refused.
    - ``manifest`` — the manifest the pre-flight agreed with.
    - ``argv`` — the one ``docker compose up -d`` command line run, or ``None``.
    - ``deployed`` — whether that command line ran and returned a zero exit.
    - ``exit`` — the deploy's exit code, or ``None`` when no deploy ran.
    - ``output`` — what the deploy printed, as it printed it.
    - ``smoke`` — the smoke request made: ``{asked, project, task, manifest,
      filed, state, refusals}`` — the Task the release **filed** and the state it is
      in, or ``filed: None`` with the filing door's refusals. ``None`` when no deploy
      ran, because nothing is then standing for a smoke to prove.
    - ``refusals`` — :func:`preflight`'s verdict, ``[]`` on anything else.
    """

    manifest_id: int | None
    manifest: dict
    argv: list | None
    deployed: bool
    exit: int | None
    output: str
    smoke: dict | None
    refusals: list

    def text(self) -> str:
        """What happened, as a person reads it in a terminal."""
        if self.refusals:
            lines = ["refused: the pre-flight named each disagreement, and nothing"
                     " was recorded and nothing was started"]
            lines.extend(f"  {refusal}" for refusal in self.refusals)
            return "\n".join(lines) + "\n"
        lines = [f"recorded release {self.manifest_id} (revision"
                 f" {self.manifest.get('revision')})",
                 f"compose: {' '.join(self.argv or ())}"]
        if not self.deployed:
            lines.append(f"the deploy failed (exit {self.exit})")
            if self.output:
                lines.extend(f"  {part}" for part in self.output.splitlines())
            return "\n".join(lines) + "\n"
        lines.append(f"started; {SMOKE_FOLLOWS}")
        lines.extend(_smoke_lines(self.smoke))
        return "\n".join(lines) + "\n"


def deployed_revision(run=None) -> str:
    """The commit this tree is at, as the full hash a manifest names.

    Read with the same runner the rest of a release uses, so a test needs no git
    either. ``RELEASE_REVISION`` is the human's own answer for a directory that is
    not a checkout — the release runs in the `cli` service, which mounts `config/`
    and no `.git` — and it is validated by :func:`manifest` like
    any other value, so a branch name is refused by name there.
    """
    given = (os.environ.get("RELEASE_REVISION") or "").strip()
    if given:
        return given
    runner = subprocess.run if run is None else run
    result = runner(
        ["git", "-c", "safe.directory=*", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True, text=True)
    if getattr(result, "returncode", 1) != 0:
        raise ReleaseError(
            "the revision cannot be read: set RELEASE_REVISION to the commit this"
            " deployment runs — the cli service mounts no .git, so it has no"
            " checkout to read one from")
    return (result.stdout or "").strip()


def default_deps() -> Deps:
    """The real seam: the panel's connection, ``subprocess.run``, git and the clock."""
    return Deps(
        connect=_panel_connection,
        run=subprocess.run,
        revision=lambda: deployed_revision(),
        clock=time.monotonic,
        owns=True,
    )


def _panel_connection():
    """A connection as the panel's role — the human's services' role.

    Imported here and not at module level: `agentctl.cli` imports this module, and a
    module-level import back would be a cycle. The role is the CLI's own and is not
    widened by a release: a plan only selects, and an apply inserts one row the
    migration lets no panel session write (the CLI records as the
    owner's connection here, exactly as `agentctl merge` reads with the panel's).
    """
    from . import cli

    return cli._db_connection()


def _with_connection(deps: Deps, work):
    """Run ``work(conn)`` over ``deps.connect()``, closing what was opened.

    A connection the caller handed in — a test's, or `conn` in the suite — is left
    open, because its owner closes it; one `deps.connect` opened is closed here.
    """
    conn = deps.connect()
    try:
        return work(conn)
    finally:
        if deps.owns:
            close = getattr(conn, "close", None)
            if close is not None:
                close()


def _declared(deps: Deps) -> dict:
    """The compose file's services, as it declares them."""
    data = yaml.safe_load(Path(deps.compose_path).read_text(encoding="utf-8"))
    return (data or {}).get("services") or {}


def _facts(deps: Deps) -> dict:
    """The facts the pre-flight needs, read now, through the seam.

    ``images`` is the compose file's own declaration of each covered service: the
    pre-flight asks that every one of them is named by the manifest and held here,
    and a service built from this tree without an ``image:`` (``searxng``) is not in
    :func:`services` at all, so it is asked for nowhere.
    """
    declared = _declared(deps)
    covered = services(deps.compose_path)
    return {
        "schema": _schema_now(deps),
        "config_sha": config_sha256(),
        "images": {name: (declared.get(name) or {}).get("image") for name in covered},
        "present": present_digests(run=deps.run, declared=declared),
        "services": covered,
    }


def _schema_now(deps: Deps) -> int:
    """The database's schema version, read over the seam — ``EXPECTED`` with none.

    A `Deps` whose `connect` is ``None`` is a plan that was given no connection: it
    then has no database to contradict and the pre-flight's own schema rule still
    holds the manifest against the code.
    """
    if deps.connect is None:
        return EXPECTED
    return _with_connection(deps, lambda conn: db.schema_version(conn) or EXPECTED)


def _latest(deps: Deps) -> dict | None:
    """The newest recorded release, or ``None`` — what the diff is against."""
    if deps.connect is None:
        return None
    written = _with_connection(deps, read)
    return written[0] if written else None


def _plan_lines(planned: dict, changes: list, previous: dict | None,
                refusals: list) -> list:
    """The diff a person reads: what this release is built from, then each service."""
    against = (f"release {previous['id']}" if previous else "no earlier release")
    lines = [f"release, against {against}:"]
    lines.extend(f"  {change.line()}" for change in changes)
    lines.append(f"  revision {planned['revision']}")
    lines.append(f"  schema version {planned['schema_version']}")
    lines.append(f"  config {planned['config_sha256']}")
    if refusals:
        lines.append("refused: the pre-flight named every disagreement:")
        lines.extend(f"  {refusal}" for refusal in refusals)
    else:
        lines.append("the pre-flight agrees with the deployment")
    return lines


def plan(deps: Deps) -> Plan:
    """Compute the manifest, run the pre-flight and say what would change.

    **It writes nothing**: no row (nothing calls :func:`record`), no file, no compose
    argv. The only commands it issues are the image reads the manifest is made of,
    and it opens a connection only when `Deps.connect` was handed in — to read the
    newest recorded release, which is what the diff is against.

    A service whose image is not held is left out of the manifest, and the pre-flight
    names it — the plan never invents a digest to fill the gap.
    """
    covered = services(deps.compose_path)
    digests = image_digests(deps.compose_path, run=deps.run, declared=_declared(deps))
    images = {name: digests[name] for name in covered if name in digests}
    facts = _facts(deps)
    planned = manifest(revision=deps.revision(), images=images, schema=facts["schema"],
                       config_sha=facts["config_sha"])
    refused = preflight(planned, schema=facts["schema"], config_sha=facts["config_sha"],
                        images=facts["images"], present=facts["present"],
                        services=facts["services"], code_schema=EXPECTED)
    previous = _latest(deps)
    before = (previous or {}).get("images") or {}
    changes = [ServiceChange(service=name, digest=digest,
                             previous_digest=before.get(name))
               for name, digest in planned["images"].items()]
    lines = _plan_lines(planned, changes, previous, refused)
    debuglog.emit(COMPONENT, "release.planned", revision=planned["revision"],
                  services=len(changes), changed=sum(1 for c in changes if c.changes),
                  against=(previous or {}).get("id"), refusals=len(refused))
    return Plan(manifest=planned, services=changes, previous=previous,
                refusals=refused, lines=lines)


def pinned_override(planned: dict) -> str:
    """The override document an apply reads into Compose on standard input.

    Compose merges a later ``-f`` over the deployment file, and ``-f -`` reads it
    from stdin. Each covered service's ``image`` is the digest the manifest
    recorded, so the deploy cannot resolve a tag that was rebuilt between the
    pre-flight and the command — and the pins are not a file on disk, so a
    failure message never names a path that no longer exists.
    """
    services = {name: {"image": digest}
                for name, digest in sorted(planned["images"].items())}
    return ("# Generated from the release manifest: every service's image is the\n"
            "# digest it recorded, and no tag is resolved at deploy time.\n"
            + yaml.safe_dump({"services": services}, sort_keys=True))


def deploy_argv(planned: dict) -> list:
    """The one command line an apply runs: Compose's own ``up -d``, images pinned.

    ``-f -`` is the override :func:`pinned_override` writes to this command's
    standard input, merged over the deployment file; every covered service's
    image is then the digest the manifest recorded. One ``docker compose up -d``,
    no second deployment path.
    """
    return list(COMPOSE_ARGS) + ["-f", "-", "up", "-d"]


def apply(deps: Deps, planned: dict, *, strict: bool = False) -> Applied:
    """Re-run the pre-flight, record one row, bring the stack up, ask for the smoke.

    **The pre-flight runs again here, against the facts now** — the manifest a plan
    computed may have gone stale (an image no longer held, the configuration changed,
    the database moved), and a stale manifest is refused: nothing is recorded and no
    compose argv runs. That is the difference between a plan and a release.

    Then exactly one row is written, then one deploy runs, and the smoke
    Task is **filed** (never released: that stays the human's) and named in
    ``smoke`` with the Task's id and its state. The record comes before the deploy
    because the row is evidence that a deploy was *asked for*, and a deploy that then
    fails is still a fact worth keeping.

    **`apply` does not wait for the smoke.** The command the human typed returns once
    it has filed the Task — the Task waits for a person's release, so waiting here
    would wait on a person. Whether the release is `deployed` is read later from the
    store: `await_smoke` settles it, `release status` shows it. A deploy that failed
    files no smoke, because there is nothing standing for one to prove.

    ``strict`` raises :class:`ReleaseRefused` instead of returning a refusal, for a
    caller that wants an exception; the CLI reads ``refusals``. Nothing outside
    ``agentctl/cli.py`` calls this.
    """
    facts = _facts(deps)
    refused = preflight(planned, schema=facts["schema"], config_sha=facts["config_sha"],
                        images=facts["images"], present=facts["present"],
                        services=facts["services"], code_schema=EXPECTED)
    if refused:
        debuglog.emit(COMPONENT, "release.refused", revision=planned.get("revision"),
                      refusals=len(refused), reasons=refused)
        if strict:
            raise ReleaseRefused(refused)
        return Applied(manifest_id=None, manifest=dict(planned), argv=None,
                       deployed=False, exit=None, output="", smoke=None,
                       refusals=refused)

    manifest_id = _with_connection(deps, lambda conn: record(conn, planned, actor="cli"))
    argv = deploy_argv(planned)
    result = deps.run(argv, input=pinned_override(planned),
                      capture_output=True, text=True)
    exit_code = getattr(result, "returncode", 1)
    output = ((getattr(result, "stdout", "") or "")
              + (getattr(result, "stderr", "") or "")).strip()
    debuglog.emit(COMPONENT, "release.applied", manifest=manifest_id,
                  revision=planned["revision"], images=len(planned["images"]),
                  exit=exit_code, smoke=SMOKE_TASK)
    if exit_code != 0:
        # Nothing is standing for a smoke to prove, so none is filed: the release
        # failed before it got as far as asking whether the stack works at all.
        debuglog.emit_blob(COMPONENT, "release.deploy_failed", "output.txt", output,
                           manifest=manifest_id)
        return Applied(manifest_id=manifest_id, manifest=dict(planned), argv=argv,
                       deployed=False, exit=exit_code, output=output, smoke=None,
                       refusals=[])

    # The deploy landed, so the release files its smoke — files it and does not
    # release it, and does not wait for it either: the Task the human must press
    # release on is the Task whose outcome decides `deployed`, and a command that blocked
    # on it would block on a person. A refused filing leaves the release recorded and
    # started, and says so in `smoke`, rather than reading as a failed release: the
    # containers are up and what is missing is the evidence that they work.
    try:
        task_id = smoke(deps, {"id": manifest_id, **planned})
    except ReleaseRefused as refused:
        request = {"asked": "smoke", "project": SMOKE_PROJECT, "task": SMOKE_TASK,
                   "manifest": manifest_id, "filed": None, "state": None,
                   "refusals": refused.refusals}
        debuglog.emit(COMPONENT, "release.smoke_refused", manifest=manifest_id,
                      reasons=refused.refusals)
    else:
        request = {"asked": "smoke", "project": SMOKE_PROJECT, "task": SMOKE_TASK,
                   "manifest": manifest_id, "filed": task_id,
                   "state": "progressing", "refusals": []}
    return Applied(manifest_id=manifest_id, manifest=dict(planned), argv=argv,
                   deployed=True, exit=exit_code, output=output, smoke=request,
                   refusals=[])


# --- the smoke run -------------------------------------------------------------------


def _smoke_intent() -> dict:
    """The committed intent, read and validated into what the filing door takes.

    The file is an *intent*: it carries exactly the keys ``create_task`` accepts and no
    ``stages`` mapping, and the Stages are built here by ``stages.plan_from_intent`` —
    the same function a Planner's Task goes through — so a smoke's plan is a validated
    one before the queue hears of it. A file that is not one the engine
    can run is a :class:`ReleaseError` naming the file, and ``smoke`` refuses.
    """
    document = yaml.safe_load(Path(SMOKE_INTENT).read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise ReleaseError(f"{SMOKE_INTENT.name} is a mapping of a Task's intent")
    if "stages" in document:
        raise ReleaseError(
            f"{SMOKE_INTENT.name} names a `stages` mapping — the smoke is an intent,"
            " and its Stages are built from its paths by the engine")
    try:
        plan, acceptance = stages.plan_from_intent(
            {key: document.get(key) for key in
             ("test_paths", "impl_paths", "size", "review", "profiles", "acceptance",
              "selector")},
            profiles_dir=REPO_ROOT / "profiles", project=document.get("project"))
    except stages.StagesError as error:
        raise ReleaseError(
            f"{SMOKE_INTENT.name}: the smoke's intent is not a plan the engine can"
            f" run — {error}") from None
    return {
        "project": str(document.get("project") or ""),
        "title": str(document.get("title") or ""),
        "body": stages.render_body(document.get("goal"), document.get("acceptance_criteria")),
        "acceptance": acceptance,
        "plan": plan,
    }


def _running_smoke(conn) -> dict | None:
    """The smoke Task the smoke project still has in flight, or ``None``.

    One smoke at a time: the project's own loop runs one Task
    (``concurrency_limit: 1``), so a release that filed a second while the first was
    still running would wait behind it without saying so. The refusal names it instead.
    """
    row = conn.execute(
        "SELECT t.id, t.state FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s AND t.state = ANY(%s) ORDER BY t.id DESC LIMIT 1",
        (SMOKE_PROJECT, list(SMOKE_RUNNING))).fetchone()
    conn.commit()
    return None if row is None else {"id": row[0], "state": row[1]}


def smoke_state(conn, manifest_id: int) -> dict | None:
    """The newest smoke row for a manifest, or ``None`` when it has none.

    Read forward from the last id: 0038's store is insert-only, so the newest row *is*
    the state and an older one is history. ``None`` is the fifth word — a manifest with
    no row reads ``not smoked`` on every surface, and no row is written to say it.
    """
    columns = ("id", "manifest_id", "state", "task_id", "reason", "actor", "at")
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM release_smoke"
        " WHERE manifest_id = %s ORDER BY id DESC LIMIT 1", (manifest_id,)).fetchone()
    conn.commit()
    return None if row is None else dict(zip(columns, row))


def _smoke_row(conn, *, manifest_id: int, state: str, task_id: int | None,
               reason: str, actor: str) -> int:
    """Append one smoke fact and commit it. Insert only — 0038 grants no UPDATE."""
    written = conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, task_id, reason, actor)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (manifest_id, state, task_id, reason, actor)).fetchone()[0]
    conn.commit()
    return written


def smoke(deps: Deps, manifest: dict) -> int:
    """File the smoke Task for one recorded release and return its id.

    ``manifest`` is the manifest a release recorded, as :func:`record` answered it (its
    ``id`` is what the smoke row names). In order:

    1. read and validate the committed intent (:data:`SMOKE_INTENT`);
    2. refuse **by name** when the smoke project is not in the queue — its file is only
       copied in by a ``bootstrap`` — or when a smoke is already running there; a
       refused smoke files nothing and appends no row;
    3. file the Task through the panel's own door, ``tomsquad_file_smoke_task``, and
       append the ``progressing`` row naming it.

    **It does not release the Task.** Release is the human's function
    and nothing in this module calls one: the Task stays ``parked`` until a person
    presses release. The consequence is stated rather than hidden — until that press
    the release is ``progressing``, and :func:`await_smoke` reads ``timeout``.

    Raises :class:`ReleaseRefused` with every refusal in ``refusals``.
    """
    manifest_id = manifest.get("id")
    if manifest_id is None:
        raise ReleaseRefused(["smoke: this release was not recorded — a smoke belongs"
                              " to a manifest, and there is none"])
    try:
        intent = _smoke_intent()
    except ReleaseError as error:
        raise ReleaseRefused([f"smoke: {error}"]) from None

    def file_it(conn) -> int:
        project = conn.execute(
            "SELECT id FROM projects WHERE slug = %s AND retired_at IS NULL",
            (SMOKE_PROJECT,)).fetchone()
        conn.commit()
        if project is None:
            raise ReleaseRefused([
                f"smoke: the queue has no project {SMOKE_PROJECT!r} — its file is"
                f" config/projects/smoke.yaml and a `bootstrap` press copies it in;"
                " nothing was filed"])
        running = _running_smoke(conn)
        if running is not None:
            raise ReleaseRefused([
                f"smoke: Task {running['id']} is still running in {SMOKE_PROJECT!r}"
                f" ({running['state']}) — one smoke at a time, so nothing was filed"
                f" for release {manifest_id}"])
        task_id = conn.execute(
            "SELECT tomsquad_file_smoke_task(%s, %s, %s, %s, %s::jsonb, %s)",
            (intent["project"], intent["title"], intent["body"], intent["acceptance"],
             json.dumps(intent["plan"]), "release")).fetchone()[0]
        _smoke_row(conn, manifest_id=manifest_id, state="progressing", task_id=task_id,
                   reason="", actor="release")
        return task_id

    task_id = _with_connection(deps, file_it)
    debuglog.emit(COMPONENT, "release.smoke_filed", manifest=manifest_id,
                  project=SMOKE_PROJECT, task=task_id, state="progressing")
    return task_id


def _outcome_of(row) -> str | None:
    """What one read of a Task means to a smoke, or ``None`` while it is still going."""
    if row is None:
        return FAILED
    state = row["state"]
    if state == REVIEWING:
        return REVIEWING
    if state == FAILED or state in FINISHED:
        return FAILED
    return None


def await_smoke(conn, task_id: int, *, manifest_id: int | None = None,
                deadline: float | None = None, timeout: float | None = None,
                interval: float = SMOKE_POLL_S) -> str:
    """Wait for one smoke Task to end; answer ``reviewing``, ``failed`` or ``timeout``.

    **It polls the queue, and nothing else.** No lifecycle loop observes a Task
    *arriving* at a state — the reconciler only settles one *leaving* ``reviewing`` — so
    the wait is one read of ``tasks`` every ``interval`` seconds until

    - the Task is ``reviewing`` — the release is ``deployed``;
    - the Task is ``failed``, ``cancelled`` or ``done`` and never reached ``reviewing``
      — it will never review, so the release is ``degraded``;
    - the Task the queue cannot answer for — a failure as well, never a deadline;
    - the deadline passes — ``timeout``, which is what an unattended release reads,
      because the release never released the Task.

    ``deadline`` is a ``time.monotonic()`` instant and ``timeout`` is seconds from now;
    with neither the wait is :data:`SMOKE_TIMEOUT_S`. The caller decides how long a
    smoke may take.

    **The answer is one of :data:`OUTCOMES`, and the row it means is appended here** —
    the release's own final write, so no caller can hold an outcome the store never
    heard of. ``manifest_id`` is the release the row belongs to; without it the wait
    answers and appends nothing (a caller reading a Task it did not file). The state
    is chosen through :data:`STATE_OF` and explained by :func:`smoke_reason`; a
    manifest that already reads the state it would write again is left alone, because
    the store is evidence and a second identical row is a second fact that did not
    happen.
    """
    if deadline is None:
        deadline = time.monotonic() + (SMOKE_TIMEOUT_S if timeout is None else timeout)
    while True:
        row = queue.task(conn, task_id)
        outcome = _outcome_of(row)
        if outcome is not None:
            debuglog.emit(COMPONENT, "release.smoke_seen", task=task_id,
                          outcome=outcome, state=None if row is None else row["state"])
            if manifest_id is not None:
                _settle(conn, manifest_id, task_id, outcome)
            return outcome
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            debuglog.emit(COMPONENT, "release.smoke_timeout", task=task_id,
                          state=row["state"])
            if manifest_id is not None:
                _settle(conn, manifest_id, task_id, TIMEOUT)
            return TIMEOUT
        time.sleep(min(interval, remaining))


def smoke_reason(conn, task_id: int, outcome: str) -> str:
    """The sentence the row carries for one outcome: the Task, and what it did.

    ``reviewing`` names the pull request the Task opened; ``failed`` quotes the queue's
    own ``failure_reason`` — the gate and its detail, which is the queue's record and not a
    second reading of it; ``timeout`` says what was still waiting, and why a release
    cannot finish that wait itself.
    """
    if outcome not in OUTCOMES:
        raise ReleaseError(f"outcome {outcome!r} is not one of {', '.join(OUTCOMES)}")
    row = queue.task(conn, task_id)
    if outcome == REVIEWING:
        pull = (row or {}).get("pr_number")
        return f"Task {task_id} reached reviewing with pull request {pull}"
    if outcome == FAILED:
        if row is None:
            return f"Task {task_id} is not in the queue"
        return (f"Task {task_id} failed:"
                f" {row.get('failure_reason') or 'it never reached reviewing'}")
    if row is None:
        where = "which the queue does not hold"
    elif row.get("pr_number"):
        where = f"in state {row['state']!r} with pull request {row['pr_number']}"
    else:
        where = f"in state {row['state']!r}"
    return (f"Task {task_id} was still {where} at the deadline — a release files the"
            " smoke and a human releases it")


def _settle(conn, manifest_id: int, task_id: int, outcome: str) -> dict | None:
    """Append the row one outcome means, unless the store already says it.

    One insert-only row: the Task it names and :func:`smoke_reason`'s sentence. The
    ``deployed`` row names the Task (the store refuses that state without one) and so
    does ``timeout``, because the Task is what was still being waited for. A manifest
    whose latest row is already this state is left as it is — the same fact twice is
    not two facts — and ``None`` says so.
    """
    latest = smoke_state(conn, manifest_id)
    if latest is not None and latest["state"] == STATE_OF[outcome]:
        return None
    reason = smoke_reason(conn, task_id, outcome)
    state = STATE_OF[outcome]
    _smoke_row(conn, manifest_id=manifest_id, state=state, task_id=task_id,
               reason=reason, actor="release")
    debuglog.emit(COMPONENT, "release.smoke_settled", manifest=manifest_id,
                  task=task_id, state=state)
    return {"state": state, "task": task_id, "reason": reason,
            "manifest": manifest_id}


def _smoke_lines(smoke: dict | None) -> list:
    """The smoke's own lines in a release's text, from the request it carries."""
    if not smoke:
        return []
    if smoke.get("refusals"):
        lines = ["smoke: nothing was filed"]
        lines.extend(f"  {refusal}" for refusal in smoke["refusals"])
        return lines
    filed = smoke.get("filed")
    return [
        f"smoke: Task {filed} filed and waiting for you — the release is"
        f" {smoke.get('state') or 'progressing'} until the Task reaches reviewing;"
        f" approve and release it with `agentctl approve {filed}` and"
        f" `agentctl release {filed}`",
    ]


def status(conn) -> list:
    """The latest release and its smoke state, as lines a human reads.

    Read over ``conn`` and never writing: the newest manifest (:func:`read`) and its
    newest smoke row (:func:`smoke_state`). A manifest with no row reads
    :data:`NOT_SMOKED` — the fifth word — and a store with no release at all says so
    in a sentence rather than printing nothing.
    """
    written = read(conn)
    if not written:
        return ["no release has been recorded — `release plan` shows what a release"
                " would do"]
    latest = written[0]
    lines = [f"release {latest['id']} (revision {latest['revision']}, schema version"
             f" {latest['schema_version']})",
             f"  config {latest['config_sha256']}"]
    lines.extend(f"  {name}={digest}"
                 for name, digest in sorted(latest["images"].items()))
    state = smoke_state(conn, latest["id"])
    if state is None:
        lines.append(f"  smoke: {NOT_SMOKED}")
    else:
        task = "" if state["task_id"] is None else f", Task {state['task_id']}"
        reason = f" — {state['reason']}" if state["reason"] else ""
        lines.append(f"  smoke: {state['state']}{task}{reason}")
    debuglog.emit(COMPONENT, "release.status", manifest=latest["id"],
                  smoke=None if state is None else state["state"])
    return lines


def status_text(conn) -> str:
    """`status` as one block of text, ending in a newline — what the CLI prints."""
    return "\n".join(status(conn)) + "\n"


# --- the human's third verb: rollback ----------------------------------------------


class SchemaAhead(RuntimeError):
    """A rollback target whose schema the database has not reached.

    A **code** rollback cannot reverse a migration: the images would run against a
    schema older than the one they expect, and no ``docker compose up -d`` can put
    the database back. So this is not a pre-flight refusal to fix and retry — it is
    a named answer of *another kind*, a restore, and the message carries both the
    facts (the target, its schema version, the database's) and the step that is the
    answer (:data:`RESTORE_ANSWER`).
    """

    def __init__(self, manifest_id: int, *, target: int, database: int):
        self.manifest_id = manifest_id
        self.target = target
        self.database = database
        super().__init__(
            f"SchemaAhead: release {manifest_id} was built for schema version"
            f" {target} and this database is at {database} — {RESTORE_ANSWER}")


@dataclass(frozen=True)
class RolledBack:
    """What :func:`rollback` did, or refused — named keys, as :class:`Applied` is.

    - ``from_manifest`` / ``to_manifest`` — the two ids the record names: the release
      moved away from and the one restored.
    - ``manifest`` — the restored manifest.
    - ``argv`` — the one ``docker compose up -d`` command line run, or ``None``.
    - ``deployed`` / ``exit`` / ``output`` — the deploy's own result, as `apply`'s.
    - ``smoke`` — the smoke fact *not* made: ``{state: "skipped", reason, manifest}``,
      or ``None`` when nothing ran. A rollback never asks for a smoke run and never
      files a Task.
    - ``refusals`` — :func:`preflight`'s verdict (and the named refusals before it),
      ``[]`` on anything else.
    """

    from_manifest: int | None
    to_manifest: int | None
    manifest: dict
    argv: list | None
    deployed: bool
    exit: int | None
    output: str
    smoke: dict | None
    refusals: list

    def text(self) -> str:
        """What happened, as a person reads it in a terminal."""
        if self.refusals:
            lines = ["refused: the pre-flight named each disagreement, and nothing"
                     " was recorded and nothing was started"]
            lines.extend(f"  {refusal}" for refusal in self.refusals)
            return "\n".join(lines) + "\n"
        reason = (self.smoke or {}).get("reason") or SMOKE_SKIPPED
        lines = [f"restored release {self.to_manifest} (revision"
                 f" {self.manifest.get('revision')}), moved from release"
                 f" {self.from_manifest}",
                 f"compose: {' '.join(self.argv or ())}"]
        if not self.deployed:
            lines.append(f"the deploy failed (exit {self.exit})")
            if self.output:
                lines.extend(f"  {part}" for part in self.output.splitlines())
            return "\n".join(lines) + "\n"
        lines.append(f"started; the smoke run is {reason}")
        return "\n".join(lines) + "\n"


def _dock_target(manifest_id: int, refusals: list) -> list:
    """The pre-flight's refusals of one target, each naming that target.

    A refusal names the fact that disagreed, and the rollback's sentence adds *which
    release* was being restored — an operator with three releases on record should not
    have to infer it. Every line the pre-flight gave is kept as it is; only the prefix
    is added (the one-refusal-per-fact rule is not touched).
    """
    return [f"release {manifest_id}: {refusal}" for refusal in refusals]


def rollback(deps: Deps, target: int | None = None, *, strict: bool = False,
             actor: str = "cli") -> RolledBack:
    """Restore a recorded release and **skip the smoke run**.

    ``target`` is the manifest id to restore; with none it is :func:`previous` — the
    newest release before the one in force. The command:

    1. reads the release in force and the target, refusing by name an id the store
       does not hold (``read`` answers ``[]`` for an unknown id, never ``None``);
    2. refuses a target **ahead** of the database with :class:`SchemaAhead`, whose
       message names the restore procedure as the answer — a code rollback cannot
       reverse a migration;
    3. re-runs :func:`preflight` in ``BACKWARD`` mode against the facts **now**: the
       target's configuration hash and digests are still asked, its schema need only
       not be ahead — which is what makes this a release with one question changed
       rather than a second deployment path;
    4. appends its evidence — one ``release_rollbacks`` row naming the release
       restored and the one moved from, and the smoke fact **skipped** in the smoke's own
       ``release_smoke`` store — and then runs the one ``deploy_argv`` the target's
       images make.

    The record comes before the deploy, as `apply`'s does: it is evidence that a
    restoration was asked for, and a deploy that then fails is still a fact. A
    refused rollback records nothing, writes no smoke fact and runs no compose argv.

    ``strict`` raises instead of returning the :class:`SchemaAhead` refusal. Nothing
    outside ``agentctl/cli.py`` calls this.
    """
    facts = _facts(deps)
    current, found = _with_connection(
        deps, lambda conn: (read(conn), read(conn, target) if target is not None else []))
    in_force = current[0] if current else None
    from_id = in_force["id"] if in_force is not None else None

    def refused(lines: list, restored: dict | None) -> RolledBack:
        debuglog.emit(COMPONENT, "release.rollback_refused",
                      from_manifest=from_id, to_manifest=target,
                      refused=len(lines), reasons=lines)
        return RolledBack(from_manifest=from_id,
                          to_manifest=restored["id"] if restored else target,
                          manifest=dict(restored or {}), argv=None, deployed=False,
                          exit=None, output="", smoke=None, refusals=lines)

    if target is not None and not found:
        return refused([f"refused: the release store holds no release {target}"], None)
    if target is None:
        if in_force is None:
            return refused(["refused: the release store records no release — there is"
                            " no earlier release to restore"], None)
        restored = _with_connection(deps, previous)
        if restored is None:
            return refused([f"refused: release {in_force['id']} is the only release"
                            " recorded — there is no earlier release to restore"], None)
    else:
        restored = found[0]

    manifest_id = restored["id"]
    if restored["schema_version"] > facts["schema"]:
        ahead = SchemaAhead(manifest_id, target=restored["schema_version"],
                            database=facts["schema"])
        if strict:
            raise ahead
        return refused([str(ahead)], restored)
    if from_id == manifest_id:
        return refused([f"refused: release {manifest_id} is the release in force —"
                        " a rollback to it would move nothing"], restored)

    lines = preflight(restored, schema=facts["schema"], config_sha=facts["config_sha"],
                      images=facts["images"], present=facts["present"],
                      services=facts["services"], code_schema=EXPECTED,
                      mode=BACKWARD)
    if lines:
        return refused(_dock_target(manifest_id, lines), restored)

    argv = deploy_argv(restored)
    step = _with_connection(deps, lambda conn: _write_evidence(
        conn, from_manifest=from_id, to_manifest=manifest_id,
        reason=SMOKE_SKIPPED, actor=actor))
    result = deps.run(argv, input=pinned_override(restored),
                      capture_output=True, text=True)
    exit_code = getattr(result, "returncode", 1)
    output = ((getattr(result, "stdout", "") or "")
              + (getattr(result, "stderr", "") or "")).strip()
    debuglog.emit(COMPONENT, "release.rolled_back", rollback=step,
                  from_manifest=from_id, to_manifest=manifest_id,
                  revision=restored["revision"], images=len(restored["images"]),
                  exit=exit_code, smoke="skipped")
    if exit_code != 0:
        debuglog.emit_blob(COMPONENT, "release.rollback_failed", "output.txt", output,
                           from_manifest=from_id, to_manifest=manifest_id)
    return RolledBack(from_manifest=from_id, to_manifest=manifest_id,
                      manifest=dict(restored), argv=argv, deployed=exit_code == 0,
                      exit=exit_code, output=output,
                      smoke={"state": "skipped", "reason": SMOKE_SKIPPED,
                             "manifest": manifest_id}, refusals=[])
