#!/usr/bin/env python3
"""throwaway.py — one commit as a second Compose project, run and removed.

The stack and e2e tiers drive a *running* stack. Run against the deployment
they would create users, repositories and Tasks in it — so they are run against
a throwaway instead: the commit under test, brought up beside whatever else the
Docker host runs, under names nothing else has, with secrets nobody else holds
and no provider key at all.

    python3 scripts/throwaway.py run  --ref <commit|branch>   # up, test, down
    python3 scripts/throwaway.py run  --ref <commit> --browser  # … and the browser pass
    python3 scripts/throwaway.py gate --ref <commit>            # the full gate, in one
    python3 scripts/throwaway.py up   --ref <commit|branch>
    python3 scripts/throwaway.py test --name tomsquad-e2e-<commit>
    python3 scripts/throwaway.py down --name tomsquad-e2e-<commit>

**How it stays apart.** The commit is exported into its own directory with its
own deployment folder beside it, so every host path the Compose file names is
the throwaway's. The file is not edited: it is resolved by ``docker compose
config`` and the resolved model is rewritten whole (:func:`isolate`) — project,
container names, networks, volumes and the images this repository builds all
carry the throwaway's name, and no port is published, because the tiers run
inside the project's own network. Its database has its own name, which is the
label a builder sweeps Sandboxes by.

**What it removes.** Only itself: ``down`` refuses any name that is not a
throwaway's before it asks Docker anything, and then removes that Compose
project with its volumes, the Sandboxes labelled with its database, the images
tagged with its name and its directory. There is no prune in this file.

Standard library only: it runs on the host, before any image exists.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent

#: A throwaway's name: this prefix and the commit it runs. ``down`` removes a
#: Compose project with its volumes, so the pattern is the interlock — nothing
#: that does not match it is ever handed to Docker.
PREFIX = "tomsquad-e2e-"
NAME = re.compile(r"^tomsquad-e2e-[a-z0-9][a-z0-9-]{0,39}$")

#: The label every service, network and volume of a throwaway carries.
LABEL = "tomsquad.throwaway"

#: Where throwaways live unless told otherwise: not under the checkout, whose
#: `..` is the live deployment folder.
WORKDIR = Path(os.environ.get("TOMSQUAD_THROWAWAY_DIR", "/var/tmp/tomsquad-throwaway"))

#: The images this repository builds share this prefix; only they are retagged.
OWN_IMAGES = "tomsquad-"

#: The Worker and Planner endpoint of a throwaway: an address nothing answers
#: on. The tiers bring their own scripted model; a throwaway that could reach a
#: real one would be a throwaway that can spend money.
NO_MODEL_URL = "http://127.0.0.1:9/v1"
NO_MODEL_ID = "no-model-in-a-throwaway"

#: The gate, as a human runs it before a merge.
GATE = "python3 scripts/run_checks.py --full"

#: What the gate runs first on any daemon: the Worker base image, built once.
WARM_UP = ('python3 -c "from agentctl import sandbox;'
           ' print(sandbox.ensure_base_image())"')

#: The tiers a throwaway runs. The browser pass needs its own image and a
#: Chromium download and stays the human's `--browser`.
SELECTOR = "(stack or e2e) and not browser"

_RANDOM = ("PASSWORD", "TOKEN", "SECRET")


class Refused(Exception):
    """The script will not do this, and says why."""


class Ran(NamedTuple):
    code: int
    out: str


def _run(argv, *, cwd=None, capture=False, input=None) -> Ran:
    """One command. Its output goes to the terminal unless it is asked for."""
    proc = subprocess.run([str(part) for part in argv], cwd=cwd, input=input,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=None)
    return Ran(proc.returncode, (proc.stdout or b"").decode("utf-8", "replace"))


def say(text: str) -> None:
    print(f"== {text}", flush=True)


# --- the name ---------------------------------------------------------------------


def name_for(commit: str) -> str:
    return PREFIX + commit[:12].lower()


def checked_name(name) -> str:
    """``name`` when it is a throwaway's, else :class:`Refused`."""
    if not isinstance(name, str) or not NAME.match(name):
        raise Refused(
            f"{name!r} is not a throwaway's name ({PREFIX}<commit>) — this script"
            f" removes a Compose project with its volumes and touches no other")
    return name


def database_for(name: str) -> str:
    return checked_name(name).replace("-", "_")


# --- the Compose model --------------------------------------------------------------


def _retagged(image: str, name: str) -> str:
    repository = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
    return f"{repository}:{name}"


def isolate(model: dict, name: str, *, ports=None, retag=True) -> dict:
    """The resolved Compose model with nothing in it that another project has.

    ``model`` is ``docker compose config --format json``'s answer. The copy
    returned is renamed whole: the project, every fixed container name, every
    network and volume, and every image this repository builds. Published
    ports are dropped; ``ports`` maps a service to the one host port to publish
    for it on the loopback instead. ``retag=False`` leaves the images' tags as
    the file names them — the gate's own tests start containers from
    ``tomsquad-app:latest`` by that name — and is for a daemon that holds no
    deployment. Every service, network and volume gets the
    throwaway's label, and the gate inside it is told never to prune and which
    project it is in.
    """
    return renamed(model, checked_name(name), ports=ports, retag=retag)


def renamed(model: dict, name: str, *, ports=None, retag=True,
            label: str = LABEL) -> dict:
    """:func:`isolate` for any project name: the rewrite, without the interlock.

    A throwaway is one use of it. A deploy target with a project of its own —
    a `dev` beside the `live` on one host — is the other: the same file, the
    same rewrite, a name that is not a throwaway's and is therefore never
    handed to :func:`down`. ``label`` is the label the result carries.
    """
    model = copy.deepcopy(model)
    original = model.get("name") or "tomsquad"
    model["name"] = name

    for service_name, service in (model.get("services") or {}).items():
        fixed = service.get("container_name")
        if fixed:
            service["container_name"] = (
                name + fixed[len(original):] if fixed.startswith(original)
                else f"{name}-{fixed}")
        image = service.get("image")
        build = service.get("build")
        if not image and build:
            # Compose would name it after the project; said here, so removal
            # finds it by the same tag as every other image of the throwaway.
            service["image"] = f"{OWN_IMAGES}{service_name}:{name}"
        elif retag and image and image.rsplit("/", 1)[-1].startswith(OWN_IMAGES):
            service["image"] = _retagged(image, name)
        if retag and isinstance(build, dict) and build.get("tags"):
            build["tags"] = [_retagged(tag, name) for tag in build["tags"]]
        published = service.pop("ports", None) or []
        if ports and service_name in ports and published:
            service["ports"] = [{"host_ip": "127.0.0.1",
                                 "published": str(ports[service_name]),
                                 "target": published[0]["target"],
                                 "protocol": "tcp", "mode": "ingress"}]
        service.setdefault("labels", {})[label] = name

    for group in ("networks", "volumes"):
        for key, entry in (model.get(group) or {}).items():
            entry["name"] = f"{name}-{key}"
            entry.setdefault("labels", {})[label] = name

    check = (model.get("services") or {}).get("check")
    if check is not None:
        # `TOMSQUAD_PROJECT`, not `COMPOSE_PROJECT_NAME`: the gate's own tests
        # run the deployment's Compose file as it is, and that variable would
        # rename the project under a file whose networks keep their names.
        check.setdefault("environment", {}).update(
            {"DOCKER_PRUNE": "0", "TOMSQUAD_PROJECT": name})
    return model


# --- the environment file ------------------------------------------------------------


def environment(template: str, name: str) -> str:
    """A throwaway's ``.env``, from the checkout's own ``.env.example``.

    Every key the template names is kept, so a setting a later commit adds is
    there. A password, token or secret the template leaves empty is random; the
    forge and the database are the throwaway's own; and no provider key and no
    reachable model endpoint are written at all.
    """
    fixed = {
        "POSTGRES_USER": "tomsquad",
        "POSTGRES_DB": database_for(name),
        "FORGEJO_ROOT_URL": "http://forgejo:3000/",
        "FORGEJO_DOMAIN": "forgejo",
        "FORGEJO_ADMIN_USER": "throwaway-owner",
        "FORGEJO_ADMIN_EMAIL": "throwaway-owner@example.invalid",
        "WORKER_BASE_URL": NO_MODEL_URL, "WORKER_MODEL_ID": NO_MODEL_ID,
        "PLANNER_BASE_URL": NO_MODEL_URL, "PLANNER_MODEL_ID": NO_MODEL_ID,
    }
    lines = []
    for line in template.splitlines():
        match = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if not match:
            continue
        key, value = match.groups()
        if key.endswith("_API_KEY"):
            value = ""
        elif key in fixed:
            value = fixed[key]
        elif not value and key.endswith(_RANDOM):
            value = secrets.token_hex(16)
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


# --- up, test, down ---------------------------------------------------------------------


def _compose(directory: Path, name: str, *args) -> list:
    """One Compose command on the throwaway's own file and project.

    No profile is switched on: `up` must start the deployment's services and
    not the `tools` — the gate, the browser, the release — which `run` starts
    by name when one is asked for.
    """
    return ["docker", "compose", "-f", directory / "compose.json", "-p", name,
            "--project-directory", directory / "checkout", *args]


def _own(path: Path, uid: int) -> None:
    """Give ``path`` to ``uid`` — as root directly, else through a container."""
    try:
        os.chown(path, uid, uid)
    except PermissionError:
        _run(["docker", "run", "--rm", "-v", f"{path}:/target", "alpine:3",
              "chown", f"{uid}:{uid}", "/target"])


def prepare(ref: str, *, name=None, workdir=WORKDIR, repo=ROOT, ports=None,
            retag=True, run=_run) -> str:
    """Lay ``ref`` out as a throwaway and build its image; its name.

    Nothing is started: :func:`up` starts the deployment's services, and
    :func:`gate` runs the gate, which starts the one service it needs.
    """
    found = run(["git", "-C", repo, "rev-parse", "--verify", f"{ref}^{{commit}}"],
                capture=True)
    if found.code != 0:
        raise Refused(f"{ref!r} names no commit in {repo}")
    commit = found.out.strip()
    name = checked_name(name or name_for(commit))
    directory = Path(workdir) / name
    if directory.exists():
        raise Refused(f"{directory} exists — `down --name {name}` first")
    checkout = directory / "checkout"
    deploy = directory / "tommys_squad.deploy"
    for path in (deploy / "projects", deploy / "endpoints"):
        path.mkdir(parents=True)
    os.chmod(directory, 0o700)

    # A clone, not an export: the gate's own tests ask git what is tracked.
    say(f"{name}: cloning {commit[:12]} to {checkout}")
    for step in (["git", "clone", "-q", "--no-hardlinks", repo, checkout],
                 ["git", "-C", checkout, "checkout", "-q", "--detach", commit]):
        if run(step).code != 0:
            raise Refused(f"could not clone {commit[:12]} from {repo}")
    # The layout the README gives a deployment: what is never committed lives
    # in the folder beside the checkout, and the checkout holds pointers to it.
    (deploy / "forgejo-data").mkdir()
    _own(deploy / "forgejo-data", 1000)        # the forge writes /data as 1000
    (deploy / "providers.env").write_text("", encoding="utf-8")
    for pointer in ("forgejo-data", "providers.env"):
        (checkout / pointer).symlink_to(f"../tommys_squad.deploy/{pointer}")

    env_file = deploy / ".env"
    env_file.write_text(environment(
        (checkout / ".env.example").read_text(encoding="utf-8"), name),
        encoding="utf-8")
    os.chmod(env_file, 0o600)
    (checkout / ".env").symlink_to("../tommys_squad.deploy/.env")
    (directory / "database").write_text(database_for(name), encoding="utf-8")

    resolved = run(["docker", "compose", "--profile", "tools", "config",
                    "--format", "json"], cwd=checkout, capture=True)
    if resolved.code != 0:
        raise Refused("the commit's Compose file does not resolve")
    compose = directory / "compose.json"
    compose.write_text(json.dumps(isolate(json.loads(resolved.out), name,
                                          ports=ports, retag=retag), indent=1),
                       encoding="utf-8")
    os.chmod(compose, 0o600)

    say(f"{name}: building")
    _step(run, directory, name, "build", "check")
    return name


def _step(run, directory: Path, name: str, *step) -> None:
    if run(_compose(directory, name, *step)).code != 0:
        raise Refused(f"`docker compose {step[0]}` failed — the throwaway is left"
                      f" as it is; remove it with `down --name {name}`")


def up(ref: str, *, name=None, workdir=WORKDIR, repo=ROOT, ports=None,
       retag=True, run=_run) -> str:
    """Bring ``ref`` up as a throwaway; its name."""
    name = prepare(ref, name=name, workdir=workdir, repo=repo, ports=ports,
                   retag=retag, run=run)
    say(f"{name}: starting")
    _step(run, Path(workdir) / name, name, "up", "-d")
    return name


def shared_with_a_deployment(run=_run) -> bool:
    """Whether this Docker daemon also holds a Compose project `tomsquad`."""
    found = run(["docker", "ps", "-aq", "--filter",
                 "label=com.docker.compose.project=tomsquad"], capture=True)
    return found.code != 0 or bool(found.out.strip())


def gate(name: str, *, workdir=WORKDIR, command=GATE, run=_run) -> int:
    """Run the gate — every test outside the live tiers, and every checker —
    inside a throwaway that is up; its exit code.

    The gate is not the live tiers. Its tests start containers from
    ``tomsquad-app:latest`` by that name, and three of them start the
    deployment's own `release` service from the Compose file as committed,
    under the project name that file gives — `tomsquad`. So the gate builds
    the image under its usual tag. On a daemon of its own (the CI's) that tag
    and that name are free. On a daemon that runs a deployment they are the
    deployment's, so the gate is refused there unless the caller says the
    daemon is shared and accepts both.
    """
    directory = Path(workdir) / checked_name(name)
    if not (directory / "compose.json").is_file():
        raise Refused(f"no throwaway {name} under {workdir}")
    # On a daemon that has never built it, the Worker base image takes longer
    # to build than the tests that need it wait for it. Built here first, by
    # the one seam every caller builds it through, so a cold daemon and a warm
    # one run the same gate.
    say(f"{name}: making sure the Worker base image exists")
    warm = run(_compose(directory, name, "run", "--rm", "-e", "DOCKER_PRUNE=0",
                        "check", WARM_UP)).code
    if warm != 0:
        return warm
    say(f"{name}: running the gate `{command}`")
    return run(_compose(directory, name, "run", "--rm", "-e", "DOCKER_PRUNE=0",
                        "check", command)).code


def test(name: str, *, workdir=WORKDIR, selector=SELECTOR, browser=False,
         run=_run) -> int:
    """Run the live tiers inside the throwaway; the first failing exit code.

    ``browser`` adds the browser pass, in the throwaway's own ``browser``
    service: the one image with a Chromium in it and no Docker socket.
    """
    directory = Path(workdir) / checked_name(name)
    if not (directory / "compose.json").is_file():
        raise Refused(f"no throwaway {name} under {workdir}")
    say(f"{name}: running the tiers `{selector}`")
    command = f"python3 -m pytest -q tests -p no:cacheprovider -m '{selector}'"
    code = run(_compose(directory, name, "run", "--rm", "-e", "TOMSQUAD_STACK=1",
                        "-e", "TOMSQUAD_E2E=1", "-e", "DOCKER_PRUNE=0", "check",
                        command)).code
    if code != 0 or not browser:
        return code
    say(f"{name}: running the browser pass")
    return run(_compose(directory, name, "run", "--rm", "-e", "TOMSQUAD_BROWSER=1",
                        "browser")).code


def down(name: str, *, workdir=WORKDIR, run=_run) -> None:
    """Remove the throwaway ``name`` and nothing else.

    The name is checked first. Then, each by that name alone: the Compose
    project with its volumes, any container, network or volume still carrying
    its label, the Sandboxes labelled with its database, the images tagged
    with it, and its directory.
    """
    name = checked_name(name)
    directory = Path(workdir) / name
    say(f"{name}: removing")
    if (directory / "compose.json").is_file():
        run(_compose(directory, name, "down", "--volumes", "--remove-orphans",
                     "--timeout", "10"))
    # Whatever still carries the throwaway's label or its project's — a
    # container `run` left, something a half-finished `up` created.
    for label in (f"label={LABEL}={name}",
                  f"label=com.docker.compose.project={name}"):
        for listing, removal in (
                (["docker", "ps", "-aq", "--filter", label],
                 ["docker", "rm", "-f", "-v"]),
                (["docker", "volume", "ls", "-q", "--filter", label],
                 ["docker", "volume", "rm"]),
                (["docker", "network", "ls", "-q", "--filter", label],
                 ["docker", "network", "rm"])):
            _remove_listed(run, listing, removal, proof=name)

    database_file = directory / "database"
    database = (database_file.read_text(encoding="utf-8").strip()
                if database_file.is_file() else database_for(name))
    _remove_listed(run, ["docker", "ps", "-aq", "--filter",
                         f"label=tomsquad.db={database}"],
                   ["docker", "rm", "-f", "-v"], proof=database)
    _remove_listed(run, ["docker", "image", "ls", "--format",
                         "{{.Repository}}:{{.Tag}}", "--filter",
                         f"reference={OWN_IMAGES}*:{name}"],
                   ["docker", "image", "rm"], proof=name)
    _remove_directory(directory, name, run)


def _remove_listed(run, listing, removal, *, proof: str) -> None:
    """Remove what ``listing`` names. ``proof`` is the throwaway's own word in
    the listing — a listing without it is a bug, and it removes nothing."""
    if proof not in " ".join(str(part) for part in listing):
        raise Refused("a listing that does not name the throwaway")
    found = run(listing, capture=True)
    items = (found.out or "").split()
    if found.code == 0 and items:
        run([*removal, *items], capture=True)


def _remove_directory(directory: Path, name: str, run) -> None:
    if not directory.exists():
        return
    try:
        shutil.rmtree(directory)
    except PermissionError:
        # The forge's data belongs to uid 1000; a caller that is not root
        # removes it the way it was given away.
        run(["docker", "run", "--rm", "-v", f"{directory}:/{name}", "alpine:3",
             "sh", "-c", f"rm -rf /{name}/* /{name}/.[!.]*"])
        shutil.rmtree(directory, ignore_errors=True)


# --- the command line ---------------------------------------------------------------


def _ports(values) -> dict:
    ports = {}
    for value in values or ():
        service, _, port = value.partition("=")
        if not service or not port.isdigit():
            raise Refused(f"--publish takes service=port, got {value!r}")
        ports[service] = int(port)
    return ports


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("run", "gate", "up", "test", "down"))
    parser.add_argument("--ref", help="the commit or branch to bring up")
    parser.add_argument("--name", help=f"the throwaway's name ({PREFIX}<commit>)")
    parser.add_argument("--workdir", type=Path, default=WORKDIR)
    parser.add_argument("--repo", type=Path, default=ROOT,
                        help="the repository the ref is read from (this one)")
    parser.add_argument("--publish", action="append", metavar="SERVICE=PORT",
                        help="publish one service's port on 127.0.0.1")
    parser.add_argument("--browser", action="store_true",
                        help="with `run` and `test`: also run the browser pass")
    parser.add_argument("--shared-host", action="store_true",
                        help="with `gate`: run it although this daemon holds a"
                             " deployment (see the gate's own note)")
    parser.add_argument("--keep", action="store_true",
                        help="with `run`: leave the throwaway up afterwards")
    args = parser.parse_args(argv)
    try:
        if args.action == "down":
            down(args.name or "", workdir=args.workdir)
            return 0
        if args.action == "test":
            return test(args.name or "", workdir=args.workdir,
                        browser=args.browser)
        if not args.ref:
            raise Refused(f"`{args.action}` needs --ref")
        if args.action == "up":
            print(up(args.ref, name=args.name, workdir=args.workdir,
                     repo=args.repo, ports=_ports(args.publish)))
            return 0
        # `run` and `gate`: bring it up, run, and remove it whatever happened.
        # The name is fixed before the first step, so a step that fails half
        # way leaves nothing behind either.
        commit = _run(["git", "-C", args.repo, "rev-parse", "--verify",
                       f"{args.ref}^{{commit}}"], capture=True)
        if commit.code != 0:
            raise Refused(f"{args.ref!r} names no commit in {args.repo}")
        name = checked_name(args.name or name_for(commit.out.strip()))
        if args.action == "gate":
            # Its own name, so a gate and the live tiers of one commit can
            # follow each other without waiting for a removal.
            name = checked_name(args.name or PREFIX + "gate-" + commit.out.strip()[:12])
        try:
            if args.action == "gate":
                # The whole stack, as on a developer's machine: the gate's
                # tests expect the roles and the schema the bootstrap makes.
                if shared_with_a_deployment() and not args.shared_host:
                    raise Refused(
                        "this Docker daemon holds a Compose project `tomsquad`:"
                        " the gate belongs on a daemon of its own (ci/). Run the"
                        " live tiers here with `run`, or pass --shared-host to"
                        " accept that it rebuilds `tomsquad-app:latest` and"
                        " starts a transient container under that project name")
                up(args.ref, name=name, workdir=args.workdir, repo=args.repo,
                   retag=False)
                code = gate(name, workdir=args.workdir)
            else:
                up(args.ref, name=name, workdir=args.workdir, repo=args.repo,
                   ports=_ports(args.publish))
                code = test(name, workdir=args.workdir, browser=args.browser)
        finally:
            if not args.keep:
                down(name, workdir=args.workdir)
        what = "gate" if args.action == "gate" else "tiers"
        say(f"the {what} {'passed' if code == 0 else 'FAILED'} (exit {code})")
        return code
    except Refused as refusal:
        print(f"throwaway: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
