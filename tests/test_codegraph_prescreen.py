"""tests/test_codegraph_prescreen.py — the code graph's pre-screen.

A Target Project can commit a symbolic link, and a git export materialises it as
one; a tree can also hold a device file, a FIFO, a path longer than the platform
accepts, a source file nobody should read into memory, and a directory that
cannot be read at all. The pre-screen is the
whole answer: such a tree is **refused by name**, before any walker sees it, and
nothing it refused is ever opened. A refused tree is a status, not a partial
graph.

The cases here prove the refusals the phase names — a link out of the tree, a
FIFO, a device file, a source file over the extraction's own byte cap, a path
over ``MAX_PATH_BYTES`` and a tree over ``MAX_FILES`` — the two a reading of the
requirement adds (a directory that cannot be listed and an entry that cannot be
inspected, each refused with the path and the operating system's message rather
than silently skipped), and the properties that make the pre-screen worth
having: it reads nothing at all, and a refused tree extracts to an empty document
rather than to a guess.

The "nothing is opened" claim is watched, not asserted: **every** refusal case
here carries a spy, and asserts that no read happened both while the tree was
being screened and after it was handed to ``extract``, so a future change that
reads the very file it is about to refuse turns that case red. The spy sits on the three doors a read can come
through — ``builtins.open``, ``io.open`` (which still points at the original
after ``builtins.open`` is rebound, and which ``Path.read_text`` and
``Path.open`` use) and ``os.open`` (which the C-level ``io`` file object calls).
Those three are the claim, not every door there is: a read inside a C extension
would evade the spy, and this module has no such read.
"""

from __future__ import annotations

import builtins
import io
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import codegraph  # noqa: E402

EMPTY = {"elements": [], "relationships": []}


def _spy(monkeypatch) -> list:
    """Record every path an ``open`` at any of the three doors is asked for."""
    opened: list = []
    real_builtin = builtins.open
    real_io = io.open
    real_os = os.open

    def spy_builtin(file, *args, **kwargs):
        opened.append(str(file))
        return real_builtin(file, *args, **kwargs)

    def spy_io(file, *args, **kwargs):
        opened.append(str(file))
        return real_io(file, *args, **kwargs)

    def spy_os(path, *args, **kwargs):
        opened.append(str(path))
        return real_os(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_builtin)
    monkeypatch.setattr(io, "open", spy_io)
    monkeypatch.setattr(os, "open", spy_os)
    return opened


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir()
    return tree


class _Listing(list):
    """A ``scandir`` result a pre-screen can use as a context manager."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _UnreadableEntry:
    """One directory entry whose ``stat`` refuses, as a broken mount's would."""

    name = "unreadable.py"

    def stat(self, follow_symlinks=True):
        raise PermissionError(13, "Permission denied", self.name)


# --- the refusals, by name ----------------------------------------------------


def test_a_link_out_of_the_tree_is_refused_and_its_target_is_never_opened(tmp_path, monkeypatch):
    """A link to a host file is refused, and neither the module nor the link is read.

    The target is made unreadable as well as spied on: a read would fail even
    where the process could bypass the mode, so the spy is the second proof.
    """
    target = tmp_path / "outside-passwd"
    target.write_text("root:x:0:0:root:/root:/bin/sh\n", encoding="utf-8")
    os.chmod(target, 0o000)
    tree = _tree(tmp_path)
    (tree / "module.py").write_text("x = 1\n", encoding="utf-8")
    os.symlink(target, tree / "passwd.py")

    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "passwd.py" in reason
    assert str(target) in reason
    assert opened == []                        # the pre-screen read nothing at all
    assert codegraph.prescreen(tree) == reason  # and it is deterministic

    assert codegraph.extract(tree) == EMPTY    # a refused tree is a status, not a graph
    assert opened == []                        # the link's target was never opened


def test_a_fifo_is_refused_by_name_and_never_read(tmp_path, monkeypatch):
    tree = _tree(tmp_path)
    os.mkfifo(tree / "pipe.py")

    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "pipe.py" in reason
    assert "FIFO" in reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_a_device_file_is_refused_by_name_and_never_read(tmp_path, monkeypatch):
    tree = _tree(tmp_path)
    node = tree / "null.py"
    try:
        os.mknod(node, stat.S_IFCHR | 0o600, os.makedev(1, 3))
    except (OSError, PermissionError):
        pytest.skip("this user may not create a device node")

    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "null.py" in reason
    assert "device" in reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_a_source_file_over_the_byte_cap_is_refused_before_it_is_read(tmp_path, monkeypatch):
    """An 8 MiB source file is refused by name, with its size and the cap, unread."""
    tree = _tree(tmp_path)
    big = tree / "big.py"
    big.write_bytes(b"x = 1\n" * (8 * 1024 * 1024 // 6 + 1))
    size = big.stat().st_size
    assert size > 8 * 1024 * 1024
    assert size > codegraph.MAX_FILE_BYTES

    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "big.py" in reason
    assert str(size) in reason
    assert str(codegraph.MAX_FILE_BYTES) in reason
    assert opened == []                        # the file the cap refused was not read
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_a_path_over_the_cap_is_refused_naming_the_path(tmp_path, monkeypatch):
    """The cap is the path's own, and the reason names the path that broke it."""
    monkeypatch.setattr(codegraph, "MAX_PATH_BYTES", 24)
    tree = _tree(tmp_path)
    (tree / "a" / "b").mkdir(parents=True)
    long = tree / "a" / "b" / "longer-name-than-the-cap.py"
    long.write_text("x = 1\n", encoding="utf-8")

    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "a/b/longer-name-than-the-cap.py" in reason
    assert "24" in reason
    assert str(codegraph.MAX_PATH_BYTES) in reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_a_tree_over_the_file_cap_is_refused_and_one_at_it_is_not(tmp_path, monkeypatch):
    """``MAX_FILES`` is a cap, not a count: exactly the cap passes, one more fails."""
    tree = _tree(tmp_path)
    for index in range(codegraph.MAX_FILES):
        (tree / f"f{index:05d}.txt").write_text("", encoding="utf-8")
    assert codegraph.prescreen(tree) is None

    (tree / "one-more.txt").write_text("", encoding="utf-8")
    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert str(codegraph.MAX_FILES) in reason
    assert codegraph.prescreen(tree) == reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_a_tree_that_is_not_a_directory_is_refused(tmp_path, monkeypatch):
    missing = tmp_path / "no-such-export"
    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(missing)
    assert reason is not None
    assert "no-such-export" in reason
    assert opened == []
    assert codegraph.extract(missing) == EMPTY
    assert opened == []


def test_an_unreadable_directory_is_refused_naming_it_and_the_error(tmp_path, monkeypatch):
    """A tree that exists but cannot be read is a refusal, never an empty document."""
    tree = _tree(tmp_path)
    (tree / "ok.py").write_text("x = 1\n", encoding="utf-8")
    blocked = tree / "blocked"
    blocked.mkdir()
    (blocked / "inside.py").write_text("x = 1\n", encoding="utf-8")
    real_scandir = os.scandir

    def guarded(path):
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(blocked))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded)
    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "blocked" in reason
    assert "Permission denied" in reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


def test_an_entry_that_cannot_be_inspected_is_refused_naming_it(tmp_path, monkeypatch):
    """A ``stat`` that fails is the same kind of fact: a refusal, with its reason."""
    tree = _tree(tmp_path)
    monkeypatch.setattr(os, "scandir", lambda path: _Listing([_UnreadableEntry()]))
    opened = _spy(monkeypatch)
    reason = codegraph.prescreen(tree)
    assert reason is not None
    assert "unreadable.py" in reason
    assert "Permission denied" in reason
    assert opened == []
    assert codegraph.extract(tree) == EMPTY
    assert opened == []


# --- the pre-screen's own discipline ------------------------------------------


def test_the_pre_screen_reads_no_file_at_all(tmp_path, monkeypatch):
    """It is metadata only: a walk of names, never a read of a file."""
    tree = _tree(tmp_path)
    (tree / "module.py").write_text("import os\n", encoding="utf-8")
    (tree / "data.json").write_text("{}\n", encoding="utf-8")

    opened = _spy(monkeypatch)
    assert codegraph.prescreen(tree) is None
    assert opened == []


def test_a_link_inside_the_tree_is_allowed_and_never_followed(tmp_path):
    """Only a link that resolves *outside* is refused; an in-tree one is data.

    The link is never followed by the walk either, so a file it points at is
    one element and not two.
    """
    tree = _tree(tmp_path)
    (tree / "real.py").write_text("def real():\n    return 1\n", encoding="utf-8")
    os.symlink("real.py", tree / "link.py")

    assert codegraph.prescreen(tree) is None
    document = codegraph.extract(tree)
    assert {element["source_file"] for element in document["elements"]} == {"real.py"}


# --- instrumentation ------------------


def test_a_refusal_emits_codegraph_refused_with_its_reason(tmp_path, monkeypatch):
    """The refusal is the event, and the event carries the reason a snapshot stores."""
    tree = _tree(tmp_path)
    os.mkfifo(tree / "pipe.py")
    events: list = []

    def capture(component, kind, **fields):
        events.append((component, kind, fields))

    monkeypatch.setattr(codegraph.debuglog, "emit", capture)
    reason = codegraph.prescreen(tree)
    assert events == [("codegraph", "codegraph.refused", {"reason": reason})]
