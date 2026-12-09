"""tests/test_deploy.py — a deploy, step by step, and the way back.

``scripts/deploy.py`` moves one target from the commit it runs to another one.
On the host this was written for the target is a live deployment beside two
unrelated applications, so the order of the steps and what happens when one
fails are the point, and both are proved here with no Docker and no git: every
command goes through one seam (``run``), and the test's :class:`World` is the
target as those commands see it.

- **Nothing is changed before it is safe to.** A red CI, failing tiers, Tasks
  that do not finish, a backup that is not a whole dump — each ends the deploy
  with the checkout where it was.
- **The builder is drained, never paused,** and only the projects that ran;
  whatever the deploy drained runs again when it ends, however it ends.
- **A failure after the checkout is rolled back,** and the database is put
  back from the backup exactly when the failed commit had migrated it.
- **It removes nothing.** No command of any scenario here prunes, and none
  takes a Compose project down.
"""

from __future__ import annotations

import dataclasses
import gzip
import importlib.util
import io
import json
import shlex
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import deploys  # noqa: E402

spec = importlib.util.spec_from_file_location("deploy", ROOT / "scripts" / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
sys.modules["deploy"] = deploy
spec.loader.exec_module(deploy)

OLD = "a" * 40
NEW = "b" * 40
SERVICES = ("forgejo", "forgejo-admin", "postgres", "bootstrap", "builder", "panel")
ONE_SHOT = ("forgejo-admin", "bootstrap")


def a_dump(path: Path, *, whole: bool = True) -> None:
    text = b"CREATE TABLE tasks ();\n"
    if whole:
        text += b"--\n-- PostgreSQL database dump complete\n--\n"
    with gzip.open(path, "wb") as handle:
        handle.write(text)


class World:
    """One target, as the deploy's commands see it.

    It keeps what a deploy reads and moves — the checkout's HEAD, the control
    rows, the schema, the containers — and answers each command from that, so
    an assertion about the end state is an assertion about what the commands
    did, in the order they ran. ``broken`` names what fails.
    """

    def __init__(self, target, *, deployed=True, migrates=False):
        self.target = target
        self.calls: list[list[str]] = []
        self.head, self.branch = OLD, "main"
        self.deployed = deployed
        self.schema = 52
        self.migrates = migrates          # NEW's bootstrap moves the schema to 53
        self.desired = {1: ("running", "panel"), 2: ("paused", "panel")}
        self.in_flight = [0]              # what each poll of the drain reads
        self.held = 0
        self.ci = (0, "success  ci / gate (push)\nci: success\n")
        self.broken: set[str] = set()
        self.dirty = ""
        self.restored = False
        self.stopped: list[str] = []
        self.up_at: list[str] = []        # the commit of every `up -d`
        self.database = target.database
        self.on_poll = None
        self.restarts = 0
        self.built: list = []
        self.extra: dict = {}             # services an overlay adds

    # -- the seam ------------------------------------------------------------------

    def say(self, text):
        pass

    def __call__(self, argv, *, cwd=None, capture=False, stdout_to=None,
                 stdin_from=None, env=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        code, out = self.answer(argv, stdout_to=stdout_to, stdin_from=stdin_from)
        return deploy.Ran(code, out)

    def lines(self) -> list[str]:
        return [" ".join(call) for call in self.calls]

    def answer(self, argv, *, stdout_to, stdin_from):
        if argv[0] == "git":
            return self.git(argv[3:])
        if "status.py" in argv[1] if len(argv) > 1 else False:
            return self.ci
        if len(argv) > 1 and argv[1].endswith("throwaway.py"):
            return (1 if "e2e" in self.broken and argv[2] == "run" else 0), ""
        if argv[:2] == ["docker", "compose"]:
            return self.compose(argv, stdout_to=stdout_to, stdin_from=stdin_from)
        if argv[:2] == ["docker", "inspect"]:
            if "crash-loop" in self.broken and self.head == NEW:
                self.restarts += 1
            return 0, f"/tomsquad-postgres-1 0\n/tomsquad-panel-1 {self.restarts}\n"
        raise AssertionError(f"a command the deploy has no business running: {argv}")

    def git(self, args):
        if args[0] == "status":
            return 0, self.dirty
        if args[0] == "fetch":
            return 0, ""
        if args[0] == "rev-parse" and args[1] == "HEAD":
            return 0, self.head + "\n"
        if args[0] == "rev-parse":
            name = args[-1].removesuffix("^{commit}")
            known = {"origin/main": NEW, NEW: NEW, OLD: OLD}
            return (0, known[name] + "\n") if name in known else (1, "")
        if args[0] == "symbolic-ref":
            return (0, self.branch + "\n") if self.branch else (1, "")
        if args[0] == "checkout":
            if "checkout" in self.broken and args[-1] == NEW:
                return 1, ""
            if "checkout-back" in self.broken and args[-1] != NEW:
                return 1, ""
            if args[-1] == NEW:
                self.head, self.branch = NEW, ""
            elif args[-1] == "main":
                self.head, self.branch = OLD, "main"
            else:
                self.head, self.branch = args[-1], ""
            return 0, ""
        raise AssertionError(f"git {args}")

    def compose(self, argv, *, stdout_to, stdin_from):
        rest = argv[2:]
        while rest and rest[0] in ("-f", "-p", "--project-directory", "--profile"):
            rest = rest[2:]
        verb = rest[0]
        if verb == "config" and "--services" in rest:
            return 0, "\n".join(SERVICES) + "\n"
        if verb == "config":
            return 0, json.dumps(self.model())
        if verb == "ps" and "-q" in rest:
            return 0, ("abc123\n" if self.deployed else "")
        if verb == "ps":
            return 0, "\n".join(json.dumps(entry) for entry in self.containers())
        if verb == "exec":
            return self.database_command(rest, stdout_to, stdin_from)
        if verb == "build":
            self.built.append(rest[1:])
            return (1 if "build" in self.broken and self.head == NEW else 0), ""
        if verb == "up" and rest[-1] == "postgres":
            return 0, ""
        if verb == "up":
            self.up_at.append(self.head)
            if "up" in self.broken and self.head == NEW:
                return 1, ""
            if "up-back" in self.broken and self.head != NEW:
                return 1, ""
            if self.head == NEW and self.migrates:
                self.schema = 53
            self.deployed = True
            return 0, ""
        if verb == "port":
            return 0, "127.0.0.1:8090\n"
        if verb == "stop":
            self.stopped.append(" ".join(rest[1:]))
            return 0, ""
        raise AssertionError(f"docker compose {rest}")

    def model(self) -> dict:
        return {"name": "tomsquad", "services": {
            "forgejo": {"image": "data.forgejo.org/forgejo/forgejo:16.0.3",
                        "container_name": "tomsquad-forgejo",
                        "ports": [{"host_ip": "127.0.0.1", "published": "3000",
                                   "target": 3000}]},
            "postgres": {"image": "postgres:17-alpine",
                         "environment": {"POSTGRES_DB": self.database}},
            "panel": {"image": "tomsquad-app:latest", "build": {"context": "/x"},
                      "ports": [{"host_ip": "127.0.0.1", "published": "8090",
                                 "target": 8090}]},
            "board-mcp": {"image": "tomsquad-app:latest", "build": {"context": "/x"},
                          "ports": [{"host_ip": "127.0.0.1", "published": "8091",
                                     "target": 8091}]},
            "builder": {"image": "tomsquad-app:latest", "build": {"context": "/x"}},
            "searxng": {"build": {"context": "/x/docker/searxng"}},
            **self.extra,
        }, "networks": {"tomsquad": {"name": "tomsquad"}},
            "volumes": {"pgdata": {"name": "tomsquad-pgdata"}}}

    def containers(self) -> list[dict]:
        found = []
        for service in SERVICES:
            entry = {"Service": service, "State": "running", "Health": "",
                     "ExitCode": 0}
            if service in ONE_SHOT:
                entry["State"] = "exited"
            if service == "bootstrap" and "bootstrap" in self.broken \
                    and self.head == NEW:
                entry["ExitCode"] = 1
            if service == "panel" and "panel" in self.broken and self.head == NEW:
                entry.update(State="running", Health="unhealthy")
            found.append(entry)
        return found

    def database_command(self, rest, stdout_to, stdin_from):
        script = rest[rest.index("-c") + 1]
        if script == deploy._DUMP:
            if "dump" in self.broken:
                return 1, ""
            a_dump(Path(stdout_to), whole="half-dump" not in self.broken)
            self.backup_schema = self.schema
            return 0, ""
        if script == deploy._RESTORE:
            assert stdin_from, "a restore reads the backup"
            if "restore" in self.broken:
                return 1, ""
            self.schema, self.restored = self.backup_schema, True
            return 0, ""
        assert script == deploy._PSQL
        statement = rest[-1]
        if "sql" in self.broken and self.head == NEW:
            return 1, ""
        if statement == deploy.SCHEMA:
            return 0, f"{self.schema}\n"
        if statement == deploy.DRAIN:
            self.desired = {key: (("draining", "deploy") if value[0] == "running"
                                  else value)
                            for key, value in self.desired.items()}
            return 0, ""
        if statement == deploy.RESUME:
            self.desired = {key: (("running", "deploy")
                                  if value == ("draining", "deploy") else value)
                            for key, value in self.desired.items()}
            return 0, ""
        if statement == deploy.HELD:
            return 0, f"{self.held}\n"
        if statement == deploy.IN_FLIGHT:
            if self.on_poll is not None:
                self.on_poll()
            count = self.in_flight.pop(0) if len(self.in_flight) > 1 \
                else self.in_flight[0]
            return 0, f"{count}\n"
        raise AssertionError(f"a statement the deploy does not own: {statement}")


class Clock:
    """Time that only passes when the deploy sleeps."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def a_target(tmp_path, **changes) -> deploys.Target:
    values = dict(name="live", root=tmp_path / "live", project="tomsquad",
                  protected=True)
    values.update(changes)
    target = deploys.Target(**values)
    (target.checkout / ".git").mkdir(parents=True)
    (target.checkout / "agentctl").mkdir()
    (target.checkout / ".env").write_text("", encoding="utf-8")
    (target.checkout / "agentctl" / "db.py").write_text(
        "EXPECTED_SCHEMA_VERSION = 52\n", encoding="utf-8")
    return target


CI = {"kind": "forgejo", "url": "http://forge:3000", "repository": "o/r",
      "token_file": "", "wait_s": 60}


def a_deploy(tmp_path, world=None, *, target=None, options=None, ci=CI,
             attested="", fetch=lambda url: 200, **world_args):
    target = target or a_target(tmp_path)
    world = world or World(target, **world_args)
    store = deploys.Store(tmp_path / "deploys")
    job = deploys.new_job({"id": deploys.new_id(target.name), "target": target.name,
                           "ref": "main", "options": options or {},
                           "requested_by": "tester", "attested": attested})
    clock = Clock()
    runner = deploy.Deploy(target, job, store, ci=ci, run=world, clock=clock,
                           sleep=clock.sleep, fetch=fetch)
    if world.migrates:
        # What the checked-out commit expects follows the checkout.
        real_expected = runner.expected_schema
        runner.expected_schema = lambda: 53 if world.head == NEW else real_expected()
    return runner, world, store, job


def states(job) -> dict:
    return {step["key"]: step["state"] for step in job["steps"]}


def position(world, needle: str) -> int:
    for index, line in enumerate(world.lines()):
        if needle in line:
            return index
    raise AssertionError(f"no command with {needle!r} ran:\n" + "\n".join(world.lines()))


def last_position(world, needle: str) -> int:
    found = [index for index, line in enumerate(world.lines()) if needle in line]
    assert found, f"no command with {needle!r} ran"
    return found[-1]


def ran(world, needle: str) -> bool:
    return any(needle in line for line in world.lines())


# --- the way through -----------------------------------------------------------------


def test_a_deploy_runs_every_step_in_order_and_ends_on_the_commit(tmp_path):
    runner, world, store, job = a_deploy(tmp_path)

    assert runner.execute() == "succeeded"

    assert [step["key"] for step in job["steps"]] == [
        key for key, _title in deploys.STEPS]
    assert set(states(job).values()) == {"done"}
    assert world.head == NEW and world.up_at == [NEW]
    assert job["commit"] == NEW and job["previous"]["commit"] == OLD
    order = [position(world, needle) for needle in (
        "status.py", "throwaway.py run", deploy.DRAIN, "pg_dump",
        f"checkout --quiet --detach {NEW}", "squad build board-mcp", " up -d", deploy.RESUME)]
    assert order == sorted(order), world.lines()
    assert store.load(job["id"])["state"] == "succeeded"


def test_only_a_running_project_is_drained_and_it_runs_again(tmp_path):
    """A pause is the human's: the deploy neither lifts it nor claims it."""
    runner, world, _store, job = a_deploy(tmp_path)

    runner.execute()

    assert world.desired[1][0] == "running"
    assert world.desired[2] == ("paused", "panel")


def test_the_drain_waits_until_no_task_runs(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    world.in_flight = [2, 2, 1, 0]

    assert runner.execute() == "succeeded"
    assert world.in_flight == [0]
    assert position(world, deploy.IN_FLIGHT) < position(world, "pg_dump")


def test_tasks_held_by_a_pause_are_named_and_not_waited_for(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    world.held = 2

    assert runner.execute() == "succeeded"
    assert "2 Task(s) of a paused project" in deploys.step_of(job, "drain")["detail"]


# --- nothing changes before it is safe to --------------------------------------------


@pytest.mark.parametrize("code, said", [(1, "red"), (3, "still running"),
                                        (4, "not tested"), (2, "could not be asked")])
def test_a_ci_that_is_not_green_ends_the_deploy_before_anything_moves(
        tmp_path, code, said):
    runner, world, _store, job = a_deploy(tmp_path)
    world.ci = (code, "")

    assert runner.execute() == "failed"

    assert said in job["error"]
    assert states(job)["ci"] == "failed" and states(job)["e2e"] == "pending"
    assert world.head == OLD
    assert not ran(world, deploy.DRAIN) and not ran(world, "checkout")
    assert job["rollback"] is None


def test_no_named_ci_is_not_a_green_one(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, ci=None)

    assert runner.execute() == "failed"
    assert "no CI is named" in job["error"] and world.head == OLD


def test_a_callers_attestation_stands_for_the_ci_and_is_recorded(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, ci=None,
                                          attested="success, read by tester")

    assert runner.execute() == "succeeded"
    assert not ran(world, "status.py")
    assert "attested by the caller" in deploys.step_of(job, "ci")["detail"]


def test_skipped_steps_are_recorded_as_skipped(tmp_path):
    target = a_target(tmp_path, name="dev", protected=False,
                      may_skip=("ci", "e2e"))
    runner, world, _store, job = a_deploy(
        tmp_path, target=target, options={"skip_ci": True, "skip_e2e": True})

    assert runner.execute() == "succeeded"
    assert states(job)["ci"] == "skipped" and states(job)["e2e"] == "skipped"
    assert not ran(world, "status.py") and not ran(world, "throwaway.py")


def test_failing_tiers_end_the_deploy_before_anything_moves(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    world.broken.add("e2e")

    assert runner.execute() == "failed"
    assert world.head == OLD and not ran(world, deploy.DRAIN)


def test_the_tiers_run_in_a_throwaway_of_the_commit_from_the_targets_checkout(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)

    runner.execute()

    line = world.lines()[position(world, "throwaway.py run")]
    assert f"--ref {NEW}" in line and "--name tomsquad-e2e-bbbbbbbbbbbb" in line
    assert f"--repo {runner.target.checkout}" in line


def test_a_checkout_with_local_changes_is_refused(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    world.dirty = " M docker-compose.yml\n"

    assert runner.execute() == "failed"
    assert "local changes" in job["error"] and not ran(world, "fetch")


def test_tasks_that_never_finish_end_the_deploy_and_release_the_builder(tmp_path):
    target = a_target(tmp_path, drain_timeout_s=30)
    runner, world, _store, job = a_deploy(tmp_path, target=target)
    world.in_flight = [1]

    assert runner.execute() == "failed"

    assert "still running after 30 s" in job["error"]
    assert world.head == OLD and not ran(world, "pg_dump")
    assert world.desired[1][0] == "running", "the builder was left drained"
    assert job["rollback"] is None


def test_a_cancel_is_read_while_the_drain_waits(tmp_path):
    runner, world, store, job = a_deploy(tmp_path)
    world.in_flight = [1]
    polls = []

    def cancel_on_the_second_poll():
        polls.append(1)
        if len(polls) == 2:
            store.cancel(job["id"], "tester")

    world.on_poll = cancel_on_the_second_poll

    assert runner.execute() == "cancelled"
    assert world.head == OLD and world.desired[1][0] == "running"
    assert states(job)["drain"] == "cancelled"


def test_a_cancel_after_the_checkout_is_not_read(tmp_path):
    """Past the checkout a deploy finishes or rolls back; it is never left half."""
    runner, world, store, job = a_deploy(tmp_path)
    real = world.git

    def cancel_at_the_checkout(args):
        if args[0] == "checkout":
            store.cancel(job["id"], "tester")
        return real(args)

    world.git = cancel_at_the_checkout

    assert runner.execute() == "succeeded"


@pytest.mark.parametrize("fault", ["dump", "half-dump"])
def test_without_a_whole_backup_nothing_is_deployed(tmp_path, fault):
    runner, world, _store, job = a_deploy(tmp_path)
    world.broken.add(fault)

    assert runner.execute() == "failed"

    assert states(job)["backup"] == "failed"
    assert world.head == OLD and not ran(world, "checkout")
    assert world.desired[1][0] == "running"


def test_the_backup_is_the_targets_own_and_private(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)

    runner.execute()

    backup = Path(job["backup"])
    assert backup.parent == runner.target.backups
    assert backup.name == f"deploy-{job['id']}.sql.gz"
    assert backup.stat().st_mode & 0o077 == 0
    assert job["previous"]["schema"] == 52


# --- the way back --------------------------------------------------------------------


@pytest.mark.parametrize("fault, step", [("checkout", "checkout"), ("build", "up"),
                                         ("up", "up"), ("bootstrap", "up"),
                                         ("panel", "health")])
def test_a_failure_after_the_checkout_is_rolled_back(tmp_path, fault, step):
    runner, world, _store, job = a_deploy(tmp_path)
    world.broken.add(fault)

    assert runner.execute() == "rolled_back"

    assert states(job)[step] == "failed" and states(job)["rollback"] == "done"
    assert world.head == OLD and world.branch == "main"
    assert world.up_at[-1] == OLD, "the previous commit was not brought up again"
    assert world.desired[1][0] == "running"
    assert job["rollback"] == {"state": "done", "restored_database": False,
                               "detail": job["rollback"]["detail"]}
    assert not world.restored, "a database nobody migrated was replaced"


def test_a_panel_that_does_not_answer_is_a_failed_health_check(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    runner.fetch = lambda url: 0 if world.head == NEW else 200

    assert runner.execute() == "rolled_back"
    assert "answered nothing" in job["error"]


def test_a_service_that_keeps_restarting_is_not_up(tmp_path):
    """Between two crashes a container reads `running`. One look is not a
    health check: its restart count must stand still over a second one."""
    runner, world, _store, job = a_deploy(tmp_path)
    world.broken.add("crash-loop")

    assert runner.execute() == "rolled_back"
    assert "tomsquad-panel-1 keeps restarting" in job["error"]
    assert world.head == OLD


def test_a_schema_the_code_does_not_expect_is_a_failed_health_check(tmp_path):
    """The commit expects a migration its bootstrap did not make."""
    runner, world, _store, job = a_deploy(tmp_path)
    runner.expected_schema = lambda: 53 if world.head == NEW else 52

    assert runner.execute() == "rolled_back"
    assert "schema 52" in job["error"] and "expects 53" in job["error"]
    assert not world.restored


def test_a_migrated_database_is_put_back_from_the_backup(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, migrates=True)
    world.broken.add("panel")

    assert runner.execute() == "rolled_back"

    assert world.restored and world.schema == 52
    assert job["rollback"]["restored_database"] is True
    order = [last_position(world, needle) for needle in (
        "checkout --quiet main", " stop ", "gunzip -c", "squad build board-mcp")]
    assert order == sorted(order), world.lines()
    assert "postgres" not in world.stopped[0].split(), \
        "the database was stopped for its own restore"
    assert world.up_at[-1] == OLD and world.desired[1][0] == "running"


def test_a_database_that_cannot_be_asked_is_judged_by_what_the_commit_expects(tmp_path):
    """The failed commit expects a later schema and the database does not
    answer: it may have migrated, so the backup is what is trusted."""
    runner, world, _store, job = a_deploy(tmp_path, migrates=True)
    world.broken.update({"up", "sql"})

    assert runner.execute() == "rolled_back"
    assert world.restored


def test_a_rollback_that_fails_says_so_and_leaves_the_builder_drained(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path)
    world.broken.update({"up", "up-back"})

    assert runner.execute() == "rollback_failed"

    assert states(job)["rollback"] == "failed"
    assert job["rollback"]["state"] == "failed"
    assert world.desired[1][0] == "draining", \
        "work was released onto a stack nobody could bring up"


def test_a_backup_that_went_bad_is_not_restored(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, migrates=True)
    world.broken.add("panel")
    checked = []

    def check(path):
        checked.append(path)
        if len(checked) > 1:
            raise deploy.Failed("the backup is not a readable dump")
        return 10

    runner.dump_check = check

    assert runner.execute() == "rollback_failed"
    assert not world.restored and not ran(world, "gunzip -c")


# --- the first deploy of a target ------------------------------------------------------


def test_a_first_deploy_has_nothing_to_drain_and_nothing_to_back_up(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, deployed=False)

    assert runner.execute() == "succeeded"
    assert states(job)["drain"] == "skipped" and states(job)["backup"] == "skipped"
    assert not ran(world, "pg_dump") and not ran(world, deploy.DRAIN)


def test_a_failed_first_deploy_stops_what_it_started_and_removes_nothing(tmp_path):
    runner, world, _store, job = a_deploy(tmp_path, deployed=False)
    world.broken.add("up")

    assert runner.execute() == "rolled_back"
    assert world.head == OLD and world.stopped == [""]
    assert world.up_at == [NEW]


# --- a project of its own ---------------------------------------------------------------


def a_dev(tmp_path) -> deploys.Target:
    return a_target(tmp_path, name="dev", root=tmp_path / "dev",
                    project="tomsquad-dev", protected=False,
                    ports={"forgejo": 3100, "panel": 8190, "board-mcp": 8191})


def test_an_image_several_services_share_is_built_once(tmp_path):
    """Six services run one image. Built in one `compose build` they are six
    builds racing to write one tag, and on a daemon that has never built it
    all but the first fail with "already exists" — the first deploy to a new
    host. One service per image is named instead."""
    runner, world, _store, job = a_deploy(tmp_path)

    assert runner.execute() == "succeeded"

    assert world.built == [["board-mcp", "searxng"]]


def test_the_committed_project_is_run_from_its_own_file(tmp_path):
    """Wherever the runner was started: the file and its directory are named,
    so no Compose command of a deploy depends on the current directory."""
    runner, world, _store, job = a_deploy(tmp_path)

    runner.execute()

    composed = [call for call in world.calls if call[:2] == ["docker", "compose"]]
    checkout = str(runner.target.checkout)
    assert composed and all(
        call[2:6] == ["-f", f"{checkout}/docker-compose.yml",
                      "--project-directory", checkout] for call in composed)


def test_a_target_with_its_own_project_is_addressed_by_that_name_alone(tmp_path):
    target = a_dev(tmp_path)
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)

    assert runner.execute() == "succeeded"

    composed = [call for call in world.calls
                if call[:2] == ["docker", "compose"] and "--profile" not in call]
    assert composed and all(
        call[2:6] == ["-f", str(target.compose_file), "-p", "tomsquad-dev"]
        for call in composed), composed


def test_its_compose_model_shares_no_name_and_no_port_with_another(tmp_path):
    target = a_dev(tmp_path)
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)

    runner.execute()

    model = json.loads(target.compose_file.read_text(encoding="utf-8"))
    assert model["name"] == "tomsquad-dev"
    assert model["services"]["forgejo"]["container_name"] == "tomsquad-dev-forgejo"
    assert model["networks"]["tomsquad"]["name"] == "tomsquad-dev-tomsquad"
    assert model["volumes"]["pgdata"]["name"] == "tomsquad-dev-pgdata"
    assert model["services"]["panel"]["image"] == "tomsquad-app:tomsquad-dev"
    published = {name: service["ports"][0]["published"]
                 for name, service in model["services"].items() if "ports" in service}
    assert published == {"forgejo": "3100", "panel": "8190", "board-mcp": "8191"}
    assert all(service["ports"][0]["host_ip"] == "127.0.0.1"
               for service in model["services"].values() if "ports" in service)
    assert target.compose_file.stat().st_mode & 0o077 == 0, \
        "the resolved model carries the target's secrets"


def test_an_overlay_and_its_profile_are_part_of_the_resolved_model(tmp_path):
    """`compose.local.yml` adds the model server under the profile `model`.
    The target names both: the model is resolved with them, and the service
    starts with `up -d` like every other — the renamed file has no profile
    left on it to wait for."""
    target = dataclasses.replace(a_dev(tmp_path), overlays=("compose.local.yml",),
                                 profiles=("model",))
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)
    world.extra = {"model": {"image": "llama@sha256:1", "profiles": ["model"]}}

    assert runner.execute() == "succeeded"

    checkout = str(target.checkout)
    resolve = next(call for call in world.calls
                   if call[:2] == ["docker", "compose"] and "config" in call
                   and "--format" in call and "-p" not in call)
    assert resolve[2:] == [
        "-f", f"{checkout}/docker-compose.yml", "-f", f"{checkout}/compose.local.yml",
        "--profile", "tools", "--profile", "model", "config", "--format", "json"]
    model = json.loads(target.compose_file.read_text(encoding="utf-8"))
    assert "profiles" not in model["services"]["model"]


def test_a_slice_bounds_every_container_and_every_sandbox(tmp_path):
    """One cgroup for the whole target: its services by `cgroup_parent`, the
    Sandboxes the builder starts by the variable the builder hands on."""
    target = dataclasses.replace(a_dev(tmp_path), slice="tomsquad-dev.slice")
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)

    assert runner.execute() == "succeeded"

    model = json.loads(target.compose_file.read_text(encoding="utf-8"))
    assert {service.get("cgroup_parent") for service in model["services"].values()} \
        == {"tomsquad-dev.slice"}
    assert model["services"]["builder"]["environment"]["SANDBOX_CGROUP_PARENT"] \
        == "tomsquad-dev.slice"


def test_a_database_name_another_environment_may_have_is_refused(tmp_path):
    """The builder sweeps Sandboxes by the database's name."""
    target = a_dev(tmp_path)
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)
    world.database = "tomsquad"

    assert runner.execute() == "rolled_back"
    assert "POSTGRES_DB=tomsquad_dev" in job["error"]
    assert not ran(world, "squad build board-mcp")


def test_a_target_without_its_env_is_the_owners_to_fill(tmp_path):
    target = a_dev(tmp_path)
    (target.checkout / ".env").unlink()
    runner, world, _store, job = a_deploy(tmp_path, target=target, deployed=False)

    assert runner.execute() == "rolled_back"
    assert "docs/DEPLOY.md" in job["error"]


# --- it removes nothing ------------------------------------------------------------------


SCENARIOS = [
    dict(), dict(deployed=False), dict(migrates=True, broken={"panel"}),
    dict(broken={"up"}), dict(broken={"up", "up-back"}),
    dict(deployed=False, broken={"up"}), dict(broken={"e2e"}),
]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_no_command_prunes_and_none_takes_a_project_down(tmp_path, scenario):
    scenario = dict(scenario)
    broken = scenario.pop("broken", set())
    runner, world, _store, job = a_deploy(tmp_path, **scenario)
    world.broken.update(broken)

    runner.execute()

    for call in world.calls:
        if len(call) > 1 and call[1].endswith("throwaway.py"):
            # The throwaway's own removal, of a throwaway's name and no other.
            assert call[2] != "down" or call[call.index("--name") + 1].startswith(
                "tomsquad-e2e-")
            continue
        assert "prune" not in call, call
        assert "down" not in call and "rm" not in call, call
        assert "-v" not in call and "--volumes" not in call, call


def test_the_script_names_no_prune_and_no_down_of_its_own():
    """What the scenarios show for the commands that ran, for all the others:
    the only `down` in the file is the throwaway's, by a throwaway's name."""
    source = (ROOT / "scripts" / "deploy.py").read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    assert '"prune"' not in code and "'prune'" not in code
    assert code.count('"down"') == 1
    assert '"down", "--name", name' in code
    assert '"--volumes"' not in code and '"-v"' not in code


# --- the log ---------------------------------------------------------------------------


def test_what_a_command_is_asked_for_is_not_written_to_the_log(tmp_path):
    """The resolved Compose model is read this way, and it carries secrets."""
    log = tmp_path / "log.txt"
    shell = deploy.Shell(log)

    answer = shell(["sh", "-c", "echo PANEL_PASSWORD=hunter2"], capture=True)
    shell(["sh", "-c", "echo building; exit 3"])

    assert answer == deploy.Ran(0, "PANEL_PASSWORD=hunter2\n")
    text = log.read_text(encoding="utf-8")
    assert "hunter2\n" not in text.replace("echo PANEL_PASSWORD=hunter2", "")
    assert "building" in text and "exit 3" in text
    assert log.stat().st_mode & 0o077 == 0


def test_a_dump_and_its_restore_go_through_files(tmp_path):
    shell = deploy.Shell(tmp_path / "log.txt")
    dump = tmp_path / "out.bin"

    shell(["sh", "-c", "printf abc"], stdout_to=dump)
    back = shell(["cat"], stdin_from=dump, capture=True)

    assert dump.read_bytes() == b"abc" and back.out == "abc"


def test_a_dump_is_whole_or_it_is_refused(tmp_path):
    whole, half, empty, torn = (tmp_path / name for name in
                                ("whole.gz", "half.gz", "empty.gz", "torn.gz"))
    a_dump(whole)
    a_dump(half, whole=False)
    empty.write_bytes(b"")
    torn.write_bytes(whole.read_bytes()[:-6])

    assert deploy.verified_dump(whole) == whole.stat().st_size
    for path in (half, empty, torn):
        with pytest.raises(deploy.Failed):
            deploy.verified_dump(path)


# --- the runner: requests, the lock, what is left behind ----------------------------------


TARGETS = """
targets:
  live:
    root: /opt/tommys_squad
    project: tomsquad
    protected: true
  dev:
    root: /opt/tommys_squad/dev
    project: tomsquad-dev
    ports: {forgejo: 3100, panel: 8190, board-mcp: 8191}
    domains: {panel: dev.tommy.example.org, forgejo: git.dev.tommy.example.org}
    may_skip: [ci, e2e]
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "deploy-targets.yaml").write_text(TARGETS, encoding="utf-8")
    monkeypatch.setattr(deploy, "FOLDER", tmp_path)
    monkeypatch.setattr(deploy, "publish", lambda targets, store, **kw: {})
    return tmp_path


class Scripted:
    """A deploy that only records that it ran."""

    ran: list = []

    def __init__(self, target, job, store, *, ci=None):
        self.job, self.store = job, store

    def execute(self):
        Scripted.ran.append(self.job["id"])
        self.job["state"] = "succeeded"
        self.store.save(self.job)
        return "succeeded"


def test_serve_takes_a_request_and_runs_it(folder):
    Scripted.ran = []
    store = deploys.Store(folder / "deploys")
    asked = deploys.request({"dev": {"protected": False, "may_skip": ["e2e"]}},
                            target="dev", ref="main",
                            options={"skip_e2e": True}, actor="panel")
    store.file(asked)

    assert deploy.serve(make=Scripted) == 0

    assert Scripted.ran == [asked["id"]]
    assert store.pending() == []
    job = store.load(asked["id"])
    assert job["state"] == "succeeded" and job["options"]["skip_e2e"] is True
    assert [entry["action"] for entry in store.audited()] == ["started", "finished"]


def test_serve_grants_a_request_against_the_owners_file_not_the_panels_word(folder):
    """A request file is a wish. One that skips a step of the protected
    target, or does not repeat its name, is recorded as refused and not run."""
    Scripted.ran = []
    store = deploys.Store(folder / "deploys")
    for asked in ({"id": deploys.new_id("live", 1), "kind": "deploy",
                   "target": "live", "ref": "main", "requested_by": "panel",
                   "options": {"skip_e2e": True}, "confirm": "live"},
                  {"id": deploys.new_id("live", 2), "kind": "deploy",
                   "target": "live", "ref": "main", "requested_by": "panel",
                   "options": {}},
                  {"id": deploys.new_id("live", 3), "kind": "deploy",
                   "target": "live", "ref": "--upload-pack=x",
                   "requested_by": "panel", "options": {}, "confirm": "live"}):
        store.file(asked)

    deploy.serve(make=Scripted)

    assert Scripted.ran == []
    jobs = store.jobs()
    assert len(jobs) == 3 and {job["state"] for job in jobs} == {"failed"}
    assert all(job["error"].startswith("refused: ") for job in jobs)


def test_an_attestation_is_never_taken_from_a_request_file(folder):
    Scripted.ran = []
    store = deploys.Store(folder / "deploys")
    asked = deploys.request({"dev": {"protected": False, "may_skip": []}},
                            target="dev", ref="main", actor="panel")
    store.file({**asked, "attested": "trust me"})

    deploy.serve(make=Scripted)

    assert store.load(asked["id"])["attested"] == ""


def test_a_refresh_request_is_answered_with_a_publish(folder, monkeypatch):
    published = []
    monkeypatch.setattr(deploy, "publish",
                        lambda targets, store, **kw: published.append(sorted(targets)))
    store = deploys.Store(folder / "deploys")
    store.file(deploys.refresh_request("panel"))

    deploy.serve(make=Scripted)

    assert published == [["dev", "live"]], "one publish answers it"
    assert store.pending() == []


def test_publishing_reads_the_refs_and_what_each_target_runs(tmp_path):
    """The branches and the newest commits of `origin`, and each local
    target's own HEAD — what the view offers and what it calls deployed."""
    targets, _ci = deploys.parse_targets(__import__("yaml").safe_load(TARGETS))
    store = deploys.Store(tmp_path / "deploys")

    def run(argv, *, capture=False, **kw):
        argv = [str(part) for part in argv]
        if "for-each-ref" in argv:
            return deploy.Ran(0, f"origin/HEAD\t{NEW}\t2026-12-08T10:00:00+00:00\tx\n"
                                 f"origin/main\t{NEW}\t2026-12-08T10:00:00+00:00\tthe newest\n"
                                 f"origin/feat/x\t{OLD}\t2026-12-07T10:00:00+00:00\tolder\n")
        if "log" in argv:
            assert argv[-1] == "origin/main"
            return deploy.Ran(0, f"{NEW}\t2026-12-08T10:00:00+00:00\tthe newest\n")
        if "rev-parse" in argv:
            return deploy.Ran(0 if "/dev/" in argv[2] else 128, OLD + "\n")
        return deploy.Ran(0, "")

    refs = deploy.publish(targets, store, run=run, clock=lambda: 10)

    assert refs["default"] == "main" and refs["ci"] is None
    assert [branch["name"] for branch in refs["branches"]] == ["main", "feat/x"]
    assert refs["commits"] == [{"commit": NEW, "at": "2026-12-08T10:00:00+00:00",
                                "subject": "the newest"}]
    assert refs["deployed"] == {"dev": OLD}
    assert store.refs() == refs and sorted(store.targets()["targets"]) == ["dev", "live"]


@pytest.mark.parametrize("code, state", [(0, "success"), (1, "failure"),
                                         (3, "pending"), (4, "not tested")])
def test_publishing_records_what_the_ci_says_about_the_default_branch(
        tmp_path, code, state):
    """For the home page, which asks nobody itself. Asked once, not waited
    for; a CI that could not be asked is recorded as nothing, not as red."""
    targets, _ci = deploys.parse_targets(__import__("yaml").safe_load(TARGETS))
    store = deploys.Store(tmp_path / "deploys")
    asked = []

    def run(argv, *, capture=False, env=None, **kw):
        argv = [str(part) for part in argv]
        if "for-each-ref" in argv:
            return deploy.Ran(0, f"origin/main\t{NEW}\t2026-12-08T10:00:00+00:00\tx\n")
        if argv[1].endswith("status.py"):
            asked.append((argv[2:], env["CI_KIND"]))
            return deploy.Ran(code, "")
        return deploy.Ran(0, "")

    refs = deploy.publish(targets, store, ci=CI, run=run)

    assert asked == [([NEW], "forgejo")]
    assert refs["ci"] == {"commit": NEW, "state": state}
    assert deploy.ci_verdict(CI, NEW, lambda *a, **k: deploy.Ran(2, "")) is None


def test_one_deploy_at_a_time(folder):
    store = deploys.Store(folder / "deploys")
    job = deploys.new_job({"id": deploys.new_id("dev"), "target": "dev",
                           "ref": "main", "requested_by": "tester"})
    store.save(job)

    with deploy.Lock(store):
        assert deploy.execute(job["id"], make=Scripted) == "failed"

    assert "another deploy is running" in store.load(job["id"])["error"]


def test_a_deploy_whose_process_is_gone_is_closed_by_the_next(folder):
    """One that had begun its checkout may have left the target between two
    commits: that is the state that asks for a person."""
    Scripted.ran = []
    store = deploys.Store(folder / "deploys")
    early = deploys.new_job({"id": deploys.new_id("dev", 10), "target": "dev",
                             "ref": "main", "requested_by": "tester"})
    early["state"] = "running"
    late = deploys.new_job({"id": deploys.new_id("dev", 20), "target": "dev",
                            "ref": "main", "requested_by": "tester"})
    late["state"] = "running"
    deploys.step_of(late, "checkout")["state"] = "running"
    mine = deploys.new_job({"id": deploys.new_id("dev", 30), "target": "dev",
                            "ref": "main", "requested_by": "tester"})
    for job in (early, late, mine):
        store.save(job)

    assert deploy.execute(mine["id"], make=Scripted) == "succeeded"

    assert store.load(early["id"])["state"] == "failed"
    assert store.load(late["id"])["state"] == "rollback_failed"
    assert "between two commits" in store.load(late["id"])["error"]


def test_a_runner_told_to_stop_fails_the_step_it_is_in_and_rolls_back(folder, tmp_path):
    """SIGTERM is not the end of the process: it is a failed step, so a deploy
    that had moved the checkout goes back like after any other failure."""
    import os
    import signal

    world_box = {}

    def make(target, job, store, *, ci=None):
        target = a_target(tmp_path)
        runner, world, _store, _job = a_deploy(tmp_path, target=target)
        runner.job, runner.store = job, store
        world_box["world"] = world
        real = world.compose

        def stop_at_the_build(argv, **kw):
            if "build" in argv[2:] and world.head == NEW:
                os.kill(os.getpid(), signal.SIGTERM)
            return real(argv, **kw)

        world.compose = stop_at_the_build
        return runner

    store = deploys.Store(folder / "deploys")
    job = deploys.new_job({"id": deploys.new_id("dev"), "target": "dev",
                           "ref": "main", "requested_by": "tester"})
    store.save(job)
    before = signal.getsignal(signal.SIGTERM)

    assert deploy.execute(job["id"], make=make) == "rolled_back"

    assert "told to stop" in store.load(job["id"])["error"]
    assert world_box["world"].head == OLD
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_target_on_another_host_is_not_deployed_from_a_request(folder):
    (folder / "deploy-targets.yaml").write_text(
        TARGETS + "    ssh: root@example.org\n", encoding="utf-8")
    store = deploys.Store(folder / "deploys")
    job = deploys.new_job({"id": deploys.new_id("dev"), "target": "dev",
                           "ref": "main", "requested_by": "tester"})
    store.save(job)

    assert deploy.execute(job["id"], make=Scripted) == "failed"
    assert "not one this host deploys" in store.load(job["id"])["error"]


# --- a target on another host --------------------------------------------------------------


class Recorder:
    def __init__(self, ci_code=0):
        self.calls, self.ci_code = [], ci_code

    def __call__(self, argv, *, cwd=None, capture=False, env=None, **kw):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[0] == "git" and "rev-parse" in argv:
            return deploy.Ran(0, NEW + "\n")
        if len(argv) > 1 and argv[1].endswith("status.py"):
            return deploy.Ran(self.ci_code, "ci: said\n")
        if argv[0] == "ssh":
            return deploy.Ran(0, "deploy 20261208-120000-live-abcd started\n")
        return deploy.Ran(0, "")


def a_remote(tmp_path):
    target = deploys.Target(name="live", root=Path("/opt/tommys_squad"),
                            project="tomsquad", ssh="root@example.org",
                            protected=True)
    asked = deploys.request({"live": target.public()}, target="live", ref="main",
                            confirm="live", actor="tester@pc")
    return target, asked


def test_a_red_ci_here_ends_a_remote_deploy_before_the_host_is_touched(tmp_path):
    target, asked = a_remote(tmp_path)
    run = Recorder(ci_code=1)

    with pytest.raises(deploys.Refused) as refusal:
        deploy.remote(target, asked, CI, "live", follow_it=False, run=run)

    assert "nothing was sent" in str(refusal.value)
    assert not any(call[0] == "ssh" for call in run.calls)


def test_a_remote_deploy_hands_the_commit_and_the_verdict_to_the_hosts_runner(tmp_path):
    target, asked = a_remote(tmp_path)
    run = Recorder()

    assert deploy.remote(target, asked, CI, "live", follow_it=False, run=run) == 0

    ssh = next(call for call in run.calls if call[0] == "ssh")
    assert ssh[:4] == ["ssh", "-o", "BatchMode=yes", "root@example.org"]
    sent = ssh[-1]
    assert "/opt/tommys_squad/public_tommys_squad/scripts/deploy.py run live " + NEW in sent
    assert "--confirm live" in sent and "--no-follow" in sent
    # One string for the host's shell: read back the way that shell reads it,
    # the verdict is one argument, whatever it contains.
    argv = shlex.split(sent)
    assert argv[argv.index("--attested") + 1] == (
        "success for bbbbbbbbbbbb at http://forge:3000, read by tester@pc")
    assert argv[argv.index("--actor") + 1] == "tester@pc"


# --- the first set-up is printed, not run ---------------------------------------------------


def test_the_setup_of_a_target_is_words_and_files(tmp_path):
    targets, _ci = deploys.parse_targets(__import__("yaml").safe_load(TARGETS))

    text, files = deploy.setup_text(targets["dev"], "https://example.org/repo.git")

    assert "POSTGRES_DB=tomsquad_dev" in text
    assert "FORGEJO_ROOT_URL=https://git.dev.tommy.example.org/" in text
    assert "certbot --nginx -d dev.tommy.example.org --redirect" in text
    assert "scripts/deploy.sh dev main" in text
    assert sorted(files) == ["dev.tommy.example.org", "git.dev.tommy.example.org"]
    assert "proxy_pass http://127.0.0.1:8190;" in files["dev.tommy.example.org"]
    assert "proxy_pass http://127.0.0.1:3100;" in files["git.dev.tommy.example.org"]
    assert "{{" not in "".join(files.values())


def test_following_a_job_prints_its_steps_and_answers_its_result(tmp_path):
    store = deploys.Store(tmp_path / "deploys")
    job = deploys.new_job({"id": deploys.new_id("dev"), "target": "dev",
                           "ref": "main", "requested_by": "tester"})
    deploys.step_of(job, "prepare").update(state="done", detail="bbbb, from aaaa")
    deploys.step_of(job, "ci").update(state="failed", detail="the CI is red")
    job.update(state="failed", error="the CI is red")
    store.save(job)
    out = io.StringIO()

    assert deploy.follow(store, job["id"], out=out) == 1
    text = out.getvalue()
    assert "done      Commit resolved" in text and "the CI is red" in text
    assert text.count("CI status of the commit") == 1
