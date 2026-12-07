"""tests/test_deploy_pointer.py — the deployment pointer.

The deployment's values and its forge state live beside the repository,
in ``../tommys_squad.deploy/``, and the three names a service must open by a
fixed name are symbolic links into it. The assertion is about **where the bytes
are**, not about what Compose says: the Compose side is
``tests/test_compose_shape.py``'s own question, and it is left unchanged —
that is the point of a pointer rather than a moved path.

The pointer has to resolve where Compose is run *from inside* a container
too, because two services run this Compose project from inside. ``check`` is the
gate, and its browser step runs ``docker compose run --rm browser``;
``release`` is the human's own command. Each is handed the
deployment's own ``.env`` read-only at the path the symlink names, so the
commands below are the commands those two services run.

A repository with no deployment beside it — a fresh clone — reads as absent and
skips. So does a checkout that carries no pointer at all. A **dangling** pointer
is not "absent": it is a broken pointer, and inside the gate it is exactly the
defect these tests guard against, so these tests run there and say so.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
from pathlib import Path

import pytest
import yaml

from _support import requires_docker

REPO = Path(__file__).resolve().parent.parent
DEPLOY = REPO.parent / "tommys_squad.deploy"
#: The pointer itself: the name Compose opens, whatever it resolves to.
POINTER = REPO / ".env"

#: The three names, and what each points at.
POINTERS = {
    ".env": "the deployment file",
    "providers.env": "the provider keys",
    "forgejo-data": "the forge's data directory",
}


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "safe.directory=*", *args],
                          cwd=REPO, capture_output=True, text=True)


#: The three names need a deployment beside the checkout: a fresh clone has
#: none, and reading as absent is the rule.
NO_DEPLOYMENT = pytest.mark.skipif(
    not DEPLOY.is_dir(),
    reason=f"no deployment beside the repository ({DEPLOY}): a fresh clone reads as absent")

#: The container questions are about the pointer, so they are asked wherever a pointer
#: exists — including where it dangles, which is the defect and not an absence.
NO_POINTER = pytest.mark.skipif(
    not POINTER.is_symlink() and not DEPLOY.is_dir(),
    reason="this checkout carries no pointer and no deployment beside it")


# --- where the bytes are ---------------------------------------------------------

@NO_DEPLOYMENT
@pytest.mark.parametrize("name", sorted(POINTERS))
def test_the_name_is_a_symlink_into_the_deployment(name: str) -> None:
    path = REPO / name
    assert path.is_symlink(), (
        f"{name} is not a symbolic link; the bytes moved and the name must point at them")


@NO_DEPLOYMENT
@pytest.mark.parametrize("name", sorted(POINTERS))
def test_the_bytes_resolve_outside_the_repository(name: str) -> None:
    target = (REPO / name).resolve()
    assert not target.is_relative_to(REPO), (
        f"{name} still resolves inside the repository: {target}")
    assert target.is_relative_to(DEPLOY), (
        f"{name} resolves to {target}, which is not under {DEPLOY}")


@NO_DEPLOYMENT
@pytest.mark.parametrize("name", sorted(POINTERS))
def test_git_names_neither_the_link_nor_its_target(name: str) -> None:
    listed = _git("ls-files", "--", name).stdout.strip()
    assert listed == "", f"git tracks {name}: {listed}"


@NO_DEPLOYMENT
@pytest.mark.parametrize("name", sorted(POINTERS))
def test_the_link_is_ignored(name: str) -> None:
    proc = _git("check-ignore", "-q", name)
    assert proc.returncode == 0, f"{name} is not ignored: it would appear in git status"


# --- the pointer inside the containers that run Compose --------------------------

#: One required variable per class of deployment value, and what that class is:
#: the database's owner password, the forge's admin password, the workers' model
#: id, the board server's token, and the research reader's own secret. A value is
#: never printed: the assertions compare digests, so a failure names the variable
#: and never what it holds.
SAMPLE = {
    "POSTGRES_PASSWORD": "the database's owner password",
    "FORGEJO_ADMIN_PASSWORD": "the forge's admin password",
    "WORKER_MODEL_ID": "the workers' model id",
    "BOARD_MCP_TOKEN": "the board server's token",
    "SEARXNG_SECRET": "the research reader's secret",
}

#: The credential-shaped keys the Compose file must never carry a value for.
CREDENTIALS = (
    "BOARD_MCP_TOKEN", "BUILDER_DB_PASSWORD", "CLIENT_DB_PASSWORD",
    "FORGEJO_ADMIN_PASSWORD", "PANEL_DB_PASSWORD", "PANEL_PASSWORD",
    "PLANNER_DB_PASSWORD", "PLANNER_API_KEY", "POSTGRES_PASSWORD",
    "SEARXNG_SECRET", "TPH_PANEL_TOKEN", "WORKER_API_KEY",
)

#: Compose's own words for a required variable it could not interpolate. Only
#: the names it prints are ever repeated — never the rest of its answer.
MISSING = re.compile(r"required variable ([A-Za-z0-9_]+) is missing")


def _run(argv: list[str], *, cwd: Path = REPO, env: dict | None = None,
         timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=timeout)


def _succeeded(proc: subprocess.CompletedProcess) -> bool:
    """A probe's verdict as a bool, so pytest prints the message and not the
    captured output — which is where a value would be if one were ever echoed."""
    return proc.returncode == 0


def _why_failed(proc: subprocess.CompletedProcess) -> str:
    """A failed probe's own facts, as variable names and an exit code only.

    Compose's interpolation errors name each required variable and no value, and
    a failure message that quoted the rest of its output could quote one. So the
    names are extracted deliberately and nothing else is carried over.
    """
    names = sorted(set(MISSING.findall(proc.stderr or "")))
    if names:
        return "required variables " + ", ".join(names)
    return f"exit {proc.returncode}, with no required-variable error named"


def _deployment_text() -> str:
    """The deployment file, read **through the pointer** — never beside it."""
    try:
        return POINTER.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        pytest.fail(f"the pointer's target is not reachable here ({POINTER}: "
                    f"{error.strerror}); Compose run from this container reads no "
                    "deployment values")


def _deployment_values(names) -> dict[str, str]:
    """The named values as the deployment file holds them."""
    values = {}
    for line in _deployment_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() in names:
            values[key.strip()] = value.strip()
    missing = sorted(set(names) - set(values))
    assert not missing, f"the deployment file does not name {missing}"
    return values


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _rendered(config: dict, name: str) -> set[str]:
    """Every value the rendered configuration gives ``name``, across services."""
    found = set()
    for service in (config.get("services") or {}).values():
        environment = (service or {}).get("environment") or {}
        if isinstance(environment, dict) and environment.get(name) is not None:
            found.add(str(environment[name]))
    return found


def _assert_the_deployment_s_values(config: dict, where: str) -> None:
    """The rendered values are the deployment's, compared as digests."""
    values = _deployment_values(SAMPLE)
    for name in sorted(values):
        seen = _rendered(config, name)
        assert seen, f"{where} interpolates no {name} at all"
        assert _digest(values[name]) in {_digest(value) for value in seen}, (
            f"{where} interpolates a {name} that is not the deployment's value")


def _compose(*args: str) -> subprocess.CompletedProcess:
    """``docker compose …`` here, from the checkout — the gate's own copy."""
    return _run(["docker", "compose", *args])


def _host_checkout() -> str | None:
    """Where the checkout is **on the host**, when this process is not on it.

    ``release`` mounts the checkout at the path it has on the host, because
    Compose resolves the stack's own relative bind mounts against the compose
    file's directory and a container path would name paths the daemon cannot see.
    So a test that starts ``release`` from inside the
    gate has to tell Compose where the checkout is on the host, and it reads that
    from the gate's own ``/srv`` mount rather than guessing.
    """
    if str(REPO) != "/srv":
        return None
    proc = _run(["docker", "inspect", "--format", "{{json .Mounts}}",
                 socket.gethostname()])
    assert _succeeded(proc), (
        "the gate cannot ask the daemon where its own checkout is on the host")
    for mount in json.loads(proc.stdout or "[]"):
        if mount.get("Destination") == "/srv":
            return str(Path(mount["Source"]))
    pytest.fail("the gate's own /srv mount names no host path")


def _release(script: str) -> subprocess.CompletedProcess:
    """Run ``script`` in the ``release`` service — the human's own command.

    On the host this is the plain invocation. Inside the gate the two facts
    ``release`` needs from the host — where the checkout is, and where the
    deployment file is — are supplied explicitly, so the container it starts is
    the one a host run starts: the checkout at its host path, the deployment's
    file where the pointer names it.
    """
    argv = ["docker", "compose"]
    env = dict(os.environ)
    host = _host_checkout()
    if host is None:
        env["PWD"] = str(REPO)
    else:
        argv += ["-f", str(REPO / "docker-compose.yml"),
                 "--project-directory", host,
                 "--env-file", str(POINTER)]
        env["PWD"] = host
    argv += ["run", "--rm", "--no-deps", "--entrypoint", "sh", "release",
             "-c", script]
    return _run(argv, env=env)


@NO_POINTER
def test_compose_config_succeeds_where_the_gate_runs() -> None:
    """In the ``check`` container Compose interpolates.

    This is the probe the browser step needs: it runs
    ``docker compose run --rm browser`` from inside ``check``. Red before the
    wiring — only ``.:/srv`` is mounted, the pointer's target lies outside the
    checkout, and every required variable the deployment file holds came back as
    an interpolation error.
    """
    proc = _compose("config", "-q")
    assert _succeeded(proc), (
        "`docker compose config -q` failed where the gate runs Compose: "
        + _why_failed(proc))


@NO_POINTER
def test_the_gate_container_interpolates_the_deployment_s_own_values() -> None:
    """The values ``check`` interpolates are the deployment's own, class by class."""
    proc = _compose("config")
    assert _succeeded(proc), (
        "`docker compose config` failed where the gate runs Compose: "
        + _why_failed(proc))
    _assert_the_deployment_s_values(yaml.safe_load(proc.stdout) or {}, "the gate")


@NO_POINTER
def test_the_pointer_s_target_is_reachable_where_the_symlink_names_it() -> None:
    """``.env -> ../tommys_squad.deploy/.env``: the target is there, at that path.

    "Reachable" is the whole question: the link names a path, the container has
    the checkout and nothing else, and the deployment's file has to be at the
    path from the link's own point of view. It is a regular file outside the
    checkout — the deployment's own, not something the repository carries.
    """
    assert POINTER.is_symlink(), "`.env` is no longer the pointer"
    target = POINTER.resolve()
    assert not target.is_relative_to(REPO), (
        f"the pointer resolves back into the checkout ({target})")
    assert target.is_file(), (
        f"the pointer's target is not reachable at {target}; Compose run from this "
        "container reads an `.env` that is not there")
    assert target == DEPLOY / ".env", (
        f"the pointer resolves to {target}, which is not the deployment's own file")
    assert target.stat().st_size > 0, "the deployment file is empty"


@requires_docker
@NO_POINTER
def test_compose_config_succeeds_inside_the_release_container() -> None:
    """Inside ``release`` — the only way a release is deployed — it is too."""
    proc = _release("docker compose config -q")
    assert _succeeded(proc), (
        "`docker compose config -q` failed inside the release container: "
        + _why_failed(proc))


@requires_docker
@NO_POINTER
def test_the_release_container_interpolates_the_deployment_s_own_values() -> None:
    """And the values it interpolates are the same deployment file's, by digest."""
    proc = _release("docker compose config")
    assert _succeeded(proc), (
        "`docker compose config` failed inside the release container: "
        + _why_failed(proc))
    _assert_the_deployment_s_values(yaml.safe_load(proc.stdout) or {},
                                    "the release container")


@requires_docker
@NO_POINTER
def test_the_two_services_read_one_file_and_not_a_copy() -> None:
    """The gate and the release see the *same* file at the pointer's target.

    A copy — one baked into an image, or one written into the checkout — has an
    inode of its own. Two containers that each bind the deployment's file see one
    (device, inode) pair for it, which is what "the deployment's own file and not
    a copy" means at run time. Read-only, so neither can write it either.
    """
    target = POINTER.resolve()
    assert target.is_file(), (
        f"the pointer's target is not reachable at {target} in this container")
    here = target.stat()
    proc = _release('stat -L -c "%d:%i" .env')
    assert _succeeded(proc), (
        "the release container cannot read the pointer's target")
    assert proc.stdout.strip() == f"{here.st_dev}:{here.st_ino}", (
        "the release container reads a different file at the pointer's target "
        "(a copy, or nothing)")


@NO_POINTER
def test_the_repository_carries_no_deployment_value() -> None:
    """The names are in the tree, the bytes are not.

    Git names neither file, and the Compose file that passes every value through
    carries the variable's *name* where a value would be.
    """
    tracked = _git("ls-files", "--", ".env", "providers.env").stdout.strip()
    assert tracked == "", f"git tracks a deployment file: {tracked}"

    values = _deployment_values(CREDENTIALS)
    compose_text = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    leaked = sorted(name for name, value in values.items()
                    if len(value) >= 8 and value in compose_text)
    assert not leaked, f"the Compose file carries the value of {leaked}"
