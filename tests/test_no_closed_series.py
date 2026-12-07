"""tests/test_no_closed_series.py — no closed ``adr/`` series in the repository.

An earlier series of numbered, hash-pinned architecture records under ``adr/``
was removed. This file is what fails the gate when the series comes back — as
a directory, as a manifest or as a numbered file.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: A closed file: four digits, a hyphen, a title. ``FROZEN.sha256`` is the
#: manifest that pinned them.
NUMBERED = re.compile(r"\d{4}-.*\.md")
MANIFEST = "FROZEN.sha256"

#: Directories the walk never enters: Git's store and the checkout's caches.
#: Neither holds a record, and both are large.
UNSEARCHED = frozenset({".git", ".venv", "__pycache__", ".pytest_cache",
                        ".mypy_cache", "node_modules"})


# ---------------------------------------------------------------------------
# Helpers


def tracked_paths() -> list[str]:
    """Every path Git tracks, repo-relative: names only, nothing read."""
    listed = subprocess.run(
        ["git", "-c", "safe.directory=*", "ls-files", "-z"],
        cwd=REPO, capture_output=True, text=True)
    assert listed.returncode == 0, listed.stderr
    return [name for name in listed.stdout.split("\0") if name]


def on_disk() -> list[Path]:
    """Every path under the repository, minus Git's store and the caches."""
    found: list[Path] = []
    for base, dirs, names in os.walk(REPO):
        dirs[:] = sorted(name for name in dirs if name not in UNSEARCHED)
        found.extend(Path(base) / name for name in dirs)
        found.extend(Path(base) / name for name in names)
    return found


# ---------------------------------------------------------------------------
# The series is gone from the repository


def test_the_adr_directory_is_not_in_the_repository():
    """(a) No ``adr/`` directory exists, at the root or deeper."""
    assert not (REPO / "adr").exists(), "adr/ is back at the repository root"
    found = sorted(path.relative_to(REPO).as_posix()
                   for path in on_disk() if path.is_dir() and path.name == "adr")
    assert found == [], f"an adr/ directory is back: {found}"


def test_no_manifest_and_no_numbered_closed_file_survives():
    """(b) Neither ``adr/FROZEN.sha256`` nor an ``adr/NNNN-*.md`` exists — in
    the index or on disk — so the frozen series cannot be restored silently."""
    offenders = {name for name in tracked_paths()
                 if name.split("/")[0] == "adr" or Path(name).name == MANIFEST}
    for path in on_disk():
        if not path.is_file():
            continue
        relative = path.relative_to(REPO)
        closed = "adr" in relative.parts[:-1] and (
            path.name == MANIFEST or NUMBERED.fullmatch(path.name))
        if closed:
            offenders.add(relative.as_posix())
    assert offenders == set(), f"a closed-series file is back: {sorted(offenders)}"
