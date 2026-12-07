"""scripts/docker_prune.py -- give back the disk a gate run leaves in Docker.

Every gate run rebuilds images and runs throwaway containers. Without this, the old
`tomsquad-app` / `tomsquad-browser` images (dangling once re-tagged), the BuildKit
cache, orphaned anonymous volumes and superseded `tomsquad-worker-*` overlay
images pile up until the Docker disk (and on Windows the host's C:) is full.

What it removes -- and nothing else:
  * dangling images (untagged leftovers of a rebuild);
  * BuildKit cache beyond ``--keep-gb`` (default 5) and older than an hour;
  * unused ANONYMOUS volumes (a Sandbox's /workspace after a crash). Named
    volumes -- pgdata, builder-data, secrets -- are never touched;
  * superseded overlay images: all but the newest tag of each
    ``tomsquad-worker-<slug>`` repository (images in use are skipped by Docker).

Run it by hand between runs, or let ``scripts/run_checks.py`` call it at the end
of a gate run inside the check container (TOMSQUAD_DOCKER=1). Opt out with
DOCKER_PRUNE=0. Every step is best-effort: a failure is printed, never raised.

    python3 scripts/docker_prune.py [--keep-gb N] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys


def prune_commands(keep_gb: int = 5) -> list[list[str]]:
    """The fixed prune verbs, in order. Pure, for the tests."""
    return [
        ["docker", "image", "prune", "-f"],
        ["docker", "builder", "prune", "-f", "--filter", "until=1h",
         "--keep-storage", f"{keep_gb}GB"],
        ["docker", "volume", "prune", "-f"],
    ]


def superseded_overlays(listing: str) -> list[str]:
    """Image refs to remove from `docker images` output, newest-first per repo.

    ``listing`` is lines of ``repository:tag`` ordered newest first (as Docker
    prints them). The first ref of every ``tomsquad-worker-*`` repository is kept.
    The base image's own repository (``tomsquad-worker-base``) shares that prefix
    but is not an overlay: every one of its tags is kept, because sweeping it
    forces the next gate to rebuild the base.
    """
    seen: set[str] = set()
    stale: list[str] = []
    for ref in (line.strip() for line in listing.splitlines()):
        repo = ref.rsplit(":", 1)[0]
        if (not repo.startswith("tomsquad-worker-")
                or repo == "tomsquad-worker-base" or "<none>" in ref):
            continue
        if repo in seen:
            stale.append(ref)
        else:
            seen.add(repo)
    return stale


def _run(argv: list[str], dry_run: bool) -> subprocess.CompletedProcess | None:
    print("==", " ".join(argv), flush=True)
    if dry_run:
        return None
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"   skipped: {error}", flush=True)
        return None
    tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:]
    print("  ", tail[0] if tail else "done", flush=True)
    return proc


def run(keep_gb: int = 5, dry_run: bool = False) -> int:
    for argv in prune_commands(keep_gb):
        _run(argv, dry_run)
    listing = _run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"], False)
    if listing is not None and listing.returncode == 0:
        for ref in superseded_overlays(listing.stdout):
            _run(["docker", "rmi", ref], dry_run)
    return 0


def after_gate() -> None:
    """Called by run_checks.py once a gate run ends. Best-effort, opt-out."""
    if os.environ.get("TOMSQUAD_DOCKER") == "1" and os.environ.get("DOCKER_PRUNE") != "0":
        run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep-gb", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sys.exit(run(args.keep_gb, args.dry_run))
