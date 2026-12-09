"""agentctl/deploys.py — the deploy record: targets, requests and jobs, as files.

A deploy restarts the database and the panel, and a failed one may put the
database back from a backup. So nothing a deploy says about itself is kept in
the queue: a row written there would disappear with the restore it describes,
and could not be read while the panel that shows it is the thing restarting.
The record is a directory in the deployment's folder instead:

    deploys/requests/<id>.json   what the panel asks for; the runner takes it
    deploys/jobs/<id>/state.json one deploy: its steps, as they happen
    deploys/jobs/<id>/log.txt    every command it ran, and what it printed
    deploys/audit.jsonl          who asked for what, appended and never edited
    deploys/targets.json         the targets, as the panel may know them
    deploys/refs.json            the branches and commits a deploy can name

Two processes meet here and neither calls the other. The **panel** validates a
request and writes it; it reads jobs and never runs one. The **runner**
(`scripts/deploy.py`, on the host) takes requests, runs them and writes jobs.
This module is the format both read, so it imports nothing but the standard
library — the runner runs before any image exists — and it runs no command.

The targets themselves are the owner's file, `deploy-targets.yaml` beside this
directory, which the panel cannot write. The runner publishes the part of it a
person choosing a target needs (:meth:`Target.public`); an SSH host and a path
on the server stay where they are.
"""
# debug: exempt — pure functions over files; the route that calls them emits

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

#: The Compose project the committed file names. A target with this project is
#: deployed with the file as it is; any other is renamed whole first.
BASE_PROJECT = "tomsquad"

#: The services whose ports the Compose file publishes on the host. A target
#: with its own project names one host port for each, and no two targets on a
#: host may name the same one.
PUBLISHED = ("forgejo", "panel", "board-mcp")

#: The steps of a deploy, in order: the key the record uses and the words a
#: person reads. ``rollback`` is not among them — it is appended when one runs.
STEPS = (
    ("prepare", "Commit resolved, checkout clean"),
    ("ci", "CI status of the commit"),
    ("e2e", "Stack and e2e tiers, in a throwaway"),
    ("drain", "Builder drained, running Tasks finished"),
    ("backup", "Queue database backed up"),
    ("checkout", "Commit checked out"),
    ("up", "Stack brought up, bootstrap exited 0"),
    ("health", "Health check"),
    ("resume", "Builder released"),
)
ROLLBACK = ("rollback", "Rolled back to the previous commit")

#: The options a request may carry, and the step each one skips.
OPTIONS = {"skip_ci": "ci", "skip_e2e": "e2e"}

#: A job's states. ``rolled_back`` is a failed deploy whose target is back on
#: the commit it had; ``rollback_failed`` is the one that needs a person.
QUEUED, RUNNING = "queued", "running"
SUCCEEDED, FAILED, CANCELLED = "succeeded", "failed", "cancelled"
ROLLED_BACK, ROLLBACK_FAILED = "rolled_back", "rollback_failed"
FINAL = (SUCCEEDED, FAILED, CANCELLED, ROLLED_BACK, ROLLBACK_FAILED)
STATES = (QUEUED, RUNNING) + FINAL

#: A step's states.
PENDING, DONE, SKIPPED = "pending", "done", "skipped"

#: The kinds of request the runner answers.
DEPLOY, REFRESH = "deploy", "refresh"

_TARGET = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_PROJECT = re.compile(r"^tomsquad(-[a-z0-9][a-z0-9-]{0,30})?$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_SSH = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$")
_OVERLAY = re.compile(r"^compose\.[a-z0-9][a-z0-9-]{0,31}\.yml$")
_SLICE = re.compile(r"^tomsquad-[a-z0-9][a-z0-9-]{0,30}\.slice$")
_ID = re.compile(r"^\d{8}-\d{6}-[a-z][a-z0-9-]{0,31}-[0-9a-f]{4}$")

#: How many lines of a job's log the panel is handed.
TAIL_LINES = 60


class Refused(ValueError):
    """A targets file, a request or an id that is not what it has to be."""


def stamp(at: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


# --- the targets ------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """One environment: where it lives and what a deploy to it may leave out.

    ``root`` holds the checkout (``public_tommys_squad``), the deployment
    folder beside it and the backups. ``project`` is its Compose project —
    every container, network, volume and image of the target carries it.
    ``ssh`` is the host the target is on when that is not this machine.
    ``protected`` is the live target: no step may be skipped and a request has
    to repeat its name. A project of its own may add ``overlays`` (Compose
    files of the checkout, such as ``compose.local.yml``), start their
    ``profiles`` with the rest, and run every container — the Sandboxes too —
    in one systemd ``slice`` that bounds them all.
    """

    name: str
    root: Path
    project: str
    ssh: str = ""
    ports: dict = field(default_factory=dict)
    domains: dict = field(default_factory=dict)
    protected: bool = False
    may_skip: tuple = ()
    drain_timeout_s: int = 1800
    overlays: tuple = ()
    profiles: tuple = ()
    slice: str = ""

    @property
    def checkout(self) -> Path:
        return self.root / "public_tommys_squad"

    @property
    def folder(self) -> Path:
        return self.root / "tommys_squad.deploy"

    @property
    def backups(self) -> Path:
        return self.root / "backups"

    @property
    def isolated(self) -> bool:
        """Whether the Compose file is renamed before it is used."""
        return self.project != BASE_PROJECT

    @property
    def compose_file(self) -> Path:
        return self.root / "compose.json"

    @property
    def database(self) -> str:
        """The database name the target's ``.env`` has to carry.

        The builder sweeps Sandboxes by this name, so two environments with
        one name on one host would remove each other's.
        """
        return self.project.replace("-", "_")

    def public(self) -> dict:
        """What the panel may know: enough to choose a target, and no path."""
        return {"name": self.name, "project": self.project,
                "protected": self.protected, "may_skip": list(self.may_skip),
                "domains": dict(self.domains), "remote": bool(self.ssh)}


def _target(name, raw) -> Target:
    if not isinstance(name, str) or not _TARGET.match(name):
        raise Refused(f"a target's name is lower-case letters, digits and"
                      f" hyphens, got {name!r}")
    if not isinstance(raw, dict):
        raise Refused(f"target {name}: a mapping is expected")
    unknown = sorted(set(raw) - {"root", "project", "ssh", "ports", "domains",
                                 "protected", "may_skip", "drain_timeout_s",
                                 "overlays", "profiles", "slice"})
    if unknown:
        raise Refused(f"target {name}: unknown key {unknown[0]!r}")
    root = raw.get("root")
    if not isinstance(root, str) or not root.startswith("/") or ".." in root:
        raise Refused(f"target {name}: `root` is an absolute path")
    project = raw.get("project")
    if not isinstance(project, str) or not _PROJECT.match(project):
        raise Refused(f"target {name}: `project` is `{BASE_PROJECT}` or"
                      f" `{BASE_PROJECT}-<name>`, got {project!r}")
    ssh = raw.get("ssh") or ""
    if ssh and (not isinstance(ssh, str) or not _SSH.match(ssh)):
        raise Refused(f"target {name}: `ssh` is `user@host`, got {ssh!r}")
    protected = raw.get("protected", False)
    if not isinstance(protected, bool):
        raise Refused(f"target {name}: `protected` is true or false")
    may_skip = raw.get("may_skip") or []
    steps = sorted(OPTIONS.values())
    if (not isinstance(may_skip, list)
            or any(step not in steps for step in may_skip)):
        raise Refused(f"target {name}: `may_skip` lists some of {steps}")
    if protected and may_skip:
        raise Refused(f"target {name}: a protected target skips no step")
    ports = raw.get("ports") or {}
    if not isinstance(ports, dict) or any(
            isinstance(port, bool) or not isinstance(port, int)
            or not 1024 <= port <= 65535 for port in ports.values()):
        raise Refused(f"target {name}: `ports` maps a service to a host port"
                      f" between 1024 and 65535")
    if project == BASE_PROJECT and ports:
        raise Refused(f"target {name}: the project `{BASE_PROJECT}` is deployed"
                      f" with the Compose file as committed, whose ports come"
                      f" from its own .env — leave `ports` out")
    if project != BASE_PROJECT and sorted(ports) != sorted(PUBLISHED):
        raise Refused(f"target {name}: a project of its own names one host port"
                      f" for each of {', '.join(PUBLISHED)}")
    domains = raw.get("domains") or {}
    if not isinstance(domains, dict) or any(
            key not in ("panel", "forgejo") or not isinstance(value, str)
            or not _DOMAIN.match(value) for key, value in domains.items()):
        raise Refused(f"target {name}: `domains` names a host name for `panel`"
                      f" and one for `forgejo`")
    overlays = raw.get("overlays") or []
    if not isinstance(overlays, list) or any(
            not isinstance(entry, str) or not _OVERLAY.match(entry)
            for entry in overlays):
        raise Refused(f"target {name}: `overlays` names Compose files of the"
                      f" checkout, `compose.<name>.yml`")
    profiles = raw.get("profiles") or []
    if not isinstance(profiles, list) or any(
            not isinstance(entry, str) or not _TARGET.match(entry)
            or entry == "tools" for entry in profiles):
        raise Refused(f"target {name}: `profiles` names Compose profiles to start"
                      f" with the stack (`tools` is never one)")
    slice_ = raw.get("slice") or ""
    if slice_ and (not isinstance(slice_, str) or not _SLICE.match(slice_)):
        raise Refused(f"target {name}: `slice` is a systemd slice of its own,"
                      f" `tomsquad-<name>.slice`")
    if project == BASE_PROJECT and (overlays or profiles or slice_):
        raise Refused(f"target {name}: the project `{BASE_PROJECT}` is deployed"
                      f" with the Compose file as committed — overlays, profiles"
                      f" and a slice are for a project of its own")
    timeout = raw.get("drain_timeout_s", 1800)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
        raise Refused(f"target {name}: `drain_timeout_s` is a number of seconds")
    return Target(name=name, root=Path(root), project=project, ssh=ssh,
                  ports=dict(ports), domains=dict(domains), protected=protected,
                  may_skip=tuple(may_skip), drain_timeout_s=timeout,
                  overlays=tuple(overlays), profiles=tuple(profiles),
                  slice=slice_)


def _ci(raw) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused("`ci` is a mapping")
    unknown = sorted(set(raw) - {"kind", "url", "repository", "token_file", "wait_s"})
    if unknown:
        raise Refused(f"ci: unknown key {unknown[0]!r}")
    kind = raw.get("kind", "forgejo")
    if kind not in ("forgejo", "github"):
        raise Refused("ci: `kind` is `forgejo` or `github`")
    repository = raw.get("repository")
    if not isinstance(repository, str) or not re.match(
            r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$", repository):
        raise Refused("ci: `repository` is `owner/name`")
    url = raw.get("url") or ("https://api.github.com" if kind == "github" else "")
    if not isinstance(url, str) or not re.match(r"^https?://[^\s]+$", url):
        raise Refused("ci: `url` is the address the CI's forge answers on")
    token_file = raw.get("token_file") or ""
    if not isinstance(token_file, str) or (token_file and not token_file.startswith("/")):
        raise Refused("ci: `token_file` is an absolute path")
    wait = raw.get("wait_s", 1800)
    if isinstance(wait, bool) or not isinstance(wait, int) or wait < 0:
        raise Refused("ci: `wait_s` is a number of seconds")
    return {"kind": kind, "url": url.rstrip("/"), "repository": repository,
            "token_file": token_file, "wait_s": wait}


def parse_targets(document) -> tuple[dict, dict | None]:
    """``(targets by name, the CI to ask or None)`` from the owner's file.

    Refused as a whole when two targets on one host would share anything: a
    root, a Compose project or a published port. A file that parses is a file
    whose targets cannot reach into each other.
    """
    if not isinstance(document, dict):
        raise Refused("the targets file is a mapping with `targets:`")
    unknown = sorted(set(document) - {"targets", "ci"})
    if unknown:
        raise Refused(f"unknown key {unknown[0]!r} — `targets` and `ci` are the two")
    raw = document.get("targets")
    if not isinstance(raw, dict) or not raw:
        raise Refused("`targets` names at least one target")
    targets = {name: _target(name, entry) for name, entry in raw.items()}
    for kind, value in (("root", lambda t: str(t.root)),
                        ("project", lambda t: t.project)):
        seen: dict = {}
        for target in targets.values():
            key = (target.ssh, value(target))
            if key in seen:
                raise Refused(f"targets {seen[key]} and {target.name} share the"
                              f" {kind} {key[1]}")
            seen[key] = target.name
    taken: dict = {}
    for target in targets.values():
        for port in target.ports.values():
            key = (target.ssh, port)
            if key in taken and taken[key] != target.name:
                raise Refused(f"targets {taken[key]} and {target.name} publish"
                              f" the same port {port}")
            if key in taken:
                raise Refused(f"target {target.name} publishes port {port} twice")
            taken[key] = target.name
    return targets, _ci(document.get("ci"))


def load_targets(path) -> tuple[dict, dict | None]:
    """Read the owner's targets file. YAML, so this one function needs PyYAML."""
    import yaml

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise Refused(f"no targets file at {path}: {error.strerror}") from None
    try:
        return parse_targets(yaml.safe_load(text))
    except yaml.YAMLError as error:
        raise Refused(f"{path} is not YAML: {error}") from None


# --- a request -----------------------------------------------------------------------


def checked_id(value) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise Refused(f"{value!r} is not a deploy's id")
    return value


def new_id(target: str, at: float | None = None) -> str:
    return (time.strftime("%Y%m%d-%H%M%S", time.gmtime(at))
            + f"-{target}-{secrets.token_hex(2)}")


def request(targets: dict, *, target, ref, options=None, confirm="",
            actor="", attested="", at: float | None = None) -> dict:
    """A deploy request that may be filed, or :class:`Refused`.

    ``targets`` maps a name to what :meth:`Target.public` answers, so the panel
    validates against exactly what it was told. The rules are the same wherever
    a request comes from: the target exists; the ref is a branch name or a
    commit and cannot be read as an option; an option is one the target allows;
    and a protected target takes none and has to be named a second time.
    """
    known = targets.get(target) if isinstance(target, str) else None
    if known is None:
        raise Refused(f"there is no target {target!r}")
    if not isinstance(ref, str) or not _REF.match(ref) or ".." in ref:
        raise Refused("the ref is a branch name or a commit")
    options = dict(options or {})
    unknown = sorted(set(options) - set(OPTIONS))
    if unknown:
        raise Refused(f"unknown option {unknown[0]!r}")
    chosen = {}
    for option, step in OPTIONS.items():
        value = options.get(option, False)
        if not isinstance(value, bool):
            raise Refused(f"`{option}` is true or false")
        if value and known["protected"]:
            raise Refused(f"{target} is protected: no step of a deploy to it"
                          f" is skipped")
        if value and step not in known["may_skip"]:
            raise Refused(f"{target} does not allow `{option}`")
        chosen[option] = value
    if known["protected"] and confirm != target:
        raise Refused(f"{target} is protected: repeat its name to confirm")
    if not isinstance(actor, str) or not actor.strip():
        raise Refused("a request names who asks")
    return {"id": new_id(target, at), "kind": DEPLOY, "target": target,
            "ref": ref, "options": chosen, "requested_by": actor.strip()[:80],
            "requested_at": stamp(at), "attested": str(attested or "")[:300]}


def refresh_request(actor: str, at: float | None = None) -> dict:
    """Ask the runner to publish the targets and the refs again."""
    return {"id": new_id("refresh", at), "kind": REFRESH,
            "requested_by": str(actor)[:80], "requested_at": stamp(at)}


# --- a job ---------------------------------------------------------------------------


def new_job(asked: dict) -> dict:
    """The record a deploy starts from: every step still to come."""
    return {
        "id": asked["id"], "target": asked["target"], "ref": asked["ref"],
        "commit": "", "options": dict(asked.get("options") or {}),
        "requested_by": asked.get("requested_by", ""),
        "requested_at": asked.get("requested_at", ""),
        "attested": asked.get("attested", ""),
        "state": QUEUED, "started_at": None, "finished_at": None, "error": "",
        "steps": [{"key": key, "title": title, "state": PENDING,
                   "started_at": None, "finished_at": None, "detail": ""}
                  for key, title in STEPS],
        "previous": None, "backup": "", "rollback": None,
    }


def step_of(job: dict, key: str) -> dict:
    for entry in job["steps"]:
        if entry["key"] == key:
            return entry
    title = dict(STEPS + (ROLLBACK,)).get(key, key)
    entry = {"key": key, "title": title, "state": PENDING, "started_at": None,
             "finished_at": None, "detail": ""}
    job["steps"].append(entry)
    return entry


def summary(job: dict) -> dict:
    """One job as a line of the history: who, when, what, the result."""
    rollback = job.get("rollback") or None
    return {"id": job.get("id"), "target": job.get("target"),
            "ref": job.get("ref"), "commit": job.get("commit") or "",
            "state": job.get("state"), "requested_by": job.get("requested_by"),
            "requested_at": job.get("requested_at"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "options": dict(job.get("options") or {}),
            "error": job.get("error") or "",
            "rollback": None if rollback is None else rollback.get("state")}


# --- the directory -------------------------------------------------------------------


def _write(path: Path, text: str, mode: int = 0o600) -> None:
    """Write a whole file or nothing: a reader never sees half a record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    scratch.write_text(text, encoding="utf-8")
    os.chmod(scratch, mode)
    os.replace(scratch, path)


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Store:
    """The ``deploys`` directory, read and written through one place."""

    def __init__(self, directory) -> None:
        self.directory = Path(directory)

    @property
    def requests(self) -> Path:
        return self.directory / "requests"

    @property
    def jobs_dir(self) -> Path:
        return self.directory / "jobs"

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / checked_id(job_id)

    def log_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "log.txt"

    # -- requests: the panel's side, and the runner's ---------------------------------

    def file(self, asked: dict) -> str:
        _write(self.requests / f"{checked_id(asked['id'])}.json",
               json.dumps(asked, indent=1))
        return asked["id"]

    def pending(self) -> list[dict]:
        """Every request not yet taken, oldest first; an unreadable one is skipped."""
        found = []
        if self.requests.is_dir():
            for path in sorted(self.requests.glob("*.json")):
                asked = _read(path)
                if (isinstance(asked, dict) and asked.get("id") == path.stem
                        and _ID.match(path.stem)):
                    found.append(asked)
        return found

    def requested(self, job_id: str) -> dict | None:
        return _read(self.requests / f"{checked_id(job_id)}.json")

    def discard(self, job_id: str) -> None:
        try:
            (self.requests / f"{checked_id(job_id)}.json").unlink()
        except FileNotFoundError:
            pass

    # -- jobs -------------------------------------------------------------------------

    def save(self, job: dict) -> None:
        _write(self.job_dir(job["id"]) / "state.json", json.dumps(job, indent=1))

    def load(self, job_id: str) -> dict | None:
        job = _read(self.job_dir(job_id) / "state.json")
        return job if isinstance(job, dict) else None

    def jobs(self, limit: int = 20) -> list[dict]:
        """The newest jobs first. An id starts with its time, so names sort."""
        found = []
        if self.jobs_dir.is_dir():
            names = sorted((path.name for path in self.jobs_dir.iterdir()
                            if _ID.match(path.name)), reverse=True)
            for name in names:
                job = self.load(name)
                if job is not None:
                    found.append(job)
                if len(found) >= limit:
                    break
        return found

    def running(self) -> dict | None:
        for job in self.jobs(limit=50):
            if job.get("state") not in FINAL:
                return job
        return None

    def tail(self, job_id: str, lines: int = TAIL_LINES) -> list[str]:
        """The end of a job's log. Only the last 64 KiB are read."""
        try:
            with open(self.log_path(job_id), "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 65536))
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            return []
        return text.splitlines()[-lines:]

    # -- cancelling -------------------------------------------------------------------

    def cancel(self, job_id: str, actor: str) -> None:
        _write(self.job_dir(job_id) / "cancel", f"{actor}\n")

    def cancelled(self, job_id: str) -> bool:
        return (self.job_dir(job_id) / "cancel").is_file()

    # -- what the runner publishes ----------------------------------------------------

    def publish(self, targets: dict, *, at: float | None = None) -> None:
        _write(self.directory / "targets.json", json.dumps(
            {"published_at": stamp(at),
             "targets": [target.public() for target in targets.values()]},
            indent=1), mode=0o644)

    def targets(self) -> dict | None:
        """``{"published_at", "targets": {name: public}}``, or ``None`` before
        the runner has ever published."""
        document = _read(self.directory / "targets.json")
        if not isinstance(document, dict):
            return None
        listed = [entry for entry in document.get("targets") or []
                  if isinstance(entry, dict) and isinstance(entry.get("name"), str)]
        return {"published_at": document.get("published_at"),
                "targets": {entry["name"]: entry for entry in listed}}

    def publish_refs(self, refs: dict) -> None:
        _write(self.directory / "refs.json", json.dumps(refs, indent=1), mode=0o644)

    def refs(self) -> dict | None:
        document = _read(self.directory / "refs.json")
        return document if isinstance(document, dict) else None

    # -- the audit log ----------------------------------------------------------------

    def audit(self, action: str, *, actor: str, at: float | None = None,
              **facts) -> None:
        """Append one line; nothing here ever rewrites the file."""
        self.directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": stamp(at), "actor": actor, "action": action,
                           **facts}, sort_keys=True)
        with open(self.directory / "audit.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def audited(self, limit: int = 100) -> list[dict]:
        try:
            lines = (self.directory / "audit.jsonl").read_text(
                encoding="utf-8").splitlines()
        except OSError:
            return []
        entries = []
        for line in lines[-limit:]:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        return entries
