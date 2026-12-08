"""tests/test_checkout.py — the Scheduler's own checkout.

The remote is a bare repository in tmp_path, so every assertion reads what git
actually did rather than what a mock was told: the bot token reaches no argv and
no file under `.git`, a hook planted in the tree never runs, the import refuses
a `.git` path, the change list is computed against the commit the Worker started
from, and a push cannot overwrite a branch someone else moved.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import sandbox as sb  # noqa: E402
from agentctl import workspace  # noqa: E402
from agentctl.sandbox import UnsafeOutput  # noqa: E402
from _support import _git, image, requires_docker  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

TOKEN = "s3cr3t-bot-token-9f3a"  # secret-scan: allow — a fixture
USER = "tomsquad-bot"
CORRELATION = {"project": 1, "task": 7, "epoch": 2}


@pytest.fixture()
def remote(tmp_path):
    """A bare repository with one commit on main."""
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)], capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    return path


def _checkout(root, remote, branch="task/7"):
    return workspace.Checkout.create(
        root, clone_url=str(remote), username=USER, token=TOKEN,
        default_branch="main", branch=branch, correlation=CORRELATION)


def _write(tree: Path, name: str, content: str) -> None:
    path = tree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# --- create -------------------------------------------------------------------


def test_create_branches_off_the_default_branch(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    assert checkout.head() == _git("rev-parse", "main", cwd=remote).stdout.strip()
    assert _git("rev-parse", "--abbrev-ref", "HEAD",
                cwd=checkout.path).stdout.strip() == "task/7"


def test_a_clone_url_with_userinfo_is_refused(tmp_path, remote):
    with pytest.raises(ValueError):
        workspace.Checkout.create(
            tmp_path / "co", clone_url="http://bot:tok@example.test/x.git",
            username=USER, token=TOKEN, default_branch="main", branch="task/7")


def test_create_refuses_a_root_that_is_not_empty(tmp_path, remote):
    root = tmp_path / "co"
    root.mkdir()
    (root / "junk.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(workspace.CheckoutError):
        _checkout(root, remote)


# --- the credential -----------------------------------------------------------


def test_the_token_reaches_no_argv_and_no_file(tmp_path, remote, monkeypatch):
    """Authentication is per command, in the environment."""
    recorded = []
    real = subprocess.run

    def recorder(argv, *args, **kwargs):
        recorded.append((list(argv), dict(kwargs.get("env") or {})))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(workspace.subprocess, "run", recorder)

    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "add.py", "x = 1\n")
    checkout.commit("token probe")
    checkout.push()

    assert recorded, "no git call was recorded"
    for argv, _env in recorded:
        assert TOKEN not in " ".join(str(part) for part in argv)
    authenticated = [(argv, env) for argv, env in recorded
                     if any(part in ("clone", "ls-remote", "push") for part in argv)]
    assert authenticated, "the commands that need the token were not recorded"
    for _argv, env in authenticated:
        assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
        assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    for path in (checkout.path / ".git").rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path


def test_a_hook_planted_in_the_checkout_never_runs(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    marker = tmp_path / "hook-ran"
    hook = checkout.path / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    _write(checkout.path, "add.py", "x = 1\n")
    checkout.commit("must not run a hook")
    assert not marker.exists(), "a hook in the checkout ran"


# --- the import ---------------------------------------------------------------


def test_import_tree_reports_added_modified_and_deleted(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    base = checkout.head()
    tree = tmp_path / "out"
    # The imported tree IS the working tree: what it lacks, the checkout drops.
    _write(tree, "README.md", "hello\n")
    _write(tree, "add.py", "a\n")
    _write(tree, "sub/keep.txt", "k\n")

    checkout.import_tree(tree)
    assert checkout.changes(base) == [("A", "add.py"), ("A", "sub/keep.txt")]
    checkout.commit("first")

    second = checkout.head()
    _write(tree, "add.py", "b\n")
    (tree / "sub" / "keep.txt").unlink()
    checkout.import_tree(tree)
    assert checkout.changes(second) == [("M", "add.py"), ("D", "sub/keep.txt")]


def test_import_tree_drops_what_the_workers_tree_lacks(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    base = checkout.head()
    tree = tmp_path / "out"
    _write(tree, "add.py", "a\n")
    checkout.import_tree(tree)
    # README.md exists in the checkout's head and not in the Worker's output.
    assert checkout.changes(base) == [("D", "README.md"), ("A", "add.py")]


def test_a_rename_is_a_delete_and_an_add(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    tree = tmp_path / "out"
    _write(tree, "add.py", "a\n")
    checkout.import_tree(tree)
    checkout.commit("first")

    base = checkout.head()
    _write(tree, "renamed.py", "a\n")
    (tree / "add.py").unlink()
    checkout.import_tree(tree)
    assert set(checkout.changes(base)) == {("D", "add.py"), ("A", "renamed.py")}


def test_an_ignored_file_never_appears(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    tree = tmp_path / "out"
    _write(tree, ".gitignore", "ignored.txt\n")
    checkout.import_tree(tree)
    checkout.commit("first")

    base = checkout.head()
    _write(tree, "ignored.txt", "secret\n")
    checkout.import_tree(tree)
    assert checkout.changes(base) == []
    assert (checkout.path / "ignored.txt").exists(), "the file is on disk, just not in git's view"


def test_tomsquad_is_never_imported(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    base = checkout.head()
    tree = tmp_path / "out"
    _write(tree, "README.md", "hello\n")
    _write(tree, "add.py", "a\n")
    _write(tree, ".tomsquad/note.md", "what I tried\n")
    checkout.import_tree(tree)
    assert checkout.changes(base) == [("A", "add.py")]
    assert not (checkout.path / ".tomsquad").exists()


def test_build_artifacts_are_never_imported(tmp_path, remote):
    """A cache a tool wrote is not the Worker's work.

    Five Tasks of 2026-12-08 were refused with `paths: __pycache__/….pyc`: the
    briefing invites a Worker to run the project's gates, and running them
    leaves caches behind. They are dropped where the output is imported, so no
    change list, no gate and no commit ever holds one.
    """
    checkout = _checkout(tmp_path / "co", remote)
    base = checkout.head()
    tree = tmp_path / "out"
    _write(tree, "README.md", "hello\n")
    _write(tree, "calc.py", "value = 1\n")
    _write(tree, "__pycache__/calc.cpython-312.pyc", "bytecode")
    _write(tree, "pkg/__pycache__/mod.cpython-312.pyc", "bytecode")
    _write(tree, "pkg/stray.pyc", "bytecode")
    _write(tree, ".pytest_cache/v/cache/lastfailed", "{}")
    _write(tree, "tests/.pytest_cache/README.md", "cache")

    checkout.import_tree(tree)

    assert checkout.changes(base) == [("A", "calc.py")]
    assert not (checkout.path / "__pycache__").exists()
    assert not (checkout.path / ".pytest_cache").exists()
    assert not (checkout.path / "pkg" / "stray.pyc").exists()
    checkout.commit("work")
    assert [path for _mode, _sha, path in checkout._tree("HEAD")] == [
        "README.md", "calc.py"]


@pytest.mark.parametrize("path, artifact", [
    ("__pycache__/calc.cpython-312.pyc", True),
    ("src/pkg/__pycache__/x.pyc", True),
    ("stray.pyc", True),
    (".pytest_cache/v/cache/nodeids", True),
    ("calc.py", False),
    ("docs/pycache.md", False),
    ("my__pycache__/x.py", False),
])
def test_what_counts_as_a_build_artifact(path, artifact):
    assert workspace.is_artifact(path) is artifact


def test_a_tracked_artifact_is_left_as_the_repository_has_it(tmp_path, remote):
    """The list drops what a run *left*, never what a project chose to track:
    a tracked file under an artifact name is neither deleted nor changed by an
    import, so it cannot become a change no Worker made."""
    checkout = _checkout(tmp_path / "co", remote)
    tree = tmp_path / "out"
    _write(tree, "README.md", "hello\n")
    _write(checkout.path, "legacy.pyc", "tracked")
    checkout._git("add", "-f", "legacy.pyc")
    checkout.commit("a project that tracks one")
    base = checkout.head()

    _write(tree, "legacy.pyc", "rewritten by a run")
    checkout.import_tree(tree)

    assert checkout.changes(base) == []
    assert (checkout.path / "legacy.pyc").read_text() == "tracked"


def test_a_git_path_in_the_workers_output_is_refused(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    tree = tmp_path / "out"
    _write(tree, "a/.git/config", "[remote]\n")
    with pytest.raises(UnsafeOutput):
        checkout.import_tree(tree)


def test_a_link_in_the_workers_output_is_refused(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    tree = tmp_path / "out"
    _write(tree, "add.py", "a\n")
    (tree / "link").symlink_to("add.py")
    with pytest.raises(UnsafeOutput):
        checkout.import_tree(tree)


# --- the export ---------------------------------------------------------------


def test_export_tree_writes_tracked_files_only(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "add.py", "a\n")
    _write(checkout.path, "sub/keep.txt", "k\n")
    checkout.commit("first")
    _write(checkout.path, "untracked.txt", "nope\n")

    dest = tmp_path / "tree"
    checkout.export_tree(dest)
    assert (dest / "add.py").read_text() == "a\n"
    assert (dest / "sub" / "keep.txt").read_text() == "k\n"
    assert not (dest / "untracked.txt").exists()
    assert not (dest / ".git").exists()


def test_export_tree_refuses_a_symlink(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "add.py", "a\n")
    (checkout.path / "link").symlink_to("add.py")
    checkout.commit("with a link")
    with pytest.raises(workspace.CheckoutError):
        checkout.export_tree(tmp_path / "tree")


def test_export_tree_keeps_an_executable_bit(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "run.sh", "#!/bin/sh\necho hi\n")
    (checkout.path / "run.sh").chmod(0o755)
    checkout.commit("script")
    dest = tmp_path / "tree"
    checkout.export_tree(dest)
    assert (dest / "run.sh").stat().st_mode & 0o111


# --- commits, resets and hashes -----------------------------------------------


def test_reset_to_discards_a_commit(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    base = checkout.head()
    _write(checkout.path, "add.py", "a\n")
    checkout.commit("first")
    assert checkout.head() != base

    checkout.reset_to(base)
    assert checkout.head() == base
    assert not (checkout.path / "add.py").exists()


def test_commit_returns_the_current_head_when_nothing_is_staged(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    assert checkout.commit("nothing") == checkout.head()


def test_file_hash_is_the_sha256_of_the_blob(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "add.py", "a\n")
    checkout.commit("first")
    assert checkout.file_hash("add.py") == hashlib.sha256(b"a\n").hexdigest()
    assert checkout.file_hash("absent.py") is None


# --- the push -----------------------------------------------------------------


def test_a_push_cannot_overwrite_a_branch_someone_else_moved(tmp_path, remote):
    first = _checkout(tmp_path / "one", remote)
    _write(first.path, "a.txt", "one\n")
    first.commit("one")
    first.push()
    on_the_remote = _git("rev-parse", "task/7", cwd=remote).stdout.strip()
    assert on_the_remote == first.head()

    second = _checkout(tmp_path / "two", remote)
    _write(second.path, "b.txt", "two\n")
    second.commit("two")
    second.push()

    _write(first.path, "a.txt", "one again\n")
    first.commit("again")
    with pytest.raises(workspace.PushRejected):
        first.push()
    assert _git("rev-parse", "task/7", cwd=remote).stdout.strip() == second.head()


def test_a_push_from_a_fresh_checkout_creates_the_branch(tmp_path, remote):
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "add.py", "a\n")
    checkout.commit("first")
    checkout.push()
    assert _git("rev-parse", "task/7", cwd=remote).stdout.strip() == checkout.head()


# --- The executable bit survives export, copy-in, copy-out and import ----

@pytest.fixture
def sandbox(image):
    """A sealed Sandbox for the round trip; destroyed whatever the test does."""
    name = f"sbx-checkout-{uuid.uuid4().hex[:12]}"
    box = sb.Sandbox.create(
        image, name=name,
        labels={"tomsquad.role": "worker", "tomsquad.db": "tomsquad_test",
                "tomsquad.task": "7", "tomsquad.epoch": "2"})
    try:
        yield box
    finally:
        box.destroy()


@requires_docker
def test_the_execute_bit_survives_the_sandbox_round_trip(tmp_path, remote, sandbox):
    """A no-op Worker's round trip leaves an empty diff and an executable file.

    `export_tree` preserves Git's `100755`, but `_build_tar` wrote every file
    0644, so the copy-back adopted 0644 and git read a mode change on a file the
    Worker never touched — and a clean `./run.sh` acceptance failed with a
    permission error. The fix is in `_build_tar`, and this drives
    the real seam: checkout, copy in, copy out, import.
    """
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "run.sh", "#!/bin/sh\necho hi\n")
    (checkout.path / "run.sh").chmod(0o755)
    _write(checkout.path, "README.md", "hello\n")
    checkout.commit("an executable script")
    base = checkout.head()

    tree = tmp_path / "export"
    checkout.export_tree(tree)
    assert (tree / "run.sh").stat().st_mode & 0o111, "the export already carries the bit"

    sandbox.copy_in(tree)                        # the files a Worker starts from
    out = tmp_path / "out"
    sandbox.copy_out(out)                        # the files it left behind
    checkout.import_tree(out)                    # the Worker changed nothing

    assert (checkout.path / "run.sh").stat().st_mode & 0o111
    assert not (checkout.path / "README.md").stat().st_mode & 0o111
    assert checkout.changes(base) == [], "a no-op Worker changed a mode"


@requires_docker
def test_an_acceptance_command_runs_an_executable_tracked_script(tmp_path, remote, sandbox):
    """`./run.sh` exits zero because the tracked script arrived executable.

    A gate runs the Acceptance Command in a fresh Sandbox on a clean export of
    the commit. If the export's executable bit did not survive
    `copy_in`, a command that runs the tracked script failed for a reason that
    has nothing to do with the work under judgment.
    """
    checkout = _checkout(tmp_path / "co", remote)
    _write(checkout.path, "run.sh", "#!/bin/sh\necho ok\n")
    (checkout.path / "run.sh").chmod(0o755)
    checkout.commit("an executable script")

    tree = tmp_path / "export"
    checkout.export_tree(tree)
    sandbox.copy_in(tree)

    result = sandbox.exec("./run.sh", timeout=30)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "ok"
