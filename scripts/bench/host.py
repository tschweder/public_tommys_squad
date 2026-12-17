#!/usr/bin/env python3
"""host.py — run the benchmark in a deploy target, from the host.

    python3 scripts/bench/host.py <target> setup --project bench-shop
    python3 scripts/bench/host.py <target> run --project bench-shop --budget 2.00
    python3 scripts/bench/host.py <target> projects <run>
    python3 scripts/bench/host.py <target> bootstrap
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
into the deployment's own `projects/` folder and runs the target's
`bootstrap` once, which learns them: the repository, the bot's access and the
branch protection. It never writes over a file that is there: a file of the
run that is there already with the same bytes is left and named, one that is
missing is written, and one that is there with other bytes refuses the whole
command before anything is written. It also refuses, before anything is
written, a deployment that holds another project whose slug — read from its
file's `slug:` line, files beginning with `_` skipped — is one of the suite's
project names or ends in `-` and that name: the Planner's list of projects is
cut short on such a deployment, and it has worked in the old project of the
similar name.

`bootstrap` runs the target's `bootstrap` alone: it learns project files
that were placed, and retires the projects whose files were moved away (a
file moved back and a second `bootstrap` take the retirement back).

A protected target is refused. The benchmark files Tasks, spends money on real
models and cancels what it filed; none of that belongs on the live deployment.
"""
from __future__ import annotations

import json
import os
import re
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


def _suite_keys(run_directory: Path) -> list:
    """The suite's project names, from the run's `run.json`."""
    try:
        doc = json.loads((run_directory / "run.json").read_text(encoding="utf-8"))
        return sorted(doc["projects"])
    except (OSError, ValueError, KeyError, TypeError):
        raise deploy.Refused(f"{run_directory / 'run.json'} cannot be read: it"
                             f" names the suite's projects, and `drive create`"
                             f" writes it") from None


_SLUG_LINE = re.compile(r"^slug:\s*['\"]?([a-z0-9-]+)['\"]?\s*$", re.MULTILINE)


def slug_of(path: Path) -> str:
    """A project file's slug, read from its own `slug:` line as the product
    reads it; the file's name when no such line can be read."""
    try:
        found = _SLUG_LINE.search(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        found = None
    return found.group(1) if found else Path(path).stem


def similar_projects(folder: Path, keys, own) -> list:
    """The deployment's other projects whose slug is a project name of the
    suite or ends in `-<that name>`. Each is a file of its `projects/` folder,
    so not retired; a file whose name begins with `_` is no project, as for
    the product."""
    found = []
    for path in sorted(Path(folder).glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        slug = slug_of(path)
        if slug in own:
            continue
        if any(slug == key or slug.endswith(f"-{key}") for key in keys):
            found.append(slug)
    return sorted(found)


def place_projects(target, run: str) -> tuple[list, list]:
    """Copy a run's project files into the deployment: ``(written, there)``.

    A file of the run that the deployment holds with the same bytes is left
    and returned as there. Nothing is overwritten: a file that is there with
    other bytes, or another project whose name ends in a project name of the
    suite, refuses the whole call before any file is written.
    """
    _refuse_unfit(target)
    directory = Path(target.checkout) / "bench-results" / run
    source = directory / "projects"
    files = sorted(source.glob("*.yaml")) if source.is_dir() else []
    if not files:
        raise deploy.Refused(f"run {run} has no project files ({source}):"
                             f" `drive create` writes them")
    folder = Path(target.folder) / "projects"
    similar = similar_projects(folder, _suite_keys(directory),
                               {slug_of(path) for path in files})
    if similar:
        raise deploy.Refused(
            f"the deployment holds {', '.join(similar)}: projects that are not"
            f" retired and whose slugs are a project name of the suite or end in"
            f" `-` and that name. The"
            f" Planner's list of projects is cut short on such a deployment, and it"
            f" works in the old project of the similar name. Move their files out"
            f" of {folder} and run `host.py {target.name} bootstrap`, which retires"
            f" them; then place this run's files again. Moving a file back and"
            f" running `bootstrap` takes the retirement back")
    differ = [path.name for path in files if (folder / path.name).exists()
              and (folder / path.name).read_bytes() != path.read_bytes()]
    if differ:
        raise deploy.Refused(f"{folder} already holds {', '.join(differ)}, and it"
                             f" differs from the run's: a project file that exists"
                             f" is never overwritten")
    written, there = [], []
    for path in files:
        if (folder / path.name).exists():
            there.append(folder / path.name)
            continue
        (folder / path.name).write_bytes(path.read_bytes())
        written.append(folder / path.name)
    return written, there


def bootstrap_command(target) -> list:
    """The Compose command that runs the target's `bootstrap` once."""
    _refuse_unfit(target)
    return [str(part) for part in deploy.compose_for(target, "run", "--rm",
                                                     "bootstrap")]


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
            written, there = place_projects(target, argv[2])
            for path in written:
                print(f"written: {path}")
            for path in there:
                print(f"there already, with the same bytes: {path}")
            # The bootstrap learns the new files: the repository, the bot's
            # access and the default branch's protection.
            return subprocess.run(bootstrap_command(target)).returncode
        if argv[1] == "bootstrap":
            if len(argv) != 2:
                raise deploy.Refused("`bootstrap` takes nothing more")
            return subprocess.run(bootstrap_command(target)).returncode
        argv = command(target, argv[1:])
    except deploy.Refused as refusal:
        print(f"bench: {refusal}", file=sys.stderr)
        return 2
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    sys.exit(main())
