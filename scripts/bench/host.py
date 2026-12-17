#!/usr/bin/env python3
"""host.py — run the benchmark in a deploy target, from the host.

    python3 scripts/bench/host.py <target> setup --project bench-shop
    python3 scripts/bench/host.py <target> run --project bench-shop --budget 2.00
    python3 scripts/bench/host.py <target> projects <run>
    python3 scripts/bench/host.py <target> drive <command> --run <run> [...]

The benchmark runs inside a deployment, as its `check` service: that is where
the queue, the forge, the panel and the Sandbox are. This builds that one
Compose command for a target of the owner's `deploy-targets.yaml` and runs it —
the target's own project, its own file, and never a prune.

`drive …` is an order-driven run (`scripts/bench/drive.py`). Its commands act
as the owner, so the owner's Forgejo token and account are handed to the
service **by name**: Compose takes each value from this process's own
environment, and no value is ever on a command line or in a file.

`projects <run>` copies the finished project files a run's `create` wrote
into the deployment's own `projects/` folder — never over a file that is
there — and runs the target's `bootstrap` once, which learns them: the
repository, the bot's access and the branch protection.

A protected target is refused. The benchmark files Tasks, spends money on real
models and cancels what it filed; none of that belongs on the live deployment.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import deploy  # noqa: E402

#: What an order-driven run reads from the environment at run time. Each is
#: passed by name; a variable this process does not hold stays unset there.
DRIVE_ENV = ("FORGEJO_USER_TOKEN", "BENCH_OWNER_USER", "BENCH_OWNER_NAME",
             "BENCH_OWNER_EMAIL", "BENCH_PANEL_URL")
#: Where the deployment's provider keys are mounted for the money guard's
#: reading of a key's own usage, read-only.
PROVIDERS_ENV = "/run/bench/providers.env"


def _refuse_unfit(target) -> None:
    if target.protected:
        raise deploy.Refused(
            f"{target.name} is protected: the benchmark files Tasks and spends"
            f" money, and runs in a test environment")
    if target.ssh:
        raise deploy.Refused(f"{target.name} is on {target.ssh}: run this there")


def command(target, arguments) -> list:
    """The Compose command that runs the benchmark in ``target``."""
    _refuse_unfit(target)
    arguments = list(arguments)
    extra: list = []
    module = "scripts.bench"
    if arguments and arguments[0] == "drive":
        module, arguments = "scripts.bench.drive", arguments[1:]
        for name in DRIVE_ENV:
            extra += ["-e", name]
        # The Docker daemon mounts host paths: a Claude Code session's tree
        # lies in this checkout, and the harness must name it as the host does.
        extra += ["-e", f"BENCH_HOST_ROOT={target.checkout}"]
        providers = Path(target.folder) / "providers.env"
        if providers.is_file():
            extra += ["-v", f"{providers}:{PROVIDERS_ENV}:ro"]
        # The deployment's Endpoint Settings, where the builder and the
        # Planner's harness have them. The Planner's door, through which a
        # pre-written Task is filed, reads them: a project with the Holdout
        # Suite on is refused there unless the `holdout` profile has some.
        extra += ["-v", f"{target.folder}/endpoints:/srv/profiles/endpoints:ro"]
    inner = f"python3 -m {module} " + " ".join(shlex.quote(a) for a in arguments)
    # `check` sees the checkout and not the deployment's folder. A Task is
    # filed against its project's own file — its protected paths, its
    # Acceptance convention — so that folder is mounted where the services
    # that file Tasks have it, read-only.
    return [str(part) for part in deploy.compose_for(
        target, "run", "--rm", "-e", "DOCKER_PRUNE=0", *extra,
        "-v", f"{target.folder}/projects:/srv/config/projects:ro", "check", inner)]


def place_projects(target, run: str) -> list:
    """Copy a run's project files into the deployment; the files written.

    Nothing is overwritten: a project the deployment already has is another
    project's or an earlier run's, and is refused by name before any file is
    written.
    """
    _refuse_unfit(target)
    source = Path(target.checkout) / "bench-results" / run / "projects"
    files = sorted(source.glob("*.yaml")) if source.is_dir() else []
    if not files:
        raise deploy.Refused(f"run {run} has no project files ({source}):"
                             f" `drive create` writes them")
    folder = Path(target.folder) / "projects"
    taken = [path.name for path in files if (folder / path.name).exists()]
    if taken:
        raise deploy.Refused(f"{folder} already holds {', '.join(taken)}: a"
                             f" project file that exists is never overwritten")
    written = []
    for path in files:
        (folder / path.name).write_bytes(path.read_bytes())
        written.append(folder / path.name)
    return written


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0].startswith("-"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        targets, _ci, _store = deploy.home()
        target = targets.get(argv[0])
        if target is None:
            raise deploy.Refused(f"there is no target {argv[0]!r} — the targets"
                                 f" file names: {', '.join(sorted(targets))}")
        if argv[1] == "projects":
            if len(argv) != 3:
                raise deploy.Refused("`projects` takes the run's name")
            for path in place_projects(target, argv[2]):
                print(f"written: {path}")
            # The bootstrap learns the new files: the repository, the bot's
            # access and the default branch's protection.
            return subprocess.run([str(part) for part in deploy.compose_for(
                target, "run", "--rm", "bootstrap")]).returncode
        argv = command(target, argv[1:])
    except deploy.Refused as refusal:
        print(f"bench: {refusal}", file=sys.stderr)
        return 2
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    sys.exit(main())
