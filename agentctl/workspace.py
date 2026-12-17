"""workspace.py — the Scheduler's own Checkout: clone, branch, diff, commit, push.

The Scheduler owns every git operation, in a checkout no Worker ever sees.
A Worker writes files into its Sandbox and exits; it holds
no Git credentials and never runs git.

`Checkout` is that checkout: it clones the Target Project at the Task's base,
exports a clean tree for the Worker, imports the Worker's output as **hostile
data** (a `.git` path, a link or anything that is not a regular file is refused
before a file of the checkout changes), computes the change list itself against
the commit the Worker started from, commits, and pushes.

The credential never touches the checkout's disk or argv: authentication is an
`Authorization: Basic` header passed to the commands that need it through the
environment (`GIT_CONFIG_*` → `http.extraHeader`), so the token reaches no argv,
no URL and no `.git/config`. Every git call disables hooks and fsmonitor, and
the push is a compare-and-set on the remote branch.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
import urllib.parse
from pathlib import Path

from agentctl import debuglog
from agentctl.sandbox import UnsafeOutput

COMPONENT = "checkout"

_GIT_PREFIX = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
_COMMIT_IDENTITY = ("-c", "user.name=tomsquad", "-c", "user.email=tomsquad@localhost")


# What a run leaves behind and nobody wrote: the interpreter's bytecode and
# pytest's cache. A Worker is invited to run the project's gates, and running
# them creates these; they are dropped where its output is imported, so no
# change list, no path, frozen or size gate and no commit ever holds one. A
# directory name matches any path component, a suffix the file's own name. The
# list is fixed here and extended here — one more tool's cache is one more
# entry, never a project's setting.
ARTIFACT_DIRECTORIES = ("__pycache__", ".pytest_cache")
ARTIFACT_SUFFIXES = (".pyc", ".pyo")


def is_artifact(path: str) -> bool:
    """Whether a repository-relative path is a build artifact of the list."""
    parts = path.split("/")
    return (any(part in ARTIFACT_DIRECTORIES for part in parts)
            or parts[-1].endswith(ARTIFACT_SUFFIXES))


class CheckoutError(RuntimeError):
    """The Scheduler's checkout could not do what it was asked."""


class PushRejected(CheckoutError):
    """The remote branch is not where this Checkout last saw it."""


class Checkout:
    """A checkout of one Task's branch, owned entirely by the Scheduler.

    Every git call carries `core.hooksPath=/dev/null` (a hook in the tree can
    never run) and `core.fsmonitor=false`; authentication is an
    `Authorization: Basic` header handed to the commands that need it through
    the environment, never an argv, a URL or `.git/config`. The push
    is a compare-and-set on the remote branch, so it cannot overwrite a branch
    someone else moved.
    """

    def __init__(self, path, *, clone_url: str, username: str, token: str,
                 branch: str, correlation: dict | None = None):
        self.path = Path(path)
        self.clone_url = clone_url
        self.username = username
        self.token = token
        self.branch = branch
        self.correlation = dict(correlation or {})
        self._remote_head = ""

    @classmethod
    def create(cls, root, *, clone_url: str, username: str, token: str,
               default_branch: str, branch: str,
               correlation: dict | None = None) -> "Checkout":
        """Clone the default branch into `root` and branch off its head."""
        if urllib.parse.urlsplit(clone_url).username:
            raise ValueError(
                "clone_url must not carry userinfo; the token travels in the "
                "environment of the commands that need it")
        checkout = cls(root, clone_url=clone_url, username=username, token=token,
                       branch=branch, correlation=correlation)
        checkout._clone(default_branch)
        return checkout

    # -- git ------------------------------------------------------------------

    def _environment(self, *, auth: bool) -> dict:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        if auth:
            credential = base64.b64encode(
                f"{self.username}:{self.token}".encode("utf-8")).decode("ascii")
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {credential}"
        return env

    def _run(self, *args: str, auth: bool = False, check: bool = True,
             input: bytes | None = None, error=CheckoutError):
        argv = ["git", *_GIT_PREFIX, *args]
        proc = subprocess.run(argv, cwd=str(self.path), input=input,
                              capture_output=True, env=self._environment(auth=auth))
        if check and proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip()
            raise error(f"git {args[0]} failed: {message}")
        return proc

    def _git(self, *args: str, auth: bool = False) -> str:
        return self._run(*args, auth=auth).stdout.decode("utf-8", "replace")

    def _emit(self, kind: str, **fields) -> None:
        debuglog.emit(COMPONENT, kind, **self.correlation, **fields)

    # -- the checkout ---------------------------------------------------------

    def _clone(self, default_branch: str) -> None:
        if self.path.exists() and any(self.path.iterdir()):
            raise CheckoutError(f"the checkout root {self.path} is not empty")
        self.path.mkdir(parents=True, exist_ok=True)
        self._run("clone", "--branch", default_branch, self.clone_url, ".", auth=True)
        # Remembered only for the push's lease ("" when the branch is new): the
        # branch itself is created here, at the clone's head.
        self._remote_head = self._remote_head_of_branch()
        self._run("checkout", "-b", self.branch)
        self._emit("checkout.created", branch=self.branch, base=self.head())

    def _remote_head_of_branch(self) -> str:
        out = self._git("ls-remote", "--heads", "origin",
                        f"refs/heads/{self.branch}", auth=True)
        for line in out.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{self.branch}":
                return sha.strip()
        return ""

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def file_hash(self, path: str, ref: str = "HEAD") -> "str | None":
        """The sha256 of one blob in the checkout, or None when it is absent."""
        proc = self._run("cat-file", "blob", f"{ref}:{path}", check=False)
        if proc.returncode != 0:
            return None
        return hashlib.sha256(proc.stdout).hexdigest()

    def paths_under(self, prefix: str, ref: str = "HEAD") -> list:
        """The files `ref` holds at or under `prefix`, by repository path."""
        proc = self._run("ls-tree", "-r", "-z", "--name-only", ref, "--", prefix,
                         check=False)
        if proc.returncode != 0:
            return []
        return sorted(name.decode("utf-8", "surrogateescape")
                      for name in proc.stdout.split(b"\0") if name)

    def export_tree(self, dest, ref: str = "HEAD") -> Path:
        """Write every blob of `ref` under `dest`, at its repository path.

        `git archive` is not used: it applies `.gitattributes`. A symlink or a
        submodule is refused before anything is written — a Worker's tree is
        plain files, and a gate that silently followed a link would be evidence
        of something else entirely.
        """
        dest = Path(dest)
        entries = self._tree(ref)
        for mode, _sha, path in entries:
            if mode in ("120000", "160000"):
                kind = "a symlink" if mode == "120000" else "a submodule"
                raise CheckoutError(f"unsupported entry in {ref}: {kind} at {path}")
        blobs = self._blobs([sha for _mode, sha, _path in entries])
        for (mode, _sha, path), data in zip(entries, blobs):
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            os.chmod(target, 0o755 if mode == "100755" else 0o644)
        return dest

    def _tree(self, ref: str) -> list:
        """`git ls-tree -r -z`: (mode, blob sha, path), in repository order."""
        entries = []
        for record in self._run("ls-tree", "-r", "-z", ref).stdout.split(b"\0"):
            if not record:
                continue
            meta, _, raw_path = record.partition(b"\t")
            mode, _kind, sha = meta.decode("ascii").split(" ", 2)
            entries.append((mode, sha, raw_path.decode("utf-8", "surrogateescape")))
        return entries

    def _blobs(self, shas: list) -> list:
        """Every blob in one `git cat-file --batch` pass."""
        if not shas:
            return []
        query = "".join(f"{sha}\n" for sha in shas).encode("ascii")
        out = self._run("cat-file", "--batch", input=query).stdout
        found: dict[str, bytes] = {}
        position = 0
        while position < len(out):
            end = out.index(b"\n", position)
            header = out[position:end].decode("utf-8", "replace")
            position = end + 1
            fields = header.split(" ")
            if len(fields) != 3:
                raise CheckoutError(f"git cat-file could not read {header}")
            sha, _kind, size = fields
            found[sha] = out[position:position + int(size)]
            position += int(size) + 1
        return [found[sha] for sha in shas]

    def import_tree(self, src) -> None:
        """Make the working tree equal to `src` — Worker output, as data.

        `.git` is never touched, `src/.tomsquad/` is never imported, and a path
        with a `.git` component anywhere, a link, or anything that is not a
        regular file is hostile data and is refused before a single
        file of the checkout is changed.

        A build artifact (:func:`is_artifact`) is checked like everything else
        and then not imported. One the repository tracks stays exactly as the
        head has it, so the list can neither add a change nor delete a file.
        """
        src = Path(src)
        tracked = [path for _mode, _sha, path in self._tree("HEAD")
                   if is_artifact(path)]
        entries = []
        dropped = 0
        for path in sorted(src.rglob("*")):
            relative = path.relative_to(src)
            name = relative.as_posix()
            if any(part == ".git" for part in relative.parts):
                self._emit("checkout.import_refused", path=name)
                raise UnsafeOutput(f"a .git path in the Worker's output: {name}")
            if path.is_symlink():
                self._emit("checkout.import_refused", path=name)
                raise UnsafeOutput(f"a link in the Worker's output: {name}")
            if not path.is_dir() and not path.is_file():
                self._emit("checkout.import_refused", path=name)
                raise UnsafeOutput(f"not a regular file in the Worker's output: {name}")
            if is_artifact(name):
                dropped += path.is_file()
                continue
            entries.append((path, relative))

        for child in sorted(self.path.iterdir()):
            if child.name == ".git":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()

        for path, relative in entries:
            if relative.parts and relative.parts[0] == ".tomsquad":
                continue
            target = self.path / relative
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                os.chmod(target, 0o755 if path.stat().st_mode & 0o111 else 0o644)
        if tracked:
            self._run("checkout", "HEAD", "--", *tracked)
        if dropped:
            self._emit("checkout.artifacts_dropped", files=dropped)

    def changes(self, base_sha: str) -> list:
        """`(status, path)` pairs against a commit — `A`, `M` or `D`.

        Read in the Scheduler's own checkout, against the commit the Worker
        started from, so a Worker that committed its own work changes nothing
        here. Ignored files never appear; a rename is a `D` and an `A`.
        """
        self._git("add", "-A")
        return self._name_status(self._run("diff", "--cached", "--no-renames",
                                           "--name-status", "-z", base_sha).stdout)

    @staticmethod
    def _name_status(data: bytes) -> list:
        fields = data.split(b"\0")
        changes = []
        index = 0
        while index + 1 < len(fields):
            status = fields[index].decode("utf-8", "replace")
            path = fields[index + 1].decode("utf-8", "surrogateescape")
            index += 2
            if not status:
                continue
            changes.append(("M" if status == "T" else status, path))
        return changes

    def commit(self, message: str) -> str:
        """Commit the working tree; the head, new or unchanged."""
        self._git("add", "-A")
        if not self._staged():
            return self.head()
        files = [path for _status, path in
                 self._name_status(self._run("diff", "--cached", "--no-renames",
                                             "--name-status", "-z", "HEAD").stdout)]
        self._run(*_COMMIT_IDENTITY, "commit", "-m", message)
        sha = self.head()
        self._emit("checkout.committed", sha=sha, files=files)
        return sha

    def _staged(self) -> bool:
        return self._run("diff", "--cached", "--quiet", check=False).returncode == 1

    def reset_to(self, sha: str) -> None:
        """Discard everything the attempt left: a failed attempt is evidence."""
        self._git("reset", "--hard", sha)
        self._git("clean", "-fdx")

    def push(self) -> None:
        """Compare-and-set on the remote branch, never a blind overwrite."""
        lease = f"refs/heads/{self.branch}:{self._remote_head}"
        try:
            self._run("push", f"--force-with-lease={lease}", "origin",
                      f"HEAD:refs/heads/{self.branch}", auth=True, error=PushRejected)
        except PushRejected as rejected:
            self._emit("checkout.push_rejected", branch=self.branch)
            raise
        self._remote_head = self.head()
        self._emit("checkout.pushed", sha=self._remote_head)
