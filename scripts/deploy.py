#!/usr/bin/env python3
"""deploy.py — one commit to one target, step by step, and back if a step fails.

    scripts/deploy.sh <target> <branch|commit>      # the same as `deploy.py run`
    python3 scripts/deploy.py run <target> <ref> [--skip-ci] [--skip-e2e]
    python3 scripts/deploy.py status [<id>] [--follow]
    python3 scripts/deploy.py cancel <id>
    python3 scripts/deploy.py serve       # take what the panel asked for
    python3 scripts/deploy.py publish     # tell the panel the targets and refs
    python3 scripts/deploy.py setup <target> [--out DIR]   # print, change nothing

A target is one environment — `dev`, `test`, `live` — named in the owner's file
`../tommys_squad.deploy/deploy-targets.yaml`: where it lives, which Compose
project it is, which ports it publishes. Several live on one host as separate
Compose projects; the committed file is renamed whole for each
(`throwaway.renamed`), so no two share a container, a network, a volume, an
image tag or a port.

**The steps**, each recorded as it happens (`agentctl/deploys.py`):

    prepare   the ref is resolved to a commit; the checkout has no local change
    ci        the CI's verdict on that commit — anything but green stops here
    e2e       the stack and e2e tiers, in a throwaway beside the target
    drain     the builder claims nothing more; the Tasks that run, finish
    backup    the queue's database is dumped, and the dump is checked
    checkout  the commit is checked out
    up        the images are built, `compose up -d`, bootstrap exited 0
    health    every service is up, the schema is the code's, the panel answers
    resume    the builder claims again

A step that fails after `checkout` began is followed by the **rollback**: the
previous commit is checked out and brought up, and when the failed commit had
migrated the database, the database is put back from the backup first. A
failure before that changes nothing and only releases the builder.

**What it never does.** There is no prune in this file and no `down`: a
deploy stops and starts services and removes no volume. The one database it
drops is the target's own, during a rollback, after the dump that replaces it
was checked.

**It runs apart from whoever asked.** `run` records the job and starts it as a
unit of its own (`systemd-run`, or a session of its own without systemd), then
only follows the record — so a closed terminal, a dropped SSH session or the
panel restarting itself in the `up` step ends nothing. The panel asks by
writing a request file; `serve`, started by the path unit in `deploy/systemd/`,
takes it.

Runs on the host with python3 and PyYAML, before any image exists.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import gzip
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from agentctl import deploys  # noqa: E402
from agentctl.deploys import Refused  # noqa: E402
import throwaway  # noqa: E402

#: The deployment folder of the checkout this script runs from: the targets
#: file is the owner's and lives there; the record is the directory beside it.
FOLDER = Path(os.environ.get("TOMSQUAD_DEPLOY_FOLDER")
              or ROOT.parent / "tommys_squad.deploy")
TARGETS_FILE = "deploy-targets.yaml"

#: The label everything of a target with its own project carries.
LABEL = "tomsquad.environment"

#: How long a step waits, in seconds.
HEALTH_TIMEOUT_S = 300
POLL_S = 5
#: How long every service has to stay up, without one restart, to count as up.
SETTLE_S = 10

#: Read and written as the database's own superuser, inside its container: the
#: names and the password are the container's environment and never this file's.
_PSQL = ('exec psql -X -q -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER"'
         ' -d "$POSTGRES_DB" -c "$1"')
#: With `--create --clean`, the dump carries the database itself — its ACL and
#: settings — so putting it back is one script, read by the maintenance database.
_DUMP = ('exec pg_dump --create --clean --if-exists --compress=6'
         ' -U "$POSTGRES_USER" -d "$POSTGRES_DB"')
_RESTORE = ('gunzip -c | psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER"'
            ' -d postgres >/dev/null')

SCHEMA = "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
#: Only a project that runs is drained: a pause is the human's and stays one.
DRAIN = (
    "INSERT INTO builder_control (project_id) SELECT id FROM projects"
    " WHERE retired_at IS NULL ON CONFLICT (project_id) DO NOTHING;"
    " UPDATE builder_control SET desired = 'draining', updated_by = 'deploy',"
    " updated_at = now() WHERE desired = 'running';"
    " SELECT pg_notify('tomsquad_control', project_id::text) FROM builder_control"
    " WHERE desired = 'draining' AND updated_by = 'deploy'")
IN_FLIGHT = (
    "SELECT count(*) FROM tasks t JOIN builder_control c"
    " ON c.project_id = t.project_id WHERE t.state IN ('claimed', 'building')"
    " AND c.desired = 'draining'")
HELD = (
    "SELECT count(*) FROM tasks t JOIN builder_control c"
    " ON c.project_id = t.project_id WHERE t.state IN ('claimed', 'building')"
    " AND c.desired IN ('paused', 'stopped')")
#: Exactly the rows the drain wrote, and none a human set to `draining`.
RESUME = (
    "UPDATE builder_control SET desired = 'running', updated_at = now()"
    " WHERE desired = 'draining' AND updated_by = 'deploy';"
    " SELECT pg_notify('tomsquad_control', project_id::text) FROM builder_control"
    " WHERE desired = 'running' AND updated_by = 'deploy'")

_EXPECTED = re.compile(r"^EXPECTED_SCHEMA_VERSION\s*=\s*(\d+)\s*$", re.MULTILINE)
_DUMP_END = b"PostgreSQL database dump complete"


class Failed(Exception):
    """A step did not do what it is there for; the message says what."""


class Cancelled(Exception):
    """A person stopped the deploy while stopping was still free."""


class Ran(NamedTuple):
    code: int
    out: str


class Shell:
    """Every command of one deploy, and the log they are written to.

    A command's line is logged before it runs. What it prints goes to the log
    unless it is asked for (``capture``) — and what is asked for is *not*
    logged, because the resolved Compose model is among it and carries the
    target's secrets. ``stdout_to`` and ``stdin_from`` name files, for a dump
    and its restore.
    """

    def __init__(self, log: Path | None = None) -> None:
        self.log = log
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            # Private from its first byte: it is what the commands printed.
            os.close(os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600))

    def say(self, text: str) -> None:
        line = f"[{deploys.stamp()}] {text}\n"
        if self.log is None:
            sys.stdout.write(line)
            sys.stdout.flush()
            return
        with open(self.log, "a", encoding="utf-8") as handle:
            handle.write(line)

    def __call__(self, argv, *, cwd=None, capture=False, stdout_to=None,
                 stdin_from=None, env=None) -> Ran:
        argv = [str(part) for part in argv]
        self.say("$ " + " ".join(shlex.quote(part) for part in argv))
        sink = (open(self.log, "ab") if self.log is not None else None)
        source = open(stdin_from, "rb") if stdin_from else subprocess.DEVNULL
        target = open(stdout_to, "wb") if stdout_to else None
        try:
            proc = subprocess.run(
                argv, cwd=cwd, stdin=source, stderr=sink,
                stdout=(subprocess.PIPE if capture else target or sink),
                env=None if env is None else {**os.environ, **env})
        except OSError as error:
            self.say(f"could not run: {error}")
            return Ran(127, "")
        finally:
            for handle in (sink, target, source):
                if hasattr(handle, "close"):
                    handle.close()
        if proc.returncode != 0:
            self.say(f"exit {proc.returncode}")
        return Ran(proc.returncode, (proc.stdout or b"").decode("utf-8", "replace"))


def verified_dump(path: Path) -> int:
    """The size of a dump that is whole, or :class:`Failed`.

    A backup that was never checked is the one that turns out empty on the day
    it is needed. Checked here: it is gzip to its last byte, and its last
    lines are the ones `pg_dump` writes when it finished.
    """
    try:
        size = path.stat().st_size
        tail = b""
        with gzip.open(path, "rb") as handle:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                tail = (tail + block)[-400:]
    except (OSError, EOFError) as error:
        raise Failed(f"the backup {path} is not a readable dump: {error}") from None
    if _DUMP_END not in tail:
        raise Failed(f"the backup {path} does not end as a finished dump does")
    return size


def http_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return 0


def compose_for(target, *args) -> list:
    """One Compose command on this target, and on nothing else.

    The project `tomsquad` is the committed file, run where it lies. Any
    other project is the renamed model beside the checkout, addressed by
    its own name — the same shape a throwaway uses.
    """
    if not target.isolated:
        return ["docker", "compose", "-f", target.checkout / "docker-compose.yml",
                "--project-directory", target.checkout, *args]
    return ["docker", "compose", "-f", target.compose_file, "-p", target.project,
            "--project-directory", target.checkout, *args]


# --- one deploy -----------------------------------------------------------------------


class Deploy:
    """One job against one target. Every fact it needs is handed in, so a test
    drives a whole deploy — and every rollback — with no Docker and no git."""

    def __init__(self, target, job: dict, store, *, ci=None, run=None,
                 clock=time.time, sleep=time.sleep, fetch=http_status,
                 dump_check=verified_dump) -> None:
        self.target = target
        self.job = job
        self.store = store
        self.ci_source = ci
        self.run = run or Shell(store.log_path(job["id"]))
        self.clock = clock
        self.sleep = sleep
        self.fetch = fetch
        self.dump_check = dump_check
        self.deployed = False      # the target ran a stack before this deploy
        self.drained = False       # this deploy set projects to `draining`
        self.changed = False       # the checkout was moved off the previous commit
        self.schema_before = None

    # -- small things ------------------------------------------------------------

    def say(self, text: str) -> None:
        say = getattr(self.run, "say", None)
        if say is not None:
            say(text)

    def save(self) -> None:
        self.store.save(self.job)

    def git(self, *args, capture=True) -> Ran:
        return self.run(["git", "-C", self.target.checkout, *args], capture=capture)

    def compose(self, *args) -> list:
        return compose_for(self.target, *args)

    def sql(self, statement: str) -> str:
        ran = self.run(self.compose("exec", "-T", "postgres", "sh", "-c",
                                    _PSQL, "sh", statement), capture=True)
        if ran.code != 0:
            raise Failed("the target's database did not answer a query")
        return ran.out.strip()

    def schema(self) -> int:
        return int(self.sql(SCHEMA).splitlines()[-1])

    def expected_schema(self) -> int | None:
        try:
            text = (self.target.checkout / "agentctl" / "db.py").read_text(
                encoding="utf-8")
        except OSError:
            return None
        found = _EXPECTED.search(text)
        return int(found.group(1)) if found else None

    def check_cancel(self) -> None:
        if self.store.cancelled(self.job["id"]):
            raise Cancelled("cancelled on request")

    # -- the frame ---------------------------------------------------------------

    def execute(self) -> str:
        """Run every step; the job's final state."""
        job = self.job
        job["state"] = deploys.RUNNING
        job["started_at"] = deploys.stamp(self.clock())
        self.save()
        current = None
        try:
            for key, _title in deploys.STEPS:
                current = deploys.step_of(job, key)
                # Stopping is free until the checkout moves; after that the
                # deploy finishes or rolls back, and a cancel is not read.
                if not self.changed:
                    self.check_cancel()
                current["state"] = deploys.RUNNING
                current["started_at"] = deploys.stamp(self.clock())
                self.save()
                self.say(f"== {key}: {current['title']}")
                detail = getattr(self, f"step_{key}")()
                skipped = isinstance(detail, str) and detail.startswith("skipped")
                current["state"] = deploys.SKIPPED if skipped else deploys.DONE
                current["detail"] = detail or ""
                current["finished_at"] = deploys.stamp(self.clock())
                self.save()
            job["state"] = deploys.SUCCEEDED
        except Exception as error:  # every failure ends in a recorded state
            cancelled = isinstance(error, Cancelled)
            message = (str(error) if isinstance(error, (Failed, Cancelled, Refused))
                       else f"{type(error).__name__}: {error}")
            self.say(f"!! {message}")
            if current is not None and current["state"] == deploys.RUNNING:
                current["state"] = deploys.CANCELLED if cancelled else deploys.FAILED
                current["detail"] = message
                current["finished_at"] = deploys.stamp(self.clock())
            job["error"] = message
            job["state"] = self.undo(cancelled)
        job["finished_at"] = deploys.stamp(self.clock())
        self.save()
        self.say(f"== the deploy {job['state']}")
        return job["state"]

    def undo(self, cancelled: bool) -> str:
        """Put back whatever the failed deploy changed; the state that leaves."""
        failed = deploys.CANCELLED if cancelled else deploys.FAILED
        if not self.changed:
            if self.drained:
                try:
                    self.sql(RESUME)
                except Failed as error:
                    self.job["error"] += f" — and the builder was not released: {error}"
            return failed
        entry = deploys.step_of(self.job, deploys.ROLLBACK[0])
        entry["state"] = deploys.RUNNING
        entry["started_at"] = deploys.stamp(self.clock())
        self.job["rollback"] = {"state": deploys.RUNNING,
                                "restored_database": False, "detail": ""}
        self.save()
        self.say("== rollback")
        try:
            detail = self.rollback()
        except Exception as error:
            message = (str(error) if isinstance(error, Failed)
                       else f"{type(error).__name__}: {error}")
            self.say(f"!! the rollback failed: {message}")
            entry.update(state=deploys.FAILED, detail=message,
                         finished_at=deploys.stamp(self.clock()))
            self.job["rollback"].update(state=deploys.FAILED, detail=message)
            return deploys.ROLLBACK_FAILED
        entry.update(state=deploys.DONE, detail=detail,
                     finished_at=deploys.stamp(self.clock()))
        self.job["rollback"].update(state=deploys.DONE, detail=detail)
        return deploys.ROLLED_BACK

    # -- the steps ---------------------------------------------------------------

    def step_prepare(self) -> str:
        target, job = self.target, self.job
        if not (target.checkout / ".git").exists():
            raise Failed(f"{target.checkout} is no checkout — the first set-up of"
                         f" a target is the owner's (docs/DEPLOY.md)")
        dirty = self.git("status", "--porcelain", "--untracked-files=no")
        if dirty.code != 0 or dirty.out.strip():
            raise Failed(f"{target.checkout} has local changes to tracked files;"
                         f" a deploy does not overwrite them")
        if self.git("fetch", "--quiet", "--prune", "origin", capture=False).code != 0:
            raise Failed("`git fetch origin` failed on the target")
        commit = ""
        for candidate in (f"origin/{job['ref']}", job["ref"]):
            found = self.git("rev-parse", "--verify", "--quiet",
                             f"{candidate}^{{commit}}")
            if found.code == 0 and found.out.strip():
                commit = found.out.strip()
                break
        if not commit:
            raise Failed(f"{job['ref']!r} names no branch and no commit of origin")
        head = self.git("rev-parse", "HEAD")
        if head.code != 0:
            raise Failed("the target's checkout has no HEAD")
        branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD")
        job["commit"] = commit
        job["previous"] = {"commit": head.out.strip(),
                           "branch": branch.out.strip() if branch.code == 0 else "",
                           "schema": None}
        if target.isolated and not target.compose_file.is_file():
            self.deployed = False
        else:
            listed = self.run(self.compose("ps", "-a", "-q", "postgres"), capture=True)
            self.deployed = listed.code == 0 and bool(listed.out.strip())
        if self.deployed:
            running = self.run(self.compose("ps", "-q", "--status", "running",
                                            "postgres"), capture=True)
            if not running.out.strip():
                raise Failed("the target's postgres exists and is not running: a"
                             " deploy needs it for the backup — start the stack"
                             " first")
        return (f"{commit[:12]}, from {job['previous']['commit'][:12]}"
                + ("" if self.deployed else "; nothing is deployed there yet"))

    def step_ci(self) -> str:
        job = self.job
        if job["options"].get("skip_ci"):
            return "skipped on request"
        if job.get("attested"):
            return f"attested by the caller: {job['attested']}"
        source = self.ci_source
        if not source:
            raise Failed("no CI is named in the targets file (`ci:`), so nobody"
                         " here can say this commit is green")
        env = {"CI_KIND": source["kind"], "FORGEJO_URL": source["url"],
               "CI_REPOSITORY": source["repository"], "FORGEJO_TOKEN": "",
               "FORGEJO_TOKEN_FILE": source.get("token_file") or ""}
        ran = self.run([sys.executable, ROOT / "scripts" / "ci" / "status.py",
                        job["commit"], "--wait", str(source.get("wait_s", 1800))],
                       capture=True, env=env)
        said = " · ".join(line.strip() for line in ran.out.splitlines() if line.strip())
        if ran.code == 0:
            return said or "success"
        reason = {1: "the CI is red", 3: "the CI is still running",
                  4: "the CI has not tested this commit"}.get(
                      ran.code, "the CI could not be asked")
        raise Failed(f"{reason} for {job['commit'][:12]}" + (f": {said}" if said else ""))

    def step_e2e(self) -> str:
        if self.job["options"].get("skip_e2e"):
            return "skipped on request"
        commit = self.job["commit"]
        name = throwaway.name_for(commit)
        script = [sys.executable, ROOT / "scripts" / "throwaway.py"]
        # A deploy that died in this step left its throwaway; `down` takes a
        # throwaway's name and nothing else.
        self.run([*script, "down", "--name", name])
        ran = self.run([*script, "run", "--ref", commit, "--name", name,
                        "--repo", self.target.checkout])
        if ran.code != 0:
            raise Failed(f"the stack and e2e tiers failed for {commit[:12]}"
                         f" (exit {ran.code})")
        return f"passed in {name}"

    def step_drain(self) -> str:
        if not self.deployed:
            return "skipped: nothing is deployed there yet"
        self.sql(DRAIN)
        self.drained = True
        held = int(self.sql(HELD).splitlines()[-1] or 0)
        deadline = self.clock() + self.target.drain_timeout_s
        last = None
        while True:
            running = int(self.sql(IN_FLIGHT).splitlines()[-1] or 0)
            if running == 0:
                break
            if running != last:
                self.say(f"{running} Task(s) still running")
                last = running
            self.check_cancel()
            if self.clock() >= deadline:
                raise Failed(f"{running} Task(s) were still running after"
                             f" {self.target.drain_timeout_s} s — nothing was"
                             f" changed; deploy again when they are through")
            self.sleep(POLL_S)
        note = "no Task is running"
        if held:
            note += (f"; {held} Task(s) of a paused project are held at a Worker"
                     f" and will start again after the restart")
        return note

    def step_backup(self) -> str:
        if not self.deployed:
            return "skipped: nothing is deployed there yet"
        self.schema_before = self.schema()
        self.job["previous"]["schema"] = self.schema_before
        self.target.backups.mkdir(parents=True, exist_ok=True)
        os.chmod(self.target.backups, 0o700)
        path = self.target.backups / f"deploy-{self.job['id']}.sql.gz"
        ran = self.run(self.compose("exec", "-T", "postgres", "sh", "-c", _DUMP),
                       stdout_to=path)
        if path.exists():
            os.chmod(path, 0o600)
        if ran.code != 0:
            raise Failed("pg_dump failed; without a backup nothing is deployed")
        size = self.dump_check(path)
        self.job["backup"] = str(path)
        return f"{path.name}, {size} bytes, schema {self.schema_before}"

    def step_checkout(self) -> str:
        # From here on a failure is rolled back: said before the first command
        # that moves anything, so a checkout that half happened is undone too.
        self.changed = True
        self.save()
        commit = self.job["commit"]
        if self.git("checkout", "--quiet", "--detach", commit, capture=False).code != 0:
            raise Failed(f"`git checkout {commit[:12]}` failed")
        self.model()
        return commit[:12]

    def model(self) -> None:
        """For a project of its own: the committed file, renamed whole."""
        target = self.target
        if not (target.checkout / ".env").exists():
            raise Failed(f"{target.checkout}/.env is missing — a target's"
                         f" deployment folder is the owner's to fill"
                         f" (docs/DEPLOY.md)")
        if not target.isolated:
            return
        files = ["-f", str(target.checkout / "docker-compose.yml")]
        for overlay in target.overlays:
            files += ["-f", str(target.checkout / overlay)]
        profiles = ["--profile", "tools"]
        for profile in target.profiles:
            profiles += ["--profile", profile]
        resolved = self.run(["docker", "compose", *files, *profiles, "config",
                             "--format", "json"], cwd=target.checkout, capture=True)
        if resolved.code != 0:
            raise Failed("the commit's Compose file does not resolve with the"
                         " target's .env")
        model = json.loads(resolved.out)
        database = (((model.get("services") or {}).get("postgres") or {})
                    .get("environment") or {}).get("POSTGRES_DB")
        if database != target.database:
            # The builder sweeps Sandboxes by the database's name: two
            # environments with one name would remove each other's.
            raise Failed(f"the target's .env must set POSTGRES_DB={target.database}"
                         f" — the name is what keeps its Sandboxes apart from"
                         f" another environment's on this host")
        renamed = throwaway.renamed(model, target.project, ports=target.ports,
                                    label=LABEL)
        for service in renamed.get("services", {}).values():
            # A profile the target starts is part of the stack here: `up -d`
            # takes the service like every other one.
            if set(service.get("profiles") or ()) & set(target.profiles):
                del service["profiles"]
            if target.slice:
                service["cgroup_parent"] = target.slice
        if target.slice:
            # The Sandboxes are the builder's containers, not Compose's: it
            # hands them the same parent.
            builder = renamed["services"]["builder"]
            builder.setdefault("environment", {})["SANDBOX_CGROUP_PARENT"] = target.slice
        scratch = target.compose_file.with_name(".compose.json.tmp")
        scratch.write_text(json.dumps(renamed, indent=1), encoding="utf-8")
        os.chmod(scratch, 0o600)
        os.replace(scratch, target.compose_file)

    def step_up(self) -> str:
        self.bring_up()
        return "bootstrap exited 0"

    def build_targets(self) -> list:
        """One service to build for every image the stack builds.

        Several services run the application's one image. `compose build`
        with no service builds each of them, at once, and on a daemon that
        does not hold the image yet they race to write one tag: all but the
        first fail with "already exists". So each image is built once, through
        the first service that names it.
        """
        resolved = self.run(self.compose("config", "--format", "json"), capture=True)
        if resolved.code != 0:
            raise Failed("the Compose model could not be read for the build")
        chosen: dict = {}
        for name, service in sorted((json.loads(resolved.out).get("services")
                                     or {}).items()):
            if service.get("build") and not service.get("profiles"):
                chosen.setdefault(service.get("image") or f"service:{name}", name)
        return sorted(chosen.values())

    def bring_up(self) -> None:
        if self.run(self.compose("build", *self.build_targets())).code != 0:
            raise Failed("`docker compose build` failed")
        if self.run(self.compose("up", "-d")).code != 0:
            raise Failed("`docker compose up -d` failed")
        for entry in self.containers():
            if entry.get("Service") == "bootstrap":
                if entry.get("State") == "exited" and entry.get("ExitCode") == 0:
                    return
                raise Failed(f"bootstrap is {entry.get('State')} with exit"
                             f" {entry.get('ExitCode')}")
        raise Failed("bootstrap did not run")

    def containers(self) -> list[dict]:
        ran = self.run(self.compose("ps", "-a", "--format", "json"), capture=True)
        if ran.code != 0:
            raise Failed("`docker compose ps` failed")
        text = ran.out.strip()
        if not text:
            return []
        if text.startswith("["):
            return list(json.loads(text))
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def unhealthy(self) -> tuple[list, bool]:
        """``(what is wrong, whether waiting can still help)``."""
        services = self.run(self.compose("config", "--services"), capture=True)
        if services.code != 0:
            raise Failed("`docker compose config --services` failed")
        expected = sorted(set(services.out.split()))
        seen = {}
        for entry in self.containers():
            if entry.get("Service") in expected:
                seen.setdefault(entry["Service"], entry)
        wrong, waiting = [], False
        for service in expected:
            entry = seen.get(service)
            if entry is None:
                wrong.append(f"{service} has no container")
                continue
            state, health = entry.get("State"), entry.get("Health") or ""
            if state == "exited":
                if entry.get("ExitCode") != 0:
                    wrong.append(f"{service} exited {entry.get('ExitCode')}")
            elif state == "running" and health in ("", "healthy"):
                continue
            elif state in ("running", "created", "restarting"):
                wrong.append(f"{service} is {health or state}")
                waiting = waiting or health != "unhealthy"
            else:
                wrong.append(f"{service} is {state}")
        return wrong, waiting

    def restarts(self) -> dict:
        """Each container's restart count, by its name."""
        listed = self.run(self.compose("ps", "-a", "-q"), capture=True)
        ids = listed.out.split()
        if listed.code != 0 or not ids:
            return {}
        ran = self.run(["docker", "inspect", "--format",
                        "{{.Name}} {{.RestartCount}}", *ids], capture=True)
        counts = {}
        for line in ran.out.splitlines():
            name, _, count = line.strip().rpartition(" ")
            if name and count.isdigit():
                counts[name.lstrip("/")] = int(count)
        return counts

    def step_health(self) -> str:
        return self.healthy()

    def healthy(self) -> str:
        deadline = self.clock() + HEALTH_TIMEOUT_S
        while True:
            wrong, waiting = self.unhealthy()
            if not wrong:
                # Between two crashes a container reads `running`. So it is
                # looked at twice, and no restart may lie between the looks.
                before = self.restarts()
                self.sleep(SETTLE_S)
                wrong, waiting = self.unhealthy()
                after = self.restarts()
                looping = sorted(name for name, count in after.items()
                                 if count > before.get(name, count))
                if looping:
                    raise Failed(f"{', '.join(looping)} keeps restarting")
                if not wrong:
                    break
            if not waiting or self.clock() >= deadline:
                raise Failed("; ".join(wrong))
            self.sleep(POLL_S)
        schema, expected = self.schema(), self.expected_schema()
        if expected is not None and schema != expected:
            raise Failed(f"the database is at schema {schema} and the code"
                         f" expects {expected}")
        port = self.run(self.compose("port", "panel", "8090"), capture=True)
        address = port.out.strip().splitlines()[-1] if port.out.strip() else ""
        if port.code != 0 or not address:
            raise Failed("the panel publishes no port")
        address = address.replace("0.0.0.0", "127.0.0.1")
        status = 0
        while True:
            status = self.fetch(f"http://{address}/")
            if status == 200 or self.clock() >= deadline:
                break
            self.sleep(POLL_S)
        if status != 200:
            raise Failed(f"the panel at {address} answered"
                         f" {status or 'nothing'}, not 200")
        return f"every service is up, schema {schema}, the panel answers"

    def step_resume(self) -> str:
        if not self.drained:
            return "skipped: nothing was drained"
        self.sql(RESUME)
        self.drained = False
        return "the projects this deploy drained run again"

    # -- back -----------------------------------------------------------------------

    def migrated(self) -> bool:
        """Whether the failed commit left the database ahead of the backup."""
        if self.schema_before is None:
            return False
        try:
            return self.schema() != self.schema_before
        except (Failed, ValueError):
            # It cannot be asked. Then the code decides: a commit that expects
            # a later schema may have migrated before it fell over.
            expected = self.expected_schema()
            return expected is None or expected != self.schema_before

    def rollback(self) -> str:
        previous = self.job["previous"]
        migrated = self.migrated()
        back = ([previous["branch"]] if previous["branch"]
                else ["--detach", previous["commit"]])
        if self.git("checkout", "--quiet", *back, capture=False).code != 0:
            raise Failed(f"`git checkout {previous['commit'][:12]}` failed")
        if not self.deployed:
            # There was no stack before, so there is none to restore: what the
            # failed first deploy started is stopped, and nothing is removed.
            self.run(self.compose("stop"))
            return (f"back on {previous['commit'][:12]}; the services the failed"
                    f" deploy started were stopped")
        self.model()
        restored = ""
        if migrated:
            self.restore_database()
            self.job["rollback"]["restored_database"] = True
            restored = (f"; the database was put back from"
                        f" {Path(self.job['backup']).name}")
        self.bring_up()
        self.healthy()
        if self.drained:
            self.sql(RESUME)
            self.drained = False
        return f"back on {previous['commit'][:12]} and healthy{restored}"

    def restore_database(self) -> None:
        """Put the queue back from this deploy's own, checked dump.

        Everything that holds a connection is stopped first; the dump was made
        with `--create --clean`, so it drops and recreates the one database it
        is a dump of. The cluster's roles are not in it and are not touched.
        """
        path = Path(self.job["backup"])
        self.dump_check(path)
        services = self.run(self.compose("config", "--services"), capture=True)
        others = [name for name in services.out.split() if name != "postgres"]
        if services.code != 0 or not others:
            raise Failed("the target's services could not be listed")
        if self.run(self.compose("stop", *others)).code != 0:
            raise Failed("the services could not be stopped for the restore")
        if self.run(self.compose("up", "-d", "postgres")).code != 0:
            raise Failed("postgres could not be started for the restore")
        ran = self.run(self.compose("exec", "-T", "postgres", "sh", "-c", _RESTORE),
                       stdin_from=path)
        if ran.code != 0:
            raise Failed(f"the database could not be put back from {path}")
        if self.schema() != self.schema_before:
            raise Failed("the restored database is not at the schema the backup"
                         " was taken at")


# --- the record's keeper ---------------------------------------------------------------


def home() -> tuple[dict, dict | None, deploys.Store]:
    targets, ci = deploys.load_targets(FOLDER / TARGETS_FILE)
    return targets, ci, deploys.Store(FOLDER / "deploys")


def public(targets: dict) -> dict:
    return {name: target.public() for name, target in targets.items()}


class Busy(Exception):
    pass


class Lock:
    """One deploy at a time on a host: they share its Docker daemon."""

    def __init__(self, store) -> None:
        store.directory.mkdir(parents=True, exist_ok=True)
        self.handle = open(store.directory / "lock", "w")

    def __enter__(self):
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            raise Busy() from None
        return self

    def __exit__(self, *exc) -> None:
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def sweep(store, keep: str = "", clock=time.time) -> None:
    """Close the record of every deploy whose process is gone.

    Called with the lock held: whatever is not final then, and is not the job
    the caller is about to run, has no process behind it — the host restarted,
    or the runner was killed. One that had begun its checkout is left as
    `rollback_failed`, the state that asks for a person.
    """
    for job in store.jobs(limit=50):
        if job["id"] == keep or job.get("state") in deploys.FINAL:
            continue
        moved = any(step["key"] == "checkout" and step["state"] != deploys.PENDING
                    for step in job.get("steps", ()))
        job["state"] = deploys.ROLLBACK_FAILED if moved else deploys.FAILED
        job["error"] = ("the deploy's process ended without finishing"
                        + (" — the target may be between two commits; check it"
                           if moved else ""))
        job["finished_at"] = deploys.stamp(clock())
        store.save(job)
        store.audit("abandoned", actor="runner", job=job["id"], state=job["state"])


def _stop_once():
    """A SIGTERM fails the step the deploy is in — which rolls it back when
    there is something to roll back. A second one is not read: the way back is
    never interrupted by the signal that started it."""
    seen = []

    def handler(signum, frame):
        if not seen:
            seen.append(signum)
            raise Failed("the runner was told to stop")

    return handler


def execute(job_id: str, *, make=Deploy) -> str:
    """Run a recorded job in this process; its final state."""
    targets, ci, store = home()
    job = store.load(job_id)
    if job is None:
        raise Refused(f"there is no deploy {job_id}")
    if job.get("state") != deploys.QUEUED:
        raise Refused(f"deploy {job_id} is {job.get('state')}, not queued")
    target = targets.get(job["target"])
    try:
        with Lock(store):
            sweep(store, keep=job_id)
            if target is None or target.ssh:
                state = _refuse(store, job, "the target is not one this host deploys")
            else:
                before = signal.signal(signal.SIGTERM, _stop_once())
                try:
                    state = make(target, job, store, ci=ci).execute()
                finally:
                    signal.signal(signal.SIGTERM, before)
    except Busy:
        state = _refuse(store, job, "another deploy is running on this host")
    store.audit("finished", actor="runner", job=job_id, target=job["target"],
                commit=job.get("commit", ""), state=state)
    return state


def _refuse(store, job: dict, why: str) -> str:
    job["state"] = deploys.FAILED
    job["error"] = why
    job["finished_at"] = deploys.stamp()
    store.save(job)
    return job["state"]


def detach(job_id: str) -> None:
    """Start ``execute <id>`` as something that outlives this process."""
    command = [sys.executable, str(Path(__file__).resolve()), "execute", job_id]
    if shutil.which("systemd-run") and os.geteuid() == 0:
        started = subprocess.run(
            ["systemd-run", "--quiet", "--collect",
             "--unit", f"tomsquad-deploy-{job_id}",
             "--working-directory", str(ROOT),
             "--setenv", f"TOMSQUAD_DEPLOY_FOLDER={FOLDER}", *command])
        if started.returncode == 0:
            return
    subprocess.Popen(command, cwd=ROOT, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


# --- the refs and the targets, for the panel -----------------------------------------


def ci_verdict(ci, commit: str, run) -> dict | None:
    """What the CI says about ``commit`` right now, without waiting; ``None``
    when no CI is named or it could not be asked."""
    if not ci or not commit:
        return None
    env = {"CI_KIND": ci["kind"], "FORGEJO_URL": ci["url"],
           "CI_REPOSITORY": ci["repository"], "FORGEJO_TOKEN": "",
           "FORGEJO_TOKEN_FILE": ci.get("token_file") or ""}
    ran = run([sys.executable, ROOT / "scripts" / "ci" / "status.py", commit],
              capture=True, env=env)
    state = {0: "success", 1: "failure", 3: "pending", 4: "not tested"}.get(ran.code)
    return None if state is None else {"commit": commit, "state": state}


def publish(targets: dict, store, *, ci=None, run=None, clock=time.time) -> dict:
    """Write what the panel offers: the targets, and what a deploy can name."""
    run = run or Shell()
    store.publish(targets, at=clock())
    git = ["git", "-C", ROOT]
    run([*git, "fetch", "--quiet", "--prune", "origin"])
    listed = run([*git, "for-each-ref", "--sort=-committerdate",
                  "--format=%(refname:short)%09%(objectname)%09"
                  "%(committerdate:iso-strict)%09%(subject)",
                  "refs/remotes/origin"], capture=True)
    branches = []
    for line in listed.out.splitlines():
        name, _, rest = line.partition("\t")
        commit, _, rest = rest.partition("\t")
        when, _, subject = rest.partition("\t")
        if name.startswith("origin/") and name != "origin/HEAD" and commit:
            branches.append({"name": name[len("origin/"):], "commit": commit,
                             "at": when, "subject": subject[:200]})
    default = next((branch["name"] for branch in branches
                    if branch["name"] in ("main", "master")), "")
    commits = []
    if default:
        logged = run([*git, "log", "-n", "20", "--format=%H%x09%cI%x09%s",
                      f"origin/{default}"], capture=True)
        for line in logged.out.splitlines():
            commit, _, rest = line.partition("\t")
            when, _, subject = rest.partition("\t")
            commits.append({"commit": commit, "at": when, "subject": subject[:200]})
    deployed = {}
    for name, target in targets.items():
        if target.ssh:
            continue
        head = run(["git", "-C", target.checkout, "rev-parse", "HEAD"], capture=True)
        if head.code == 0:
            deployed[name] = head.out.strip()
    head = next((branch["commit"] for branch in branches
                 if branch["name"] == default), "")
    refs = {"refreshed_at": deploys.stamp(clock()), "default": default,
            "branches": branches, "commits": commits, "deployed": deployed,
            # The home page's "CI of the default branch": asked here, by the
            # runner, because the panel makes no outbound request.
            "ci": ci_verdict(ci, head, run)}
    store.publish_refs(refs)
    return refs


def serve(*, make=Deploy) -> int:
    """Take every request the panel filed, oldest first."""
    targets, ci, store = home()
    for asked in store.pending():
        kind = asked.get("kind")
        actor = str(asked.get("requested_by") or "panel")
        if kind == deploys.REFRESH:
            # Answered by the publish every run ends with.
            store.discard(asked["id"])
            continue
        if kind != deploys.DEPLOY:
            store.discard(asked["id"])
            continue
        try:
            # Validated again, against the owner's file and not the copy the
            # panel read: the request is a wish, and this is where it is granted.
            # `confirm` is what the person typed; an attestation is never taken
            # from a file the panel wrote.
            checked = deploys.request(
                public(targets), target=asked.get("target"), ref=asked.get("ref"),
                options=asked.get("options"), confirm=asked.get("confirm", ""),
                actor=actor)
        except Refused as refusal:
            store.discard(asked["id"])
            store.audit("refused", actor="runner", job=asked["id"],
                        requested_by=actor, reason=str(refusal))
            job = deploys.new_job({
                "id": asked["id"], "target": str(asked.get("target")),
                "ref": str(asked.get("ref")), "requested_by": actor,
                "requested_at": str(asked.get("requested_at") or "")})
            _refuse(store, job, f"refused: {refusal}")
            continue
        job = deploys.new_job({**checked, "id": asked["id"],
                               "requested_at": asked.get("requested_at", "")})
        store.save(job)
        store.discard(asked["id"])
        store.audit("started", actor="runner", job=job["id"],
                    requested_by=actor, target=job["target"], ref=job["ref"],
                    options=job["options"])
        execute(job["id"], make=make)
    publish(targets, store, ci=ci)
    return 0


# --- following a job --------------------------------------------------------------------


def _line(step: dict) -> str:
    detail = f" — {step['detail']}" if step.get("detail") else ""
    return f"  {step['state']:9} {step['title']}{detail}"


def follow(store, job_id: str, *, poll: float = 2.0, out=sys.stdout) -> int:
    """Print each step as it changes; 0 when the deploy succeeded."""
    shown: dict = {}
    while True:
        job = store.load(job_id)
        if job is None:
            print(f"deploy {job_id}: no record", file=out)
            return 2
        for step in job.get("steps", ()):
            now = (step["state"], step.get("detail"))
            if step["state"] != deploys.PENDING and shown.get(step["key"]) != now:
                shown[step["key"]] = now
                print(_line(step), file=out, flush=True)
        if job.get("state") in deploys.FINAL:
            print(f"deploy {job_id}: {job['state']}"
                  + (f" — {job['error']}" if job.get("error") else ""), file=out)
            if job["state"] != deploys.SUCCEEDED:
                for line in store.tail(job_id, 30):
                    print(f"    {line}", file=out)
            return 0 if job["state"] == deploys.SUCCEEDED else 1
        time.sleep(poll)


def describe(store, job_id: str | None, out=sys.stdout) -> int:
    if job_id is None:
        jobs = store.jobs(limit=15)
        if not jobs:
            print("no deploy is recorded", file=out)
        for job in jobs:
            entry = deploys.summary(job)
            print(f"{entry['id']}  {entry['state']:15} {entry['target']:8}"
                  f" {entry['commit'][:12] or entry['ref']}  by"
                  f" {entry['requested_by']}", file=out)
        return 0
    job = store.load(job_id)
    if job is None:
        print(f"deploy {job_id}: no record", file=out)
        return 2
    print(f"deploy {job['id']}: {job['state']} — {job['target']} ←"
          f" {job['commit'][:12] or job['ref']}, asked by {job['requested_by']}",
          file=out)
    for step in job.get("steps", ()):
        print(_line(step), file=out)
    if job.get("error"):
        print(f"  {job['error']}", file=out)
    return 0 if job["state"] == deploys.SUCCEEDED else 1


# --- asking for a deploy ------------------------------------------------------------------


def actor_here() -> str:
    try:
        user = os.environ.get("SUDO_USER") or getpass.getuser()
    except (KeyError, OSError):
        user = "unknown"
    return f"{user}@{socket.gethostname()}"


def start(args) -> int:
    targets, ci, store = home()
    target = targets.get(args.target)
    if target is None:
        raise Refused(f"there is no target {args.target!r} in"
                      f" {FOLDER / TARGETS_FILE} — it names:"
                      f" {', '.join(sorted(targets))}")
    confirm = args.confirm
    if target.protected and not confirm and sys.stdin.isatty():
        confirm = input(f"{target.name} is protected. Type its name to deploy"
                        f" {args.ref} to it: ").strip()
    options = {"skip_ci": args.skip_ci, "skip_e2e": args.skip_e2e}
    actor = args.actor or actor_here()
    asked = deploys.request(public(targets), target=target.name, ref=args.ref,
                            options=options, confirm=confirm, actor=actor,
                            attested=args.attested)
    if target.ssh:
        return remote(target, asked, ci, confirm, follow_it=not args.no_follow)
    try:
        with Lock(store):
            sweep(store)
    except Busy:
        raise Refused("another deploy is running on this host — `deploy.py"
                      " status` names it") from None
    job = deploys.new_job(asked)
    store.save(job)
    store.audit("requested", actor=actor, job=job["id"], target=job["target"],
                ref=job["ref"], options=job["options"])
    detach(job["id"])
    print(f"deploy {job['id']} started", flush=True)
    if args.no_follow:
        return 0
    return follow(store, job["id"])


def remote(target, asked: dict, ci, confirm: str, *, follow_it=True,
           run=None) -> int:
    """A target on another host: ask the CI here, then hand over to its runner.

    The CI may answer only where this script was started — a developer's
    machine — so its verdict is read here and passed on as an attestation; a
    red or missing one ends the deploy before the host is touched.
    """
    run = run or Shell()
    runner = f"{target.root}/public_tommys_squad/scripts/deploy.py"
    attested = ""
    if ci and not asked["options"].get("skip_ci"):
        found = None
        run(["git", "-C", ROOT, "fetch", "--quiet", "origin"])
        for candidate in (f"origin/{asked['ref']}", asked["ref"]):
            found = run(["git", "-C", ROOT, "rev-parse", "--verify", "--quiet",
                         f"{candidate}^{{commit}}"], capture=True)
            if found.code == 0 and found.out.strip():
                break
        if found is None or found.code != 0:
            raise Refused(f"{asked['ref']!r} names no commit here")
        commit = found.out.strip()
        env = {"CI_KIND": ci["kind"], "FORGEJO_URL": ci["url"],
               "CI_REPOSITORY": ci["repository"], "FORGEJO_TOKEN": "",
               "FORGEJO_TOKEN_FILE": ci.get("token_file") or ""}
        said = run([sys.executable, ROOT / "scripts" / "ci" / "status.py", commit,
                    "--wait", str(ci.get("wait_s", 1800))], capture=True, env=env)
        sys.stdout.write(said.out)
        if said.code != 0:
            raise Refused(f"the CI does not say {commit[:12]} is green"
                          f" (exit {said.code}) — nothing was sent to {target.ssh}")
        asked = {**asked, "ref": commit}
        attested = (f"success for {commit[:12]} at {ci['url']},"
                    f" read by {asked['requested_by']}")
    command = ["python3", runner, "run", target.name, asked["ref"],
               "--actor", asked["requested_by"], "--no-follow"]
    for option, value in asked["options"].items():
        if value:
            command.append("--" + option.replace("_", "-"))
    if confirm:
        command += ["--confirm", confirm]
    if attested:
        command += ["--attested", attested]
    ssh = ["ssh", "-o", "BatchMode=yes", target.ssh, "--"]
    started = run([*ssh, " ".join(shlex.quote(part) for part in command)],
                  capture=True)
    sys.stdout.write(started.out)
    found = re.search(r"deploy (\S+) started", started.out)
    if started.code != 0 or not found:
        return started.code or 1
    if not follow_it:
        return 0
    # The deploy runs on the host whatever happens to this connection.
    watching = ["python3", runner, "status", found.group(1), "--follow"]
    return subprocess.call([*ssh, " ".join(shlex.quote(part) for part in watching)])


# --- the first set-up, printed --------------------------------------------------------


def setup_text(target, repository: str) -> tuple[str, dict]:
    """The owner's first set-up of one target: the words, and the vhost files.

    Nothing here is run. A new environment means a DNS record, a certificate,
    an nginx vhost and a file of secrets — each of them the owner's.
    """
    ports = dict(target.ports) or {"panel": 8090, "forgejo": 3000, "board-mcp": 8091}
    templates = ROOT / "deploy" / "nginx"
    files = {}
    for service, template in (("panel", "panel.conf.template"),
                              ("forgejo", "forgejo.conf.template")):
        domain = target.domains.get(service)
        if not domain:
            continue
        text = (templates / template).read_text(encoding="utf-8")
        files[domain] = (text.replace("{{DOMAIN}}", domain)
                         .replace("{{PORT}}", str(ports[service]))
                         .replace("{{TARGET}}", target.name))
    domains = sorted(files)
    # The host ports are not among them: a project of its own publishes the
    # ports the targets file names, whatever its .env says.
    env = [f"POSTGRES_DB={target.database}"]
    if target.domains.get("forgejo"):
        env += [f"FORGEJO_ROOT_URL=https://{target.domains['forgejo']}/",
                f"FORGEJO_DOMAIN={target.domains['forgejo']}"]
    lines = [
        f"# First set-up of the target `{target.name}`",
        "",
        f"Compose project `{target.project}` in `{target.root}`"
        + (f" on `{target.ssh}`" if target.ssh else "") + ".",
        "Run these yourself, on that host. `deploy.py` runs none of them.",
        "",
        "## 1. Folders and the checkout",
        "",
        "```sh",
        f"mkdir -p {target.folder}/projects {target.folder}/endpoints"
        f" {target.folder}/forgejo-data {target.backups}",
        f"chown 1000:1000 {target.folder}/forgejo-data   # the forge writes as 1000",
        f"chmod 700 {target.folder} {target.backups}",
        f"git clone {repository} {target.checkout}",
        f"cd {target.checkout}",
        f"cp .env.example {target.folder}/.env && chmod 600 {target.folder}/.env",
        f"touch {target.folder}/providers.env && chmod 600 {target.folder}/providers.env",
        "for name in .env providers.env forgejo-data; do"
        " ln -s ../tommys_squad.deploy/$name $name; done",
        "```",
        "",
        "## 2. The secrets and names in its `.env`",
        "",
        f"Edit `{target.folder}/.env`. Every password, token and secret gets a",
        "value of its own (`openssl rand -hex 24`) — none is shared with another",
        "environment. These values are fixed by the target:",
        "",
        "```",
        *env,
        "```",
        "",
        "Model endpoints and provider keys: leave them empty for an environment",
        "that must not spend money, or set them as on the live one.",
        "",
    ]
    if domains:
        lines += [
            "## 3. DNS, nginx and the certificate",
            "",
            "Add an A record for " + " and ".join(f"`{name}`" for name in domains)
            + " to this host. Then, per name: install the vhost with its plain",
            "HTTP block, get the certificate, and reload.",
            "",
            "```sh",
        ]
        for name in domains:
            lines += [
                f"install -m 644 {name}.conf /etc/nginx/sites-available/{name}",
                f"ln -s ../sites-available/{name} /etc/nginx/sites-enabled/{name}",
            ]
        lines += [
            "nginx -t && systemctl reload nginx",
            *[f"certbot --nginx -d {name} --redirect" for name in domains],
            "nginx -t && systemctl reload nginx",
            "```",
            "",
            "The vhosts ask for the Basic Auth file `/etc/nginx/tommy.htpasswd`;",
            "use another per environment by editing `auth_basic_user_file`.",
            "",
        ]
    lines += [
        f"## {4 if domains else 3}. The first deploy",
        "",
        "```sh",
        f"scripts/deploy.sh {target.name} main",
        "```",
        "",
        "It finds nothing deployed, skips the drain and the backup, builds the",
        "images, renames the Compose file for this project and brings it up.",
        "",
    ]
    return "\n".join(lines), files


def setup(args) -> int:
    targets, _ci, _store = home()
    target = targets.get(args.target)
    if target is None:
        raise Refused(f"there is no target {args.target!r}")
    origin = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"],
                            capture_output=True, text=True).stdout.strip()
    # A new host has no key of this one's: name the address anyone can read.
    origin = re.sub(r"^git@github\.com:", "https://github.com/", origin)
    text, files = setup_text(target, origin or "<the repository's URL>")
    if not args.out:
        print(text)
        for name, body in files.items():
            print(f"----- {name}.conf -----\n{body}")
        return 0
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"SETUP-{target.name}.md").write_text(text, encoding="utf-8")
    for name, body in files.items():
        (out / f"{name}.conf").write_text(body, encoding="utf-8")
    print(f"written to {out}: SETUP-{target.name}.md"
          + "".join(f", {name}.conf" for name in files))
    return 0


# --- the command line ---------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="deploy a branch or commit to a target")
    run.add_argument("target")
    run.add_argument("ref")
    run.add_argument("--skip-ci", action="store_true",
                     help="do not ask the CI (only where the target allows it)")
    run.add_argument("--skip-e2e", action="store_true",
                     help="do not run the tiers (only where the target allows it)")
    run.add_argument("--confirm", default="",
                     help="a protected target's name, repeated")
    run.add_argument("--actor", default="", help="who asks; this user by default")
    run.add_argument("--attested", default="", help=argparse.SUPPRESS)
    run.add_argument("--no-follow", action="store_true",
                     help="start the deploy and return")
    commands.add_parser("execute").add_argument("id")
    status = commands.add_parser("status", help="the recorded deploys, or one")
    status.add_argument("id", nargs="?")
    status.add_argument("--follow", action="store_true")
    cancel = commands.add_parser("cancel", help="stop a deploy before its checkout")
    cancel.add_argument("id")
    commands.add_parser("serve", help="take the requests the panel filed")
    commands.add_parser("publish", help="write the targets and refs for the panel")
    first = commands.add_parser("setup", help="print a target's first set-up")
    first.add_argument("target")
    first.add_argument("--out", help="write the guide and the vhosts here")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return start(args)
        if args.command == "execute":
            return 0 if execute(deploys.checked_id(args.id)) == deploys.SUCCEEDED else 1
        if args.command == "serve":
            return serve()
        if args.command == "setup":
            return setup(args)
        targets, ci, store = home()
        if args.command == "publish":
            publish(targets, store, ci=ci)
            return 0
        if args.command == "cancel":
            job_id = deploys.checked_id(args.id)
            if store.load(job_id) is None:
                raise Refused(f"there is no deploy {job_id}")
            store.cancel(job_id, actor_here())
            store.audit("cancel", actor=actor_here(), job=job_id)
            print(f"deploy {job_id}: cancel asked — it is read until the"
                  f" checkout step begins")
            return 0
        job_id = deploys.checked_id(args.id) if args.id else None
        if job_id and args.follow:
            return follow(store, job_id)
        return describe(store, job_id)
    except Refused as refusal:
        print(f"deploy: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
