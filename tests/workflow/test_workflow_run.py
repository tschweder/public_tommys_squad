"""tests/workflow/test_workflow_run.py — the run, watched.

Every test here is ``@live``: one Planner turn, one real Task,
one real model, one real gate, one real pull request, real minutes and real
money. **One Task, one attempt.** There is no retry in this file, on purpose.

WHAT IS ASSERTED, AND FROM WHERE
================================

Every stage is read from a system that did the work — never from a value this
suite wrote, and never from the fixture's own inputs:

  1. the Planner's Task ...... the queue: ``created_by = 'planner'``
  2. the human's release ...... ``tomsquad_release`` executed as
                                ``tomsquad_panel``, and the refusal the
                                Planner's role gets for the same call
  3. the claim and its fence .. ``claim.won``, ``task.transition`` and
                                ``lease.lost`` events, and the ``epoch`` column
                                every ``attempts`` row carries
  4. the image and the Sandbox  ``docker image inspect``, and ``docker inspect``
                                of the container while it is alive
  5. the model and the cost .... the ``attempts`` rows' own token columns, the
                                Planner's own ``planner_events`` rows, and
                                ``agentctl.cost`` for the price
  6. the gate .................. the JUnit counts the Scheduler recorded on the
                                attempt row, and the ``gate.acceptance`` event
  7. the pull request .......... Forgejo's own read of it, cross-checked against
                                the queue's ``pr_number``
  8. the end state ............. the lifecycle table, read from ``tasks.state``

THE HONESTY RULES, WHICH ARE MOST OF THIS FILE
==============================================

- Every wait names what it is waiting for, and on giving up reports the system's
  own last words: the Task's state, its failure reason, the last attempt's
  reason, and the tail of the event table. Never "timed out".
- No stage is asserted from a value the suite wrote, and no stage is skipped
  because it is inconvenient. If the Planner filed nothing, this file says the
  Planner filed nothing.
- The run is one Task with one execution. A second attempt is a finding to
  report, not a loop to write.
- The temporary project, its repository and its pull request are LEFT IN PLACE
  for the human; the suite's fixture owns the opt-in teardown and prints it.

ONE STAGE THIS DEPLOYMENT CANNOT PERFORM, SAID OUT LOUD
========================================================

Stage 4 asks for "a Worker image is built". **No project in this deployment
names an overlay** — ``projects.worker_image`` is NULL for all of them, the
temporary project included — so ``agentctl.sandbox.image_for`` returns the base
and ``ensure_image`` finds it already present: no image is built during this run.
The stage asserts what is true and provable (the image the builder used is the
one ``image_for`` names, and it exists in the daemon), and
``test_no_project_names_an_overlay_so_no_image_is_built_here`` records the gap by
name rather than dressing a pre-built image up as a build.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field

import pytest

from _support import requires_workflow

WORKFLOW = requires_workflow

#: The whole build. Task 73 — a real, successful, five-attempt run on this
#: deployment — went from claim to an open pull request in 189 s. A ceiling an
#: order of magnitude above that is not optimism, it is headroom for a retry the
#: *test* must not make but the *system* may make.
BUILD_TIMEOUT_S = 1800

POLL_S = 3.0

#: The builder destroys a Sandbox in a ``finally`` (``carry.py:763``), so the
#: only way to see one is to look while it is alive. Faster than the poll above,
#: because the window is a Worker turn, not a Task.
SAMPLE_S = 1.5

#: Where a successful run ends: a pull request open, waiting for the human's
#: merge. ``done`` is here only so that a merged pull
#: request is *observed* — the run then fails, because a merge means this suite
#: did something forbidden.
SETTLED = ("reviewing", "failed", "done", "cancelled")

ATTEMPT_COLUMNS = (
    "id", "epoch", "stage_id", "worker_id", "attempt_no", "outcome", "reason",
    "exit_code", "tests_total", "tests_failed", "tests_errors", "tests_skipped",
    "tokens_in", "tokens_out", "turns", "model_id", "duration_ms", "started_at",
    "finished_at", "evidence",
)

#: The event kinds a claim, a build and a pull request leave behind. Read as a
#: whole rather than kind by kind, so a stage can be told what did NOT happen.
WATCHED_KINDS = (
    "claim.won", "lease.lost", "task.transition", "task.settle_missed",
    "attempt.started", "attempt.finished", "attempt.retrying",
    "frozen.recorded", "gate.acceptance", "gate.parse", "sandbox.exec",
    "model.request", "model.response", "scheduler.gate", "scheduler.position",
    "scheduler.reviewing", "scheduler.refused", "scheduler.failed",
    "scheduler.abandoned", "checkout.created", "checkout.committed",
    "checkout.pushed", "merge.merged", "merge.refused", "mcp.task_created",
    "mcp.error",
)


# --- the record the whole file reads --------------------------------------------


@dataclass
class RunRecord:
    """What the run did, and — when it stopped — where and why.

    Written by one session-scoped fixture that performs the release and the
    waits once, and read by every test. It never raises: a stalled run is a
    finding, and every stage below then fails with the reason **here**, so the
    first failure a human reads names the system's own last words instead of
    eight different assertions about a run that never happened.
    """

    stage_reached: int = 0
    task: dict | None = None
    stages: list = field(default_factory=list)
    attempts: list = field(default_factory=list)
    events: list = field(default_factory=list)
    sandboxes: list = field(default_factory=list)
    release: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    cost: dict = field(default_factory=dict)
    image: dict = field(default_factory=dict)
    pull: dict | None = None
    stopped_because: str = ""
    candidates: list = field(default_factory=list)
    #: The Task's state the moment the Planner left it, read BEFORE this run's
    #: release. The Planner-filed claim is about that moment; the state after the
    #: build settles is a different fact and a different assertion.
    state_before_release: str = ""
    #: The LAST id in each of the manager's own tables when the run began — not a
    #: count. "Which rows did this run write" is a question about ids; asking it
    #: with a count answers it wrongly and quietly, which is how a test ends up
    #: passing because the number happened to be small.
    attempts_before: int = 0
    events_before: int = 0
    projects_before: int = 0
    tasks_before: dict = field(default_factory=dict)
    started: float = 0.0
    finished: float = 0.0

    @property
    def settled(self) -> bool:
        return self.stopped_because == ""

    @property
    def elapsed_s(self) -> float:
        return (self.finished or time.monotonic()) - self.started

    def reached(self, stage: int) -> str:
        """Why a stage could not be read, in the run's own words."""
        if self.stage_reached >= stage:
            return ""
        return (f"the run stopped before this stage: {self.stopped_because}. "
                f"{last_words(self)}")


# --- redaction: a value the run knows, and a shape it does not ------------------


def redact(text: str) -> str:
    """No credential in a message, a log line or a failure output.

    By value for every secret this process can see (``config.secret_values``),
    then by shape for what this process never held: a URL's own credentials, and
    an assignment that names a secret.
    """
    from agentctl import config

    for secret in config.secret_values():
        if secret and len(secret) > 3:
            text = text.replace(secret, "<redacted>")
    text = re.sub(r"(?<=://)[^/\s:@]+:[^/\s@]+@", "<redacted>@", text)
    text = re.sub(
        r"(?i)\b(token|password|secret|api[_-]?key|authorization)\b\s*[:=]\s*\S+",
        lambda m: f"{m.group(1)}=<redacted>", text)
    return text


def last_words(record: RunRecord, limit: int = 8) -> str:
    """The system's own last words, redacted, in the system's own order.

    A timeout is a failure with a reason. The reason is nearly always already
    written down: the Task's state and its failure reason, the last attempt's
    reason, and the tail of the event table. This is what a human reads instead
    of "timed out".
    """
    lines = []
    if record.task:
        lines.append(f"  task {record.task['id']} is {record.task['state']!r}"
                     + (f", failure_reason: {record.task['failure_reason']}"
                        if record.task.get("failure_reason") else ""))
    for attempt in record.attempts[-3:]:
        lines.append(
            f"  attempt {attempt['id']} (stage {attempt['stage_id']}, "
            f"attempt {attempt['attempt_no']}) is {attempt['outcome']!r}"
            + (f", exit {attempt['exit_code']}, "
               f"tests {attempt['tests_total']} total / {attempt['tests_failed']} "
               f"failed / {attempt['tests_errors']} error(s)"
               if attempt.get("tests_total") is not None else "")
            + (f", reason: {attempt['reason']}" if attempt.get("reason") else ""))
    for event in record.events[-limit:]:
        lines.append(f"  {event['created_at'].isoformat()} {event['kind']} "
                     f"epoch={event['epoch']} {json.dumps(event['payload'], default=str)}")
    if not lines:
        lines.append("  (the queue recorded nothing about this run)")
    return redact("\n".join(lines))


# --- reading the queue ----------------------------------------------------------


def read_task(connection, task_id: int) -> dict:
    row = connection.execute(
        "SELECT t.id, t.project_id, p.slug, t.title, t.acceptance, t.state,"
        " t.created_by, t.kind, t.claim_epoch, t.claimed_by, t.reclaims, t.branch,"
        " t.base_sha, t.head_sha, t.pr_number, t.pr_url, t.failure_reason,"
        " t.released_at, t.created_at, p.owner, p.repo, p.default_branch,"
        " p.worker_image, p.concurrency_limit"
        " FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = %s",
        (task_id,)).fetchone()
    keys = ("id", "project_id", "slug", "title", "acceptance", "state", "created_by",
            "kind", "claim_epoch", "claimed_by", "reclaims", "branch", "base_sha",
            "head_sha", "pr_number", "pr_url", "failure_reason", "released_at",
            "created_at", "owner", "repo", "default_branch", "worker_image",
            "concurrency_limit")
    return dict(zip(keys, row)) if row else {}


def read_stages(connection, task_id: int) -> list:
    return connection.execute(
        "SELECT s.id, s.ordinal, s.type, w.id, w.ordinal, w.profile, w.paths"
        " FROM task_stages s LEFT JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,)).fetchall()


def read_attempts(connection, task_id: int) -> list:
    columns = ", ".join(f"a.{name}" for name in ATTEMPT_COLUMNS)
    rows = connection.execute(
        f"SELECT {columns} FROM attempts a WHERE a.task_id = %s ORDER BY a.id",
        (task_id,)).fetchall()
    return [dict(zip(ATTEMPT_COLUMNS, row)) for row in rows]


def read_events(connection, task_id: int, kinds=WATCHED_KINDS) -> list:
    rows = connection.execute(
        "SELECT id, created_at, kind, epoch, payload FROM events"
        " WHERE task_id = %s AND kind = ANY(%s) ORDER BY id",
        (task_id, list(kinds))).fetchall()
    return [{"id": r[0], "created_at": r[1], "kind": r[2], "epoch": r[3],
             "payload": r[4]} for r in rows]


def wait_for(description: str, read, accept, *, timeout_s: float,
             poll_s: float = POLL_S, record: RunRecord | None = None):
    """Wait for ``description``, or say why it never happened.

    Returns ``(value, waited_s, timed_out)``. Never raises: a run that stalls is
    the finding, and the caller records it so every later stage can point at the
    stage where the run actually stopped.
    """
    started = time.monotonic()
    deadline = started + timeout_s
    while True:
        value = read()
        if accept(value):
            return value, time.monotonic() - started, False
        if time.monotonic() >= deadline:
            if record is not None:
                record.stopped_because = f"waited {timeout_s:.0f}s for {description}"
            return value, time.monotonic() - started, True
        time.sleep(poll_s)


# --- the Sandbox sampler ---------------------------------------------------------


class SandboxSampler:
    """Every Sandbox the run creates, read from the container's own configuration.

    Started **before** the release and stopped when the run settles, because the
    builder destroys a Sandbox in a ``finally`` and the only way to see one is to
    look while it is alive. Each name is inspected once, the first time it is
    seen.

    A container that vanishes between ``ps`` and ``inspect`` is recorded as
    ``read=False``: the run happened and the facts did not, and the stage below
    says exactly that rather than claiming a seal it never read.

    The one thing this does inside a container is ``test -e /workspace/.git`` — a
    read that cannot change an outcome — because "no .git" is a claim about the
    workspace's contents and no outside reader can see inside a volume.
    """

    def __init__(self):
        self.seen: dict = {}
        self._stop = threading.Event()
        self._thread = None
        self._task_id = None

    # -- docker, plainly -------------------------------------------------------
    @staticmethod
    def _docker(*args, timeout=60):
        proc = subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout)
        return proc.stdout if proc.returncode == 0 else ""

    def _names(self) -> list:
        out = self._docker("ps", "-a", "--filter", f"label=tomsquad.task={self._task_id}",
                           "--format", "{{.Names}}")
        return [name for name in out.split() if name]

    def _facts(self, name: str) -> dict:
        raw = self._docker("inspect", name)
        if not raw.strip():
            return {}
        try:
            (container,) = json.loads(raw)
        except (ValueError, IndexError):
            return {}
        config_, host = container.get("Config") or {}, container.get("HostConfig") or {}
        # The RESOLVED mounts are the top-level ``Mounts`` array and they spell the
        # target ``Destination``. ``HostConfig.Mounts`` is the requested form and
        # calls it ``Target``; reading either array with the other's field name is
        # how a sealed container reads as a volume mounted at ``None``. A
        # rehearsal container made by the system's own ``create_argv`` proved that
        # at no cost, which is the only reason this comment exists.
        mounts = [{"type": m.get("Type"),
                   "destination": m.get("Destination") or m.get("Target"),
                   "source": m.get("Source"), "name": m.get("Name"),
                   "rw": m.get("RW")}
                  for m in (container.get("Mounts") or [])]
        env_names = sorted(
            item.split("=", 1)[0] for item in (config_.get("Env") or []))
        # Read-only, and the one fact that needs the container itself.
        probe = self._docker("exec", name, "sh", "-c",
                             "test -e /workspace/.git && echo GIT || echo NO-GIT",
                             timeout=15).strip()
        return {
            "image": (config_.get("Image") or "").split(":")[0] or None,
            "user": config_.get("User"),
            "workdir": config_.get("WorkingDir"),
            "env_names": env_names,
            "network_mode": host.get("NetworkMode"),
            "binds": host.get("Binds") or [],
            "mounts": mounts,
            "read_only_rootfs": bool(host.get("ReadonlyRootfs")),
            "cap_drop": host.get("CapDrop") or [],
            "security_opt": host.get("SecurityOpt") or [],
            "privileged": bool(host.get("Privileged")),
            "workspace_git": probe or "unknown",
            "labels": config_.get("Labels") or {},
        }

    # -- the loop --------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            try:
                for name in self._names():
                    if name not in self.seen:
                        self.seen[name] = {
                            "name": name,
                            "kind": ("worker" if name.startswith("tsq-worker-")
                                     else "gate" if name.startswith("tsq-gate-")
                                     else "other"),
                            "first_seen_s": round(time.monotonic() - self._started, 1),
                            "facts": self._facts(name),
                        }
            except Exception:                       # noqa: BLE001
                # A sampler that raises would take the run's observation with it.
                # The stages below report an unread Sandbox honestly.
                pass
            self._stop.wait(SAMPLE_S)

    def start(self, task_id: int):
        self._task_id = task_id
        self._started = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    @property
    def read(self) -> list:
        return [entry for entry in self.seen.values() if entry["facts"]]

    @property
    def unread(self) -> list:
        return [entry for name, entry in self.seen.items() if not entry["facts"]]


# --- the seal: the request, and the observation -------------------------------
#
# Stage 4c used to read only the observation, and the observation moves: this
# deployment's three Worker containers lived 755 / 684 / 732 ms against a 1.5 s
# sampler, so they are usually missed and the gate container outlives them only
# because the report stage does real work. A test whose only evidence is "I
# caught one in flight" therefore fails at random on a run that sealed
# everything it made — and a flaky case inside a tier the human keeps red ON
# PURPOSE destroys the one distinction that redness carries: unexercisable is not
# broken.
#
# So the claim is split in two, and the split is the whole point:
#
#   the REQUEST   every Sandbox this system can create is sealed, because
#                 ``agentctl.sandbox.create_argv`` is pure and every sealing flag
#                 is a literal in it, every creation site calls
#                 ``Sandbox.create`` (which runs exactly that argv and raises
#                 unless the daemon accepted it), and ``_build_tar`` skips any
#                 path component named ``.git``. This holds for every run,
#                 whether or not anyone was watching. `tests/test_sandbox_seal.py`
#                 proves the request, over the input space, in the fast tier.
#
#   the OBSERVATION
#                 what the daemon actually built, readable only while a container
#                 is alive. It corroborates the request, and it is the only thing
#                 that can catch a container that disagrees with the argv it was
#                 created from.
#
# Zero observations is therefore not a breach, and is not a pass either: it is a
# seal proved by the request and corroborated by nothing, said as exactly that.

#: Flags that take a value. Anything not listed is read as a boolean, which is
#: the conservative reading: an option this reader has never heard of is a
#: breach rather than a silently accepted one.
_VALUE_FLAGS = frozenset({
    "--name", "--network", "--net", "--tmpfs", "--mount", "--user", "-u",
    "--cap-drop", "--cap-add", "--security-opt", "--pids-limit", "--memory",
    "--cpus", "--workdir", "--label", "-e", "--env", "--entrypoint",
    "--device", "--userns", "--ipc", "--pid", "-v", "--volume", "--volumes-from",
})


def _options(argv: list) -> list:
    """``argv`` as ``(flag, value)`` pairs, for both ``--f v`` and ``--f=v``."""
    pairs, index = [], 0
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-"):
            index += 1
            continue
        if "=" in token:
            flag, _, value = token.partition("=")
            pairs.append((flag, value))
            index += 1
        elif token in _VALUE_FLAGS and index + 1 < len(argv):
            pairs.append((token, argv[index + 1]))
            index += 2
        else:
            pairs.append((token, None))
            index += 1
    return pairs


def seal_breaches(argv: list) -> list:
    """Every way this argv fails the Sandbox seal, in words.

    A reader and not a rubber stamp: an argv the system would never build comes
    back with a reason for each thing wrong with it. That is what lets the
    request be the mechanism of truth for a run nobody managed to watch.
    """
    from agentctl import sandbox as sandbox_module

    worker_uid = str(getattr(sandbox_module, "_WORKER_UID", 10001))
    options = _options(argv)
    have = {flag for flag, _ in options}
    breaches = []

    networks = [value for flag, value in options if flag in ("--network", "--net")]
    if not networks:
        breaches.append("the argv names no network; a Sandbox has network none")
    for value in networks:
        if value != "none":
            breaches.append(
                f"the argv gives the container network {value!r}, not none")
    if "--read-only" not in have:
        breaches.append("the argv leaves the root filesystem writable")
    if "--privileged" in have:
        breaches.append("the argv runs the container privileged")
    for flag in ("-v", "--volume", "--volumes-from"):
        if flag in have:
            breaches.append(
                f"the argv carries {flag}, which can put a host path in reach")
    for flag, value in options:
        if flag == "--device":
            breaches.append(f"the argv passes a device ({value!r})")
        elif flag in ("--pid", "--ipc", "--userns") and value == "host":
            breaches.append(f"the argv shares the host's {flag.lstrip('-')}")
        elif flag == "--cap-add":
            breaches.append(f"the argv adds the capability {value!r}")
    if "ALL" not in [value for flag, value in options if flag == "--cap-drop"]:
        breaches.append("the argv does not drop every capability")
    if not any("no-new-privileges" in (value or "")
               for flag, value in options if flag == "--security-opt"):
        breaches.append("the argv has no no-new-privileges")
    for value in [v for f, v in options if f in ("--user", "-u")]:
        if str(value).split(":")[0] != worker_uid:
            breaches.append(
                f"the argv runs as {value!r}, not the Worker's own uid {worker_uid}")
    for mount in [value for flag, value in options if flag == "--mount"]:
        fields = dict(part.split("=", 1) for part in str(mount).split(",")
                      if "=" in part)
        if fields.get("type") != "volume":
            breaches.append(f"the argv mounts a {fields.get('type')!r}, not a volume")
        if fields.get("dst") != "/workspace":
            breaches.append(
                f"the argv mounts at {fields.get('dst')!r}, not /workspace")
    for flag, value in options:
        if flag in ("-e", "--env"):
            name = str(value).split("=", 1)[0]
            if re.search(r"(?i)(token|password|secret|api[_-]?key)", name):
                breaches.append(
                    f"the argv gives the container {name} in its environment")
    for bound in ("--pids-limit", "--memory", "--cpus"):
        if bound not in have:
            breaches.append(f"the argv sets no {bound}")
    return breaches


def _observed_breaches(where: str, facts: dict) -> list:
    """The same questions, asked of a container the daemon actually built.

    Only these can be asked of an observation: Docker's own resolution of a
    volume to a path under ``/var/lib/docker/volumes``, and what is inside the
    workspace. The request cannot answer either, so nothing is weakened by the
    observation moving to where it can be corroborated.
    """
    breaches = []
    if facts.get("network_mode") != "none":
        breaches.append(
            f"{where} has network {facts.get('network_mode')!r}, not none")
    if facts.get("binds"):
        breaches.append(f"{where} binds host paths: {facts.get('binds')}")
    for mount in facts.get("mounts") or []:
        if mount.get("type") != "volume":
            breaches.append(
                f"{where} mounts a {mount.get('type')} at "
                f"{mount.get('destination')}: a Sandbox's only mount is a volume "
                f"for its own workspace")
        if mount.get("destination") != "/workspace":
            breaches.append(
                f"{where} mounts a volume at {mount.get('destination')}, which is "
                f"not the workspace")
        # A volume is only sealed if Docker owns it. A bind puts a host path in
        # Source instead, and a host path here is the whole of "no host mount"
        # failing. Read-only-ness of the workspace is deliberately NOT asserted:
        # the Worker has to write there, and a test that failed the day someone
        # made it read-only would be a test somebody deleted.
        if not str(mount.get("source") or "").startswith("/var/lib/docker/volumes/"):
            breaches.append(
                f"{where}'s workspace volume comes from {mount.get('source')!r}, "
                f"which is not a Docker-managed volume: a Worker could read "
                f"whatever is there")
    if not facts.get("read_only_rootfs"):
        breaches.append(f"{where} has a writable root filesystem")
    if "ALL" not in (facts.get("cap_drop") or []):
        breaches.append(f"{where} keeps the capabilities {facts.get('cap_drop')}")
    if not any("no-new-privileges" in opt for opt in (facts.get("security_opt") or [])):
        breaches.append(f"{where} has no no-new-privileges: {facts.get('security_opt')}")
    if facts.get("privileged"):
        breaches.append(f"{where} is privileged")
    user = str(facts.get("user") or "")
    if not user.split(":")[0].isdigit() or int(user.split(":")[0]) == 0:
        breaches.append(f"{where} runs as {facts.get('user')!r}, not the Worker's own uid")
    for item in facts.get("env_names") or []:
        if re.search(r"(?i)(token|password|secret|api[_-]?key)", item):
            breaches.append(f"{where} was given {item} in its environment")
    if facts.get("workspace_git") not in ("NO-GIT", "unknown"):
        breaches.append(
            f"{where} has a .git in its workspace: {facts.get('workspace_git')!r}")
    return breaches


def sealing_verdict(entries, *, request_breaches=()) -> dict:
    """What stage 4c may claim, given the request and what was observed.

    ``entries`` is the sampler's records: each is ``{"name", "kind",
    "first_seen_s", "facts"}``, and ``facts`` is empty for a container that was
    seen and destroyed before it could be read.

    ``sealed`` is True when the request is sealed and no container read live
    disagreed with it. It does **not** depend on having read anything, and it
    does not claim to: ``corroborated`` says how many were read, and an empty
    one reads "the run was too fast to catch one", which is a fact about the
    run's speed and not about the seal.
    """
    observed, unread, breaches = 0, [], []
    for entry in entries:
        facts = entry.get("facts")
        if not facts:
            unread.append(entry.get("name"))
            continue
        observed += 1
        where = (f"{entry.get('name')} (a {entry.get('kind')} Sandbox, first seen "
                 f"at {entry.get('first_seen_s')}s)")
        breaches.extend(_observed_breaches(where, facts))
    return {
        "sealed": not list(request_breaches) and not breaches,
        "request": list(request_breaches),
        "observed": observed,
        "unobserved": len(unread),
        "unread": unread,
        "breaches": list(request_breaches) + breaches,
        "corroborated": (f"{observed} container(s), read live" if observed
                         else "none — the run was too fast to catch one"),
    }


# --- the run ----------------------------------------------------------------------


#: The Planner's own Tasks, from the Planner-drive run, that this run may release.
#: Read by a rule, never by a hand-picked id: a Task the Planner filed, still
#: parked, in a temporary project.
#:
#: Why not a fresh Planner turn: the Tasks the Planner-drive run filed are real,
#: well-formed and parked. A second turn would spend money to re-file what is
#: already filed, and would risk a worse Acceptance Command than those that exist.
#:
#: Why the narrowest: a command naming one test file exercises the whole gate --
#: red, freeze, green, JUnit -- without depending on the rest of a suite this
#: suite does not own. Every candidate is recorded, so the choice is visible and
#: the human can see what else was on the table.
CANDIDATE_SQL = """
    SELECT t.id, p.slug, t.acceptance, t.created_by, t.state, t.created_at
      FROM tasks t JOIN projects p ON p.id = t.project_id
     WHERE t.created_by = 'planner' AND t.state = 'parked'
       AND p.slug LIKE 'workflow-%'
     ORDER BY t.id
"""


def candidate_tasks(queue) -> list:
    """Every Task this run could release, and whether it names a test path."""
    with queue() as connection:
        rows = connection.execute(CANDIDATE_SQL).fetchall()
    return [{"id": r[0], "slug": r[1], "acceptance": r[2] or "", "created_by": r[3],
             "state": r[4], "created_at": r[5],
             "names_a_test_path": bool(re.search(r"tests?/[\w.]+", r[2] or ""))}
            for r in rows]


def choose(candidates: list):
    """The narrowest Planner-filed Task, or None. A rule, not a wish."""
    pool = [c for c in candidates if c["names_a_test_path"]] or candidates
    return min(pool, key=lambda c: c["id"]) if pool else None


@pytest.fixture(scope="session")
def workflow_run(queue, workflow_env):
    """Release the Planner's Task, watch the build, record every stage's evidence.

    One release, one attempt, one wait -- and the recording happens whether the
    run succeeds or fails, because the failures are the run's findings.
    """
    record = RunRecord(started=time.monotonic())

    with queue() as connection:
        record.attempts_before = connection.execute(
            "SELECT coalesce(max(id), 0) FROM attempts").fetchone()[0]
        record.events_before = connection.execute(
            "SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
        record.projects_before = connection.execute(
            "SELECT count(*) FROM projects").fetchone()[0]
        record.tasks_before = {
            row[0]: (row[1], row[2], row[3]) for row in connection.execute(
                "SELECT id, state, claim_epoch, pr_number FROM tasks").fetchall()}

    # --- stage 1: the Planner's Task, which this run does not create ----------
    record.candidates = candidate_tasks(queue)
    chosen = choose(record.candidates)
    if chosen is None:
        record.stopped_because = (
            "no Task the Planner filed is parked in a temporary project, so there "
            f"is nothing to release. Candidates: {record.candidates}. The "
            "Planner's own board tool is the only thing that files one, and this "
            "run writes none.")
        _finish(record)
        return record
    task_id = chosen["id"]
    record.stage_reached = 1
    print(f"\n[workflow] Planner-filed Tasks available: "
          f"{[(c['id'], c['acceptance'][:44]) for c in record.candidates]}; "
          f"releasing {task_id} in {chosen['slug']} by the narrowest-command rule")
    sampler = SandboxSampler()
    sampler.start(task_id)
    try:
        with queue() as connection:
            record.task = read_task(connection, task_id)
            record.stages = read_stages(connection, task_id)
        # The state BEFORE the release, kept separately. "The Planner can only
        # create parked Tasks" is a claim about the moment the Planner filed it,
        # and this run's own `record.task` is re-read after the build has settled
        # — by which time the state is `reviewing` or `failed`, and asserting
        # "parked" against it fails on a run that behaved correctly. The one real
        # attempt of this run failed exactly that way, in 15 seconds and for free.
        record.state_before_release = record.task.get("state")

        # --- stage 2: the human's release, and nobody else's -------------------
        record.release = _release_as_the_human(queue, task_id)
        if not record.release.get("released"):
            record.stage_reached = 1
            record.stopped_because = (
                "tomsquad_release, called as tomsquad_panel, did not release task "
                f"{task_id}: it returned "
                f"{record.release.get('released')!r} and the row reads "
                f"{record.release.get('state_after')!r}")
            _finish(record)
            return record
        record.stage_reached = 2
        with queue() as connection:
            record.task = read_task(connection, task_id)

        # --- stages 3 to 8: one wait, reading as it goes ----------------------
        def current():
            with queue() as connection:
                row = read_task(connection, task_id)
                record.attempts = read_attempts(connection, task_id)
                record.events = read_events(connection, task_id)
                return row

        _final, waited, timed_out = wait_for(
            f"task {task_id} to settle in one of {SETTLED}", current,
            lambda task: task.get("state") in SETTLED,
            timeout_s=BUILD_TIMEOUT_S, record=record)
        with queue() as connection:
            record.task = read_task(connection, task_id)
            record.attempts = read_attempts(connection, task_id)
            record.events = read_events(connection, task_id)
        record.stage_reached = 8 if record.task.get("state") in SETTLED else 3
        print(f"\n[workflow] the run settled in {record.elapsed_s:.0f}s: task "
              f"{task_id} is {record.task.get('state')!r} with "
              f"{len(record.attempts)} attempt(s)\n"
              f"{last_words(record)}")
    finally:
        sampler.stop()
        record.sandboxes = sorted(sampler.seen.values(),
                                  key=lambda entry: entry["first_seen_s"])

    # --- what the run cost, and the pull request it left ----------------------
    record.usage = _usage(record)
    record.cost = _cost(record.attempts)
    record.image = _image_facts(record.task)
    record.pull = _pull(record, workflow_env)
    _print_run(record)
    _finish(record)
    return record


def _finish(record: RunRecord):
    record.finished = time.monotonic()
    if not record.settled:
        print(f"\n[workflow] ==== the run did not finish ====\n{last_words(record)}")


def _release_as_the_human(queue, task_id: int) -> dict:
    """Stage 2, in the order that proves it.

    The Planner's role is asked first and must be **refused** — that is the whole
    of the "the human transitions" rule, and it is only
    evidence if the refusal happens on this Task, before the release. Then the
    panel's own role executes ``tomsquad_release``, the same function the panel's
    route calls, and the row is read back.

    Not a route (a test must not need the panel), not a direct ``UPDATE`` (the
    database refuses one: ``probe`` found the panel role has no UPDATE on
    ``tasks``), and never the Planner's role.
    """
    import psycopg

    from agentctl import config

    facts = {"task": task_id}

    # (a) the Planner's role may not release.
    try:
        with psycopg.connect(config.db_dsn("planner"), connect_timeout=10) as c:
            c.execute("SELECT tomsquad_release(%s, 'planner')", (task_id,))
        facts["planner_refused"] = False
        facts["planner_error"] = ""
    except Exception as error:                       # noqa: BLE001
        facts["planner_refused"] = True
        facts["planner_error"] = f"{type(error).__name__}: {error}".splitlines()[0]

    # (b) the human's role may, and does: the specification is approved as
    # the queue holds it, and then released.
    with psycopg.connect(config.db_dsn("panel"), connect_timeout=10) as c:
        from agentctl import queue as queue_module
        facts["spec_version"] = queue_module.approve(c, task_id, "panel")
        facts["released"] = bool(c.execute(
            "SELECT tomsquad_release(%s, 'panel')", (task_id,)).fetchone()[0])

    # (c) read the row back, through the queue.
    with queue() as connection:
        row = connection.execute(
            "SELECT state, claim_epoch, claimed_by, reclaims, released_at"
            " FROM tasks WHERE id = %s", (task_id,)).fetchone()
    facts["state_after"] = row[0]
    facts["claim_epoch_after"] = row[1]
    facts["claimed_by_after"] = row[2]
    facts["reclaims_after"] = row[3]
    facts["released_at"] = row[4]
    return facts


def _image_facts(task: dict) -> dict:
    """The image the builder used, and whether this run built it.

    ``image_for`` is the same pure function the builder calls with the same
    project row, so the tag is derived rather than guessed. ``ensure_image``
    builds only what the daemon lacks, so an image that already existed is a
    legitimate outcome and is reported as one.
    """
    from agentctl import sandbox

    facts = {"overlay": task.get("worker_image") if task else None}
    if not task:
        return facts
    try:
        tag = sandbox.image_for({"slug": task["slug"],
                                 "worker_image": task.get("worker_image")})
    except Exception as error:                       # noqa: BLE001
        facts["error"] = f"{type(error).__name__}: {error}"
        return facts
    facts["tag"] = tag
    proc = subprocess.run(["docker", "image", "inspect", tag, "--format",
                           "{{.Created}} {{.Id}}"], capture_output=True, text=True,
                          timeout=60)
    facts["present"] = proc.returncode == 0
    facts["created"] = proc.stdout.strip()
    return facts


def _usage(record: RunRecord) -> dict:
    """The run's tokens, from the queue's own columns.

    The Worker's share only. This run spends no Planner turn -- the Task is the
    one the Planner-drive turn filed -- so the Planner's share belongs to that
    turn's record, not this file's to re-read.
    """
    workers_in = sum(int(a.get("tokens_in") or 0) for a in record.attempts)
    workers_out = sum(int(a.get("tokens_out") or 0) for a in record.attempts)
    turns = sum(int(a.get("turns") or 0) for a in record.attempts)
    models = sorted({a.get("model_id") for a in record.attempts if a.get("model_id")})
    return {"worker_tokens_in": workers_in, "worker_tokens_out": workers_out,
            "worker_turns": turns, "models": models,
            "attempts": len(record.attempts)}


def _cost(attempts: list) -> dict:
    """What the recorded tokens cost, priced by the deployment's own file.

    ``config/prices.yaml`` prices only the models it names a source for, so a
    run on any other model is a token count and no currency. A price is never
    guessed (``agentctl/cost.py``), and the shape of the answer is the
    finding.
    """
    from agentctl import cost as costing

    try:
        prices = costing.load_prices()
    except Exception as error:                       # noqa: BLE001
        return {"error": f"{type(error).__name__}: {error}"}
    rows = [{"model_id": a.get("model_id"), "tokens_in": a.get("tokens_in") or 0,
             "tokens_out": a.get("tokens_out") or 0,
             "model_usage": (a.get("evidence") or {}).get("model_usage")}
            for a in attempts]
    priced = costing.task_cost(rows, prices)
    return {"priced_models": sorted(prices), "cost": {k: str(v) for k, v
                                                     in priced["cost"].items()},
            "unpriced_tokens": priced["unpriced_tokens"]}


def _pull(record: RunRecord, workflow_env) -> dict | None:
    """The Task's pull request, read from the forge and cross-checked.

    A pull request's own state is the one Forgejo read that decides
    anything. The read is the admin's own basic auth — the same credentials the
    fixture used to create the repository — so nothing here needs the bot token.
    """
    from agentctl import config, forgejo

    task = record.task or {}
    number = task.get("pr_number")
    if not number:
        return None
    client = forgejo.ForgejoClient(
        config.forgejo().internal_url,
        basic=(workflow_env["FORGEJO_ADMIN_USER"],
               workflow_env["FORGEJO_ADMIN_PASSWORD"]))
    owner, repo = task["owner"], task["repo"]
    facts = {"number": number, "queue_url": task.get("pr_url"),
             "queue_branch": task.get("branch")}
    try:
        pull = client.get_pull(owner, repo, number)
    except Exception as error:                       # noqa: BLE001
        facts["error"] = f"{type(error).__name__}: {error}"[:300]
        return facts
    facts["state"] = pull.get("state")
    facts["merged"] = bool(pull.get("merged"))
    facts["head_ref"] = (pull.get("head") or {}).get("ref")
    facts["base_ref"] = (pull.get("base") or {}).get("ref")
    facts["html_url"] = pull.get("html_url")
    facts["title"] = pull.get("title")
    facts["draft"] = bool(pull.get("draft"))
    try:
        every = client.get(f"/repos/{owner}/{repo}/pulls?state=all") or []
        facts["pulls_total"] = len(every)
        facts["on_branch"] = [
            p.get("number") for p in every
            if (p.get("head") or {}).get("ref") == task.get("branch")]
    except Exception as error:                       # noqa: BLE001
        facts["list_error"] = f"{type(error).__name__}: {error}"[:200]
    return facts


def _print_run(record: RunRecord):
    usage, cost = record.usage, record.cost
    print(f"\n[workflow] ==== the run, priced ====")
    print(f"[workflow] Worker tokens: {usage.get('worker_tokens_in')} in, "
          f"{usage.get('worker_tokens_out')} out over "
          f"{usage.get('worker_turns')} turn(s) in "
          f"{usage.get('attempts')} attempt(s), model(s) "
          f"{', '.join(usage.get('models') or ['none'])}")
    print("[workflow] Planner tokens: none -- this run released a Task an earlier "
          "Planner turn filed, so the Planner is not billed again here (that turn "
          "is priced from its own record).")
    if cost.get("priced_models"):
        print(f"[workflow] cost: {cost['cost']} over "
              f"{len(cost['priced_models'])} priced model(s); "
              f"{cost['unpriced_tokens']} token(s) unpriced")
    else:
        print(f"[workflow] cost: no currency — config/prices.yaml prices no model, "
              f"and a price is never guessed. {cost.get('unpriced_tokens')}"
              f" token(s) of this run are unpriced.")
    if record.pull:
        print(f"[workflow] pull request #{record.pull.get('number')} is "
              f"{record.pull.get('state')!r} (merged={record.pull.get('merged')}) "
              f"on {record.pull.get('head_ref')} → {record.pull.get('base_ref')}: "
              f"{record.pull.get('html_url') or record.pull.get('queue_url')}")
    print(f"[workflow] sandboxes observed: {len(record.sandboxes)} "
          f"({', '.join(sorted({s['kind'] for s in record.sandboxes})) or 'none'})")


# --- stage 1: the Planner's Task ---------------------------------------------------


@WORKFLOW
def test_the_task_this_run_released_is_the_planners_own(workflow_run):
    """Stage 1. The Planner's Task, and nothing else.

    The run never creates a Task, and it never prompts the Planner either: it
    releases one of the Tasks the Planner-drive turn filed, chosen by a rule from every
    candidate. Two independent records say the Planner filed it — the actor on
    the row, and the ``mcp.task_created`` event ``board_mcp`` wrote when its own
    tool did the filing. A hand-written row would prove nothing, and this file
    will not do that.
    """
    record = workflow_run
    assert record.stage_reached >= 1, record.reached(1)
    task = record.task
    assert task["slug"].startswith("workflow-"), (
        f"task {task['id']} belongs to {task['slug']!r}, which is not a "
        f"temporary project; this run only releases work in one")
    assert task["created_by"] == "planner", (
        f"task {task['id']} has created_by={task['created_by']!r}: the Planner "
        f"did not file it, so this run has proved nothing about the Planner")
    filed_by_the_tool = [e for e in record.events if e["kind"] == "mcp.task_created"]
    assert filed_by_the_tool, (
        f"no mcp.task_created event for task {task['id']}: the Planner's own "
        f"board tool did not file it, whatever the actor on the row says")
    assert task["title"], "the Planner filed a Task with no title"
    assert task["acceptance"], (
        "the Planner filed a Task with no Acceptance Command; a Task requires "
        "one that writes a JUnit report to $TOMSQUAD_JUNIT")
    assert "$TOMSQUAD_JUNIT" in task["acceptance"], (
        f"the Acceptance Command does not write a JUnit report to "
        f"$TOMSQUAD_JUNIT, so no gate verdict can be read from it: "
        f"{task['acceptance']!r}")
    assert record.state_before_release == "parked", (
        f"the Planner can only create parked Tasks, and the state read "
        f"BEFORE this run released task {task['id']} was "
        f"{record.state_before_release!r}, not 'parked'. (Read after the run, this "
        f"row is {task['state']!r}, which is the run's outcome and not the "
        f"Planner's act — and the one real attempt of this run failed exactly that "
        f"way, in fifteen seconds and at no cost.)")


# --- stage 2: the human's release --------------------------------------------------


@WORKFLOW
def test_the_task_was_released_by_the_human_and_nobody_else(workflow_run):
    """Stage 2. ``tomsquad_release``, as the role that holds it, and a refusal.

    The Planner's role is refused on this very Task before the release, and the
    release is the function the panel's own route calls. The database refuses a
    direct ``UPDATE`` from the panel role too, so there is no other route.
    """
    record = workflow_run
    assert record.stage_reached >= 2, record.reached(2)
    facts = record.release
    assert facts.get("planner_refused"), (
        f"the Planner's role was ALLOWED to call tomsquad_release on task "
        f"{facts.get('task')} — it returned without an error. Release is a human "
        f"action, and a role that can do it can release work "
        f"no human ever saw")
    assert facts.get("released") is True, (
        f"tomsquad_release returned {facts.get('released')!r} for task "
        f"{facts.get('task')}: the human's own function did not release it")
    assert facts.get("state_after") in ("queued", "claimed", "building"), (
        f"after the release the Task is {facts.get('state_after')!r}; the human's "
        f"function parks nothing and claims nothing")
    assert facts.get("reclaims_after") == 0, (
        f"a Task released for the first time has {facts.get('reclaims_after')} "
        f"reclaim(s) before the builder has touched it")
    print(f"\n[workflow] release: the Planner's role was refused "
          f"({facts.get('planner_error')}); tomsquad_release as tomsquad_panel "
          f"returned true; the row reads {facts.get('state_after')!r} with claim "
          f"epoch {facts.get('claim_epoch_after')}")


# --- stage 3: the claim, atomic and fenced -----------------------------------------


@WORKFLOW
def test_the_claim_was_recorded_once_and_every_build_state_write_carried_its_epoch(
        workflow_run):
    """Stage 3. One claim, one epoch, and every build-state write fenced by it.

    What the *records* can prove is this: the Task was claimed once, the claim
    incremented the epoch, every ``attempts`` row and every ``task.transition``
    event carries that epoch, nothing was reclaimed, and no write was ever refused
    for a lost lease. Atomicity itself is ``agentctl/queue.py``'s single
    ``UPDATE … FOR UPDATE SKIP LOCKED`` statement — a property of the
    implementation, which this run exercises rather than re-proves.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    task = record.task
    claims = [e for e in record.events if e["kind"] == "claim.won"]
    transitions = [e for e in record.events if e["kind"] == "task.transition"]
    lost = [e for e in record.events if e["kind"] == "lease.lost"]

    assert claims, (
        f"task {task['id']} reached {task['state']!r} with no claim.won event: the "
        f"builder took it without the queue recording the claim.\n{last_words(record)}")
    assert len(claims) == 1, (
        f"task {task['id']} was claimed {len(claims)} times in one execution "
        f"(epochs {[c['epoch'] for c in claims]}); one Task, one attempt — a second "
        f"claim is a lease that expired, which this run did not cause and did not "
        f"expect")
    epoch = claims[0]["epoch"]
    assert task["claim_epoch"] == epoch, (
        f"the claim incremented the epoch to {epoch} but the Task row reads "
        f"{task['claim_epoch']}")
    assert task["claimed_by"], "a claimed Task with no claimant"
    assert task["reclaims"] == 0, (
        f"the reaper returned this Task {task['reclaims']} time(s); the run then "
        f"restarted, which is a different execution")
    assert {e["epoch"] for e in transitions} <= {epoch}, (
        "a build-state write carried an epoch the Task never held: "
        f"{[(e['kind'], e['epoch']) for e in transitions]}")
    assert {a["epoch"] for a in record.attempts} <= {epoch}, (
        "an attempt row carries an epoch the Task never held: "
        f"{[(a['id'], a['epoch']) for a in record.attempts]}")
    assert not lost, (
        f"{len(lost)} build-state write(s) were refused for a lost lease, so a "
        f"builder was working without its fence:\n{last_words(record)}")
    assert record.attempts, f"task {task['id']} was claimed but ran no Worker"
    print(f"\n[workflow] claim: one claim by {task['claimed_by']} at epoch {epoch}; "
          f"{len(transitions)} fenced transition(s) "
          f"{[(e['payload'].get('from'), e['payload'].get('to')) for e in transitions]}; "
          f"{len(record.attempts)} attempt row(s), none reclaimed")


# --- stage 4: the Worker image and the sealed Sandbox ------------------------------


@WORKFLOW
def test_the_worker_image_is_the_one_the_project_names(workflow_run):
    """Stage 4a. The image, derived by the builder's own function.

    ``sandbox.image_for`` is called with the project row the queue holds, so the
    tag is the one the builder must have used rather than one this test guessed.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    facts = record.image
    assert facts.get("tag"), f"no image could be derived for the project: {facts}"
    assert facts.get("present"), (
        f"the image {facts['tag']!r} the project names is not in the daemon, so no "
        f"Sandbox could have been created from it")
    from agentctl import sandbox
    assert facts["tag"] == sandbox.image_for(
        {"slug": record.task["slug"],
         "worker_image": record.task.get("worker_image")})
    print(f"\n[workflow] image: {facts['tag']} (overlay "
          f"{facts.get('overlay')!r}), built {facts.get('created', 'unknown')[:19]}")


@WORKFLOW
def test_the_image_follows_the_project_overlay_whenever_a_project_names_one(
        workflow_run):
    """Stage 4b. The rule, in both directions — and never a punishment.

    ``sandbox.image_for`` returns the base image when a project names no overlay
    and ``tomsquad-worker-<slug>:<digest>`` when it does; ``ensure_image`` builds
    only what the daemon lacks. That is the rule, and this asserts it whichever
    branch a deployment takes.

    **This deployment takes the base branch**: every project's ``worker_image`` is
    NULL, so no image is built during a run. That is said out loud rather than
    dressed up as a build — and asserted only as far as it goes. The day
    someone names an overlay, the test above starts asserting a real build and
    this one still passes. A test that failed on the day the gap was closed would
    be a test somebody deleted, and the rule would go with it.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    from agentctl import sandbox

    task, overlay = record.task, record.task.get("worker_image")
    derived = sandbox.image_for({"slug": task["slug"], "worker_image": overlay})
    if overlay:
        assert derived != sandbox.BASE_IMAGE, (
            f"project {task['slug']} names the overlay {overlay!r} but "
            f"image_for still returned the base image")
        assert derived.startswith(f"tomsquad-worker-{task['slug']}:"), (
            f"the overlay image is not content-addressed per project: {derived!r}")
    else:
        assert derived == sandbox.BASE_IMAGE
    assert record.image.get("tag") == derived, (
        f"the run used {record.image.get('tag')!r} but the project derives "
        f"{derived!r}")
    assert record.image.get("present"), f"the image {derived!r} is not in the daemon"
    print(f"\n[workflow] image: project {task['slug']} names overlay "
          f"{overlay!r}; image_for derives {derived}"
          + ("" if overlay else
             " -- the base, because no project in this deployment names an "
             "overlay, so ensure_image found it present and THIS RUN BUILT NO "
             "IMAGE"))


@WORKFLOW
def test_every_sandbox_of_the_run_was_sealed(workflow_run):
    """Stage 4c. Every Sandbox the run made, sealed — and the claim is split.

    No network, no host mount, a read-only root, no capabilities, no privilege
    escalation, a non-root user, no credential in the environment, and no ``.git``
    in the workspace.

    Two pieces of evidence, and they are not interchangeable. The **request** is
    the argv every Sandbox in this system is created from, so the seal is a fact
    about the run whether or not anyone watched it. The **observation** is what
    the daemon built, readable only while a container lives — this deployment's
    Worker containers live 0.7 s against a 1.5 s sampler, so they are usually
    missed. A run that observed nothing is therefore sealed and *uncorroborated*,
    which is what this now says, and a container that WAS read and disagrees with
    the request is a breach, which this also says.
    """
    from agentctl.sandbox import Limits, create_argv

    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)

    image = (record.image or {}).get("tag") or ""
    request = seal_breaches(create_argv(
        image, f"tsq-worker-{record.task['id']}",
        {"tomsquad.task": str(record.task["id"])}, Limits()))
    verdict = sealing_verdict(record.sandboxes, request_breaches=request)
    assert verdict["sealed"], (
        f"a Sandbox this run created is not sealed:\n  "
        + "\n  ".join(verdict["breaches"])
        + f"\n  observed: {verdict['observed']}, unobserved: {verdict['unobserved']}\n"
          f"{last_words(record)}")

    from agentctl import config
    secrets = {s for s in config.secret_values() if s and len(s) > 3}
    for entry in record.sandboxes:
        if not entry["facts"] or not secrets:
            continue
        leaked = [name for name in entry["facts"].get("env_names") or []
                  if any(s in name for s in secrets)]
        assert not leaked, f"{entry['name']} was given {leaked} in its environment"

    print(f"\n[workflow] Sandbox seal: proved by the request; corroborated by "
          f"{verdict['corroborated']}"
          + (f"; {verdict['unobserved']} seen but destroyed before they could be "
             f"read ({', '.join(verdict['unread'])})" if verdict["unread"] else ""))


# --- stage 5: the model, and what the run cost --------------------------------------


@WORKFLOW
def test_the_model_was_asked_and_answered_and_the_tokens_are_recorded(workflow_run):
    """Stage 5. A real model, really asked, with its own accounting.

    The tokens are the ``attempts`` rows' own columns — what the loop counted,
    not what a model claimed about its own work. The Planner filed this Task in
    its own turn and is not billed again here.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    usage = record.usage
    assert usage["worker_tokens_in"] > 0 and usage["worker_tokens_out"] > 0, (
        f"no Worker attempt recorded any tokens: {record.attempts}\n"
        f"{last_words(record)}")
    assert usage["worker_turns"] > 0, "the model was asked but never answered"
    assert usage["models"], "no attempt recorded which model answered"


@WORKFLOW
def test_the_cost_of_the_run_is_printed_and_never_guessed(workflow_run):
    """Stage 5b. The price, from the deployment's own file, or the reason there is none.

    ``config/prices.yaml`` prices only the models it names a source for; for
    any other the honest answer is a token count with no currency. A price invented here would
    be the most expensive lie in the suite.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    from agentctl import cost as costing
    priced = costing.load_prices()
    if priced:
        assert record.cost.get("cost"), (
            f"prices are configured for {sorted(priced)} but the run produced no "
            f"cost: {record.cost}")
    else:
        assert record.cost.get("unpriced_tokens"), (
            "config/prices.yaml prices no model, and the run recorded no tokens "
            "either, so its cost is unknown rather than zero")
    print(f"\n[workflow] cost: {record.cost}")


# --- stage 6: the gate, read from a JUnit report -----------------------------------


@WORKFLOW
def test_the_gate_read_its_verdict_from_a_junit_report(workflow_run):
    """Stage 6. Red then green, from the counts the Scheduler recorded.

    Red is at least one test and at least one failure
    or error; green is exit zero, no failure, no error, and at least as many tests
    as the red run recorded. Both come off the attempt rows, which the Scheduler
    fills from the JUnit report — never from a model's claim about its own work.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    types = {stage[1]: stage[2] for stage in record.stages}
    by_stage = {}
    for attempt in record.attempts:
        by_stage.setdefault(attempt["stage_id"], []).append(attempt)

    def passing(kind):
        """The attempt that passed the gate of the Stage of this kind."""
        for stage in record.stages:
            if types.get(stage[1]) != kind:
                continue
            for attempt in by_stage.get(stage[0], []):
                if attempt["outcome"] == "pass":
                    return attempt
        return None

    red = passing("test")
    green = passing("implementation")
    assert red, (
        f"no test Stage reached a passing gate, so there is no red verdict to read "
        f"and nothing was frozen. The run's attempts: "
        f"{[(a['id'], a['outcome'], a['reason']) for a in record.attempts]}\n"
        f"{last_words(record)}")
    assert red["tests_total"] is not None and red["tests_total"] >= 1, (
        f"the red run recorded {red['tests_total']} tests: a gate that ran nothing "
        f"is not a red gate")
    assert (red["tests_failed"] or 0) + (red["tests_errors"] or 0) >= 1, (
        f"the red run recorded {red['tests_total']} test(s) and no failure or "
        f"error: the tests passed before the implementation existed, so the gate "
        f"proved nothing")
    assert green, (
        f"no implementation Stage reached a passing gate. The run's attempts: "
        f"{[(a['id'], a['outcome'], a['exit_code'], a['reason']) for a in record.attempts]}\n"
        f"{last_words(record)}")
    assert green["exit_code"] == 0, (
        f"the green verdict came with exit code {green['exit_code']!r}; red and "
        f"green are read from a JUnit report (AGENTS.md §5), and "
        f"tests {green['tests_total']} total / {green['tests_failed']} failed / "
        f"{green['tests_errors']} error(s) / {green['tests_skipped']} skipped")
    assert (green["tests_failed"] or 0) == 0 and (green["tests_errors"] or 0) == 0, (
        f"the green run recorded {green['tests_failed']} failure(s) and "
        f"{green['tests_errors']} error(s)")
    assert green["tests_total"] >= red["tests_total"], (
        f"the green run recorded {green['tests_total']} tests and the red run "
        f"{red['tests_total']}: a Task that lost tests cannot be green")
    acceptance = [e for e in record.events if e["kind"] == "gate.acceptance"]
    assert acceptance, (
        f"the gate ran but recorded no gate.acceptance event, so the verdict this "
        f"test read did not come from the Scheduler's own run")
    print(f"\n[workflow] gate: red = {red['tests_total']} test(s), "
          f"{(red['tests_failed'] or 0) + (red['tests_errors'] or 0)} failure(s) or "
          f"error(s), exit {red['exit_code']}; green = {green['tests_total']} test(s), "
          f"0 failure(s), 0 error(s), exit {green['exit_code']}; "
          f"{len(acceptance)} acceptance event(s)")


# --- stage 7: the pull request -------------------------------------------------------


@WORKFLOW
def test_exactly_one_pull_request_is_open_on_the_tasks_own_branch(workflow_run):
    """Stage 7. One pull request, on the Task's own branch, and **open**.

    Read from the forge (the one deciding read) and cross-checked against
    the queue's own ``pr_number``. A draft is a failure too: every
    Task gets exactly one pull request, and a draft carries a Failure Report.
    """
    record = workflow_run
    assert record.stage_reached >= 3, record.reached(3)
    pull = record.pull
    assert pull, (
        f"task {record.task['id']} ended {record.task['state']!r} with no pull "
        f"request number. Every Task ends in exactly one pull request.\n"
        f"{last_words(record)}")
    assert not pull.get("error"), f"the pull request could not be read: {pull['error']}"
    assert pull["state"] == "open", (
        f"pull request #{pull['number']} is {pull['state']!r}"
        + (" (and MERGED — this suite must never merge anything)"
           if pull.get("merged") else "")
        + f"; a failed Task's draft pull request is a failure, not this stage's pass")
    assert not pull.get("merged"), (
        f"pull request #{pull['number']} is MERGED. main is user-merge "
        f"only, and this run's own acceptance is that nothing merged")
    assert not pull.get("draft"), (
        f"pull request #{pull['number']} is a draft, which means the run failed and "
        f"opened it with a Failure Report")
    assert pull["head_ref"] == record.task["branch"], (
        f"the pull request's head is {pull['head_ref']!r} and the Task's branch is "
        f"{record.task['branch']!r}")
    assert pull["base_ref"] == record.task["default_branch"], (
        f"the pull request's base is {pull['base_ref']!r}, not the project's "
        f"default branch {record.task['default_branch']!r}")
    assert pull.get("on_branch") == [pull["number"]], (
        f"pull requests {pull.get('on_branch')} are open on the Task's branch; "
        f"there must be exactly one")


# --- stage 8: the end state ----------------------------------------------------------


@WORKFLOW
def test_the_task_ends_in_the_state_a_successful_run_ends_in(workflow_run):
    """Stage 8. ``reviewing``: a pull request open, waiting for the human's merge.

    The lifecycle table gives ``reviewing → done`` to the reconciler when a pull
    request is merged. A merge is forbidden here, so ``done`` is a failure, not a
    finish line.
    """
    record = workflow_run
    assert record.stage_reached >= 8, (
        f"the run never settled: {record.stopped_because}\n{last_words(record)}")
    state = record.task["state"]
    assert state == "reviewing", (
        f"task {record.task['id']} ended {state!r}"
        + (f" with failure_reason {record.task['failure_reason']!r}"
           if record.task.get("failure_reason") else "")
        + ". A run of the system's own shape that does not end in an open pull "
          "request is a real result, reported as one.\n" + last_words(record))
    assert record.task["pr_number"], "a reviewing Task with no pull request"


@WORKFLOW
def test_nothing_merged_and_the_manager_repository_was_not_written(workflow_run, queue):
    """The two invariants that outlive the run: no merge, and no stray writes.

    Every attempt this run created belongs to this Task, and the only project it
    added is the temporary one. The manager repository's own paths are hashed by
    the suite's autouse fixture; this asserts the queue side.
    """
    record = workflow_run
    assert record.stage_reached >= 1, record.reached(1)
    with queue() as connection:
        new_attempts = connection.execute(
            "SELECT count(*) FROM attempts WHERE id > %s",
            (record.attempts_before,)).fetchone()[0]
        newest = connection.execute(
            "SELECT coalesce(max(id), 0) FROM attempts").fetchone()[0]
        mine = len([a for a in record.attempts])
        projects = connection.execute(
            "SELECT count(*) FROM projects").fetchone()[0]
        merged = connection.execute(
            "SELECT count(*) FROM events WHERE kind = 'merge.merged' AND id > %s"
            " AND (task_id = %s OR task_id IS NULL)",
            (record.events_before, record.task["id"])).fetchone()[0]
    assert new_attempts == mine, (
        f"the run created {new_attempts} attempt rows and {mine} of them belong to "
        f"task {record.task['id']}: this suite wrote to a Task it does not own")
    assert projects == record.projects_before, (
        f"the projects table went from {record.projects_before} to {projects}; "
        f"this run creates no project at all — it releases a Task in one the "
        f"Planner-drive run left behind, and the teardown stays opt-in")
    assert merged == 0, (
        f"{merged} merge event(s) were recorded. main is user-merge only "
        f"and no agent merges by any route")


@WORKFLOW
def test_nothing_outside_this_task_and_its_project_was_written(workflow_run, queue):
    """The run's entire footprint in the manager's own tables.

    Two kinds of write are allowed and no others: rows about the Task this run
    released, and rows about that Task's project. So every attempt and every event
    created after the run began must name this Task, and every OTHER task must be
    byte for byte what it was before — same state, same claim epoch, same pull
    request. The manager's files are hashed by the suite's autouse fixture; this is the
    queue half of the same promise.
    """
    record = workflow_run
    assert record.stage_reached >= 1, record.reached(1)
    task_id = record.task["id"]
    with queue() as connection:
        stray_attempts = connection.execute(
            "SELECT a.id, a.task_id FROM attempts a"
            " WHERE a.id > %s AND a.task_id <> %s ORDER BY a.id",
            (record.attempts_before, task_id)).fetchall()
        other_task_events = connection.execute(
            "SELECT e.id, e.kind, e.task_id FROM events e"
            " WHERE e.id > %s AND e.task_id IS NOT NULL AND e.task_id <> %s"
            " ORDER BY e.id", (record.events_before, task_id)).fetchall()
        unattributed = connection.execute(
            "SELECT count(*) FROM events WHERE id > %s AND task_id IS NULL",
            (record.events_before,)).fetchone()[0]
        now = {row[0]: (row[1], row[2], row[3]) for row in connection.execute(
            "SELECT id, state, claim_epoch, pr_number FROM tasks").fetchall()}

    assert not stray_attempts, (
        f"the run wrote {len(stray_attempts)} attempt row(s) naming a task other "
        f"than {task_id}: {stray_attempts[:5]}. A run of one Task writes about one "
        f"Task.")
    assert not other_task_events, (
        f"the run wrote {len(other_task_events)} event(s) about another task: "
        f"{other_task_events[:5]}")
    moved = {tid: (record.tasks_before.get(tid), after)
             for tid, after in now.items()
             if tid != task_id and record.tasks_before.get(tid) != after}
    assert not moved, (
        f"{len(moved)} task(s) other than {task_id} changed while the run went on: "
        f"{dict(list(moved.items())[:5])}")
    print(f"\n[workflow] footprint: {len(now) - 1} other task(s) unchanged; "
          f"{unattributed} event(s) with no task of their own (the scheduler's own "
          f"bookkeeping, named here rather than assumed harmless)")


# --- the run's own record -------------------------------------------
#
# These four cases are here, in this module, rather than in a file of their own,
# and that is a constraint of pytest rather than a preference. A fixture defined
# in a test module is visible **only inside that module**: neither a conftest
# fixture nor another module's fixture can resolve `workflow_run`. Two ways round
# it, both refused:
#
#   * a conftest fixture asking for the run — "fixture 'workflow_run' not found",
#     *after* the run has already released a Task and spent real time;
#   * importing the fixture into another module — the same session-scoped fixture
#     under a second definition, which pytest executes **again**, releasing a
#     second Task and writing a second record.
#
# So the record's *shape and place* live in `conftest.py` (`build_record`,
# `record_path` — one owner per statement) and the writing lives here,
# in the only place that can see the run. A record
# built from the run's own rows is what these do.

def _by_path(name: str, relative: str):
    """Load a module by its path, for an import no search path covers.

    `import conftest` would collide with `tests/conftest.py` — the very thing
    pytest makes ambiguous — so the module is named by its file.
    """
    import importlib.util
    from pathlib import Path

    target = Path(__file__).resolve().parents[2] / relative
    spec = importlib.util.spec_from_file_location(name, target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _planner_tokens(counted):
    """The Planner's own accounting, read by **what its names say**, not by their spelling.

    TPH records each model answer's tokens on its own ``planner_events`` row,
    so the counts arrive as ``prompt_tokens`` and
    ``completion_tokens`` — this repository's vocabulary, unlike the erased
    provider's camelCase the earlier harness reported. The three figures a human
    reads are still picked by the part of a key that says what it is, so neither
    spelling is required. A key list this cannot make sense of prints itself,
    once, and the document carries blanks that say so rather than zeros nobody
    measured.
    """
    items = [(str(key).lower(), value) for key, value in (counted or {}).items()
             if isinstance(value, (int, float)) and not isinstance(value, bool)]

    def take(*words, without=()):
        for low, value in items:
            if any(word in low for word in without):
                continue
            if all(word in low for word in words):
                return value
        return None

    # Input tokens are read in preference order, and the exclusion is spelled out
    # rather than guessed: one measured harness's key was
    # `uncachedInputTokens`, which **contains** the word "cache" — an exclusion
    # of "cache" alone throws away the only key that means "tokens in", and the
    # document prints "not reported by this stack" beside a number the stack did
    # report.
    uncached = take("input", "uncached", without=("cacheread", "cachewrite"))
    if uncached is None:
        uncached = take("input", without=("cacheread", "cachewrite", "total"))
    if uncached is None:
        uncached = take("input", without=("cacheread", "cachewrite"))
    return {"uncached_input_tokens": uncached,
            "output_tokens": take("output"),
            "cache_read_tokens": take("cacheread") or take("cache")}


def _record_of(run, project, queue, *, prompt=None, turn=None, usage_of=None):
    """Build the run's record and write it to the record's own path.

    Three facts the run itself did not gather, read here from the same run's own
    evidence — never invented:

    * **the endpoint refusal's classification.** `read_events` filters to the
      kinds the run watches and an endpoint refusal is not one of them, so the
      first document printed `{}` beside a composed reason string: a claim of two
      facts holding one.
    * **the Planner's own spend** — the prompt's hash and length, the one turn, and
      the token counts TPH's own session rows record. This is the Planner's cost, and it
      belongs in the record *beside* the run's cost, never summed with it.
    * **nothing else.** Every other row is the run's.
    """
    conftest = _by_path("workflow_conftest", "tests/workflow/conftest.py")
    task_id = (run.task or {}).get("id")

    refusals = {}
    if task_id:
        with queue() as connection:
            row = connection.execute(
                "SELECT payload FROM events WHERE task_id = %s"
                " AND kind = 'scheduler.endpoint_refused' ORDER BY id LIMIT 1",
                (task_id,)).fetchone()
        if row:
            payload = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
            refusals = {"reason": payload.get("reason"),
                        "profile": payload.get("profile")}

    planner, usage = {}, {}
    if prompt is not None:
        import hashlib

        text = prompt.get("text") or ""
        planner = {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                   "chars": len(text), "turns": 1 if turn else 0}
        # Which Tasks that one turn had filed, read from the run's own candidate
        # list — the Planner's parked Tasks in a temporary project that this run
        # weighed before it chose one. Not a wall-clock query: `RunRecord.started`
        # is monotonic, and inventing a start time to filter on would be a guess
        # about which Tasks a turn filed.
        planner["tasks_filed"] = [row["id"] for row in (run.candidates or [])
                                  if row.get("id")]
        if turn:
            read = (usage_of or (lambda _session: {}))(turn.get("session_id"))
            counted = (read or {}).get("usage") or {}
            usage = _planner_tokens(counted)
            if counted and not any(usage.values()):
                print(f"\n[workflow] this session's accounting carries "
                      f"{sorted(counted)} — none of which names a figure this "
                      f"document would print, so it prints none")

    record = conftest.build_record(run, project, prompt=planner, usage=usage,
                                   refusals=refusals)
    path = conftest.record_path()
    path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    print(f"\n[workflow] the run record: {path}")
    return path


class TestTheRunLeftARecord:
    """The run left evidence a recorder can render.

    Four claims, and none of them is "the suite passed":

    * the record exists and carries every key the recorder reads;
    * the Task it names was filed by the **Planner**, and nothing else may file one;
    * every attempt in it is a row the queue actually holds;
    * nothing in it has the shape of a credential or an address.

    ``@WORKFLOW`` on the class, as on every case above: this module marks case by
    case rather than module-wide, and a class that forgets is **deselected** by
    ``-m live`` — a test that never runs reports nothing.
    """

    @pytest.fixture(scope="session")
    def record_file(self, workflow_run, temporary_project, queue, planner_prompt,
                    planner_turn, session_usage):
        return _record_of(workflow_run, temporary_project, queue,
                          prompt=planner_prompt, turn=planner_turn,
                          usage_of=session_usage)

    @WORKFLOW
    def test_the_record_is_there_and_carries_every_key_the_recorder_reads(
            self, record_file):
        assert record_file.is_file(), (
            f"the run left no record at {record_file}: the document would be "
            "evidence of a run that left nothing")

        record = json.loads(record_file.read_text(encoding="utf-8"))

        for key in ("schema", "recorded_at", "outcome", "project", "planner",
                    "task", "release", "claim", "image", "sampler", "attempts",
                    "gate", "pull_request", "usage", "cost", "timings"):
            assert key in record, f"the record has no {key!r} for the recorder to read"
        assert record["schema"] == 1
        assert record["task"]["id"], "the record names no Task"

    @WORKFLOW
    def test_the_task_was_filed_by_the_planner(self, record_file):
        record = json.loads(record_file.read_text(encoding="utf-8"))

        assert record["task"]["created_by"] == "planner", (
            f"the record's Task was filed by {record['task']['created_by']!r}, and "
            "the Planner is the only thing that may file one. "
            "A run that wrote its own Task would prove nothing.")

    @WORKFLOW
    def test_every_attempt_in_it_is_a_row_the_queue_holds(self, record_file, queue):
        record = json.loads(record_file.read_text(encoding="utf-8"))
        task_id = record["task"]["id"]

        with queue() as connection:
            rows = connection.execute(
                "SELECT attempt_no, outcome, duration_ms, tokens_in, tokens_out, "
                "tests_total, exit_code FROM attempts WHERE task_id = %s"
                " ORDER BY attempt_no", (task_id,)).fetchall()
            claims = connection.execute(
                "SELECT count(*) FROM events WHERE task_id = %s AND kind = 'claim.won'",
                (task_id,)).fetchone()[0]

        assert len(record["attempts"]) == len(rows), (
            f"the record carries {len(record['attempts'])} attempt(s) and the queue "
            f"holds {len(rows)}: evidence is recorded from the run, never typed")
        for recorded, row in zip(record["attempts"], rows):
            assert (recorded["n"], recorded["outcome"], recorded["duration_ms"],
                    recorded["tokens_in"], recorded["tokens_out"],
                    recorded["tests_total"], recorded["exit_code"]) == tuple(row), (
                f"the record's attempt {recorded['n']} is not the queue's row {row}")
        assert record["claim"]["events"] == claims, (
            "the record's claim count is not the queue's: one claim, or the fence "
            "is not the fence (AGENTS.md §4)")
