#!/usr/bin/env python3
"""wheelhouse.py — an overlay's packages, downloaded once, for builds with no network.

A project that runs offline (``sandbox.offline: true``) builds its Worker
overlay with ``--network none``, so every package its Acceptance Command needs
must already be in the overlay's build context. This downloads them there, once,
on a machine with internet:

    python3 scripts/wheelhouse.py docker/worker/overlays/<project>

It reads ``<overlay>/requirements.txt`` (every line pinned by ``==``) and writes
the wheels to ``<overlay>/wheels/``, for the Python of the Worker base image
(3.12, ``manylinux`` x86_64 — ``--platform`` to change it). The overlay then
installs them with ``pip install --no-index --find-links`` (see
``docker/worker/overlays/example-offline.Dockerfile``). Only wheels are taken: a
package that ships only as source would need a compiler and its build
dependencies at build time, and is refused here rather than there.

Run from anywhere; it resolves paths from its arguments.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PYTHON = "3.12"
PLATFORM = "manylinux2014_x86_64"


def command(overlay, *, python: str = PYTHON, platform: str = PLATFORM) -> list[str]:
    """The ``pip download`` that fills ``<overlay>/wheels`` from its requirements."""
    overlay = Path(overlay)
    return ["python3", "-m", "pip", "download",
            "-r", str(overlay / "requirements.txt"),
            "-d", str(overlay / "wheels"),
            "--only-binary=:all:", "--python-version", python,
            "--platform", platform, "--implementation", "cp"]


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    overlay = Path(argv[0])
    if not (overlay / "requirements.txt").is_file():
        print(f"no requirements.txt in {overlay}", file=sys.stderr)
        return 2
    platform = argv[argv.index("--platform") + 1] if "--platform" in argv else PLATFORM
    return subprocess.run(command(overlay, platform=platform)).returncode


if __name__ == "__main__":
    raise SystemExit(main())
