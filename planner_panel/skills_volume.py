"""planner_panel/skills_volume.py — the approved Planner skills' one writer.

Planner skills are global; the panel writes the approved versions
into a volume TPH mounts read-only, and rebuilds that volume from
the queue on every start, so no file that did not come from an approval
survives a restart. This module is that writer, and the **only** code that
writes under the root.

``rebuild(conn, root)`` reads every active Planner skill's current version —
the text the human approved and the sha256 recorded with it — and writes
``<root>/<name>/SKILL.md`` through a temporary file in that skill's own
directory followed by ``os.replace``, so a reader never sees a half-written
skill. A version whose bytes do not hash to the recorded sha256 is **not**
published: "an approved version never changes", and the builder's
"inject a version only if its bytes match the hash recorded at approval",
applied to the volume. Then every other entry under the root is deleted, so the
root holds exactly ``<name>/SKILL.md`` for the active Planner skills.

The name is the directory, and only a kebab-case name — the only kind the
filing function will accept — is ever used as a path segment: a name that is not one is
refused rather than joined onto the root, so nothing here can write outside it.

It calls no model, reads no Forgejo issue and writes nothing outside ``root``.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from agentctl import debuglog

COMPONENT = "panel"

# The Planner's runtime reads `<root>/<dir>/SKILL.md`:
# one directory per skill, holding exactly this file.
SKILL_FILE = "SKILL.md"

# The same kebab-case rule the skill validator and the filing function enforce; repeated here
# as the last defence before a name becomes a path segment.
_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def rebuild(conn, root) -> int:
    """Publish the active Planner skills under ``root``; the count written.

    The root is created when it is absent — it is the mount the panel owns —
    and every entry under it that is not a freshly written skill is removed, so
    the volume is exactly the queue's active Planner skills and nothing else.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    written: set[str] = set()
    mismatched: list[str] = []
    refused: list[str] = []
    for name, body, recorded in _current_versions(conn):
        if not isinstance(name, str) or not _NAME.match(name) or len(name) > 64:
            refused.append(str(name))
            continue
        data = (body or "").encode("utf-8")
        if hashlib.sha256(data).hexdigest() != recorded:
            # The bytes are not the bytes that were approved: TPH must not see
            # them, and any earlier copy goes with the pruning below.
            mismatched.append(name)
            continue
        _write(root / name, data)
        written.add(name)

    removed = _prune(root, written)
    debuglog.emit(COMPONENT, "skills.volume_rebuilt", count=len(written),
                  root=str(root), removed=removed, mismatched=mismatched,
                  refused=refused)
    return len(written)


def _current_versions(conn) -> list[tuple]:
    """Every active Planner skill's ``(name, body, recorded sha256)``.

    A skill whose current version is 0 has no approved version and no text to
    publish, so it is not a row here. The order is the name's, so a rebuild is
    deterministic.
    """
    return conn.execute(
        "SELECT s.name, v.body, v.sha256 FROM skills s"
        " JOIN skill_versions v ON v.skill_id = s.id"
        " AND v.version = s.current_version"
        " WHERE s.audience = 'planner' AND s.active AND s.current_version >= 1"
        " ORDER BY s.name").fetchall()


def _write(directory: Path, data: bytes) -> None:
    """``SKILL.md`` in ``directory``, atomically, from a temp file beside it.

    The temp file lives in the skill's own directory, so the replace happens
    within one filesystem and is atomic; it is removed if anything before the
    replace fails, and the old file is untouched until the replace succeeds.
    """
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        _remove(directory)  # a name must reach a directory, never through a link
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".SKILL.",
                                        suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / SKILL_FILE)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _prune(root: Path, keep: set[str]) -> int:
    """Delete every entry under ``root`` that is not a kept ``SKILL.md``.

    A kept skill's directory holds exactly ``SKILL.md``: anything else beside
    it — a stray pre-skill file, an editor's leftover, a temp file a crash
    left — is deleted, because the Planner reads only `<name>/SKILL.md` and
    the volume's only content is the approved skills.
    """
    removed = 0
    for entry in sorted(root.iterdir()):
        if (entry.name in keep and entry.is_dir() and not entry.is_symlink()):
            for child in sorted(entry.iterdir()):
                if child.name != SKILL_FILE:
                    _remove(child)
                    removed += 1
            continue
        _remove(entry)
        removed += 1
    return removed


def _remove(path: Path) -> None:
    """Delete a file, a symlink or a directory tree — never through a link."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()
