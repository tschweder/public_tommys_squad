#!/usr/bin/env python3
"""host.py — run the benchmark in a deploy target, from the host.

    python3 scripts/bench/host.py <target> setup --project bench-shop
    python3 scripts/bench/host.py <target> run --project bench-shop --budget 2.00

The benchmark runs inside a deployment, as its `check` service: that is where
the queue, the forge and the Sandbox are. This builds that one Compose command
for a target of the owner's `deploy-targets.yaml` and runs it — the target's
own project, its own file, and never a prune.

A protected target is refused. The benchmark files Tasks, spends money on real
models and cancels what it filed; none of that belongs on the live deployment.
"""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import deploy  # noqa: E402


def command(target, arguments) -> list:
    """The Compose command that runs the benchmark in ``target``."""
    if target.protected:
        raise deploy.Refused(
            f"{target.name} is protected: the benchmark files Tasks and spends"
            f" money, and runs in a test environment")
    if target.ssh:
        raise deploy.Refused(f"{target.name} is on {target.ssh}: run this there")
    inner = "python3 -m scripts.bench " + " ".join(shlex.quote(a) for a in arguments)
    # `check` sees the checkout and not the deployment's folder. A Task is
    # filed against its project's own file — its protected paths, its
    # Acceptance convention — so that folder is mounted where the services
    # that file Tasks have it, read-only.
    return [str(part) for part in deploy.compose_for(
        target, "run", "--rm", "-e", "DOCKER_PRUNE=0",
        "-v", f"{target.folder}/projects:/srv/config/projects:ro", "check", inner)]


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
        argv = command(target, argv[1:])
    except deploy.Refused as refusal:
        print(f"bench: {refusal}", file=sys.stderr)
        return 2
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    sys.exit(main())
