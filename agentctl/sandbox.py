"""agentctl/sandbox.py — the Worker sandbox.

The seal is a property of construction: a Sandbox is a container with no
network, no host mounts, no `.git` and no credentials, created for one
attempt and destroyed afterwards. Files move in and out by copy; what
comes out is hostile data. Every Sandbox event carries the Task and the
epoch from its `tomsquad.task` and `tomsquad.epoch` labels.

A command that ends with exit code 127 asked for a program the Sandbox does
not have, and the shell names it in its own message. The Sandbox records that
name, bounded and only when it can be a program name, so the Scheduler can
write it on the attempt's row (`missing_programs`).
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import debuglog

COMPONENT = "sandbox"

BASE_IMAGE = "tomsquad-worker-base:1"

#: The repository root: a repository-relative overlay path resolves
#: against it, and a build context that escapes it is refused by name.
ROOT = Path(__file__).resolve().parent.parent

#: The base image's own inputs, defined once. Production and every test
#: fixture build the base through :func:`ensure_base_image`, so the context is
#: always ``docker/worker`` and the content address does not move with ``.git``,
#: ``.venv`` or a log beside it.
BASE_DOCKERFILE = ROOT / "docker" / "worker" / "Dockerfile.base"
BASE_CONTEXT = ROOT / "docker" / "worker"

_WORKER_UID = 10001
MAX_OUTPUT_BYTES = 64 * 1024

#: The host-side deadline of one ``read_file``. A report in a
#: Sandbox's tmpfs is read in milliseconds; this is the backstop for a path that
#: stops answering after it has been typed — swapped between the stat and the
#: open, or a daemon that goes quiet — and it is what keeps a path a Worker wrote
#: from holding a gate open for ever.
READ_DEADLINE = 30

#: The two exit codes the read script below uses for what is not a report.
#: Neither is `cat`'s (1) nor `timeout`'s (124, and 137 when it has to SIGKILL).
_READ_REFUSED = 9
_READ_ABSENT = 10

#: The read runs inside the Sandbox, because that is where the path is. `test`
#: *stats* a path and never opens it, which is the whole point: `cat` on a FIFO
#: waits for a writer for ever, so the path must be refused before any byte
#: exists rather than waited out. A symlink is refused, never followed — and so
#: is every other thing that is not a regular file. Only then does the reader
#: `cat` it, under the `timeout -s KILL` the caller wraps around this script.
_READ_SCRIPT = """\
if [ -L "$1" ]; then printf 'symlink' >&2; exit {refused}
elif [ -d "$1" ]; then printf 'directory' >&2; exit {refused}
elif [ -p "$1" ]; then printf 'fifo' >&2; exit {refused}
elif [ -b "$1" ] || [ -c "$1" ]; then printf 'device' >&2; exit {refused}
elif [ -S "$1" ]; then printf 'socket' >&2; exit {refused}
elif [ -f "$1" ]; then exec cat -- "$1"
elif [ -e "$1" ]; then printf 'special file' >&2; exit {refused}
else exit {absent}
fi
""".format(refused=_READ_REFUSED, absent=_READ_ABSENT)


@dataclass(frozen=True)
class Limits:
    """The hard limits of one Sandbox (the contract's defaults)."""

    cpus: str = "2"
    memory: str = "2g"
    pids: int = 512
    tmp_size: str = "512m"


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: str
    truncated: bool
    timed_out: bool


#: The exit code a POSIX shell ends a command with when it did not find the
#: program the command named.
NOT_FOUND_EXIT = 127

#: What a program name can be, and how long: a bare name — no path, no space,
#: no shell syntax. A name the shell printed is still output of a Sandbox, so
#: whatever else it printed is never recorded.
PROGRAM_NAME_CHARS = 64
PROGRAM_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,%d}" % (PROGRAM_NAME_CHARS - 1))

#: The most distinct programs one output, and one Sandbox, records.
MAX_MISSING_PROGRAMS = 16

#: The shell's own message for a program it did not find, one line each: dash
#: (the Worker image's ``/bin/sh``, ``sh: 1: rg: not found``), bash (``bash:
#: line 1: rg: command not found``) and busybox's ash (``sh: rg: not found``).
#: Only a shell's name may stand first; a program's own "not found" is not the
#: shell's verdict.
_NOT_FOUND_LINE = re.compile(
    r"(?:(?:/usr)?/bin/)?(?:sh|bash|dash|ash): (?:line )?(?:\d+: )?"
    r"(?P<name>\S+): (?:command )?not found")


def missing_programs(output: str) -> list[str]:
    """The programs a shell's own message in ``output`` says it did not find.

    In the order the shell named them, each once, at most
    :data:`MAX_MISSING_PROGRAMS`, and only names :data:`PROGRAM_NAME` admits: a
    path (``./build.sh``) is a file of the Workspace, not a program an image
    lacks. The caller reads this only for a command that ended with
    :data:`NOT_FOUND_EXIT`.
    """
    found: list[str] = []
    for line in (output or "").splitlines():
        match = _NOT_FOUND_LINE.fullmatch(line.strip())
        if match is None:
            continue
        name = match.group("name")
        if PROGRAM_NAME.fullmatch(name) and name not in found:
            found.append(name)
            if len(found) >= MAX_MISSING_PROGRAMS:
                break
    return found


class SandboxError(RuntimeError):
    """An infrastructure failure: docker refused or could not run."""


class UnsafeOutput(Exception):
    """The Worker's output is hostile data and was refused."""


def create_argv(image, name, labels, limits: Limits, *, parent: str = "") -> list[str]:
    """The sealed `docker create` command line, pure for the tests.

    ``parent`` is the cgroup the Sandbox joins when its deployment is bounded
    as a whole (``SANDBOX_CGROUP_PARENT``); empty, Docker's default stands.
    """
    argv = [
        "docker", "create",
        "--name", name,
        "--init",
        "--network", "none",
        "--read-only",
        "--tmpfs", f"/tmp:rw,size={limits.tmp_size},mode=1777",
        "--mount", "type=volume,dst=/workspace",
        "--user", f"{_WORKER_UID}:{_WORKER_UID}",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(limits.pids),
        "--memory", limits.memory,
        "--cpus", limits.cpus,
        "--workdir", "/workspace",
        "-e", "HOME=/tmp/home",
        # A Sandbox writes no bytecode. A Task once lost two model attempts to
        # `paths: ...__pycache__...pyc` — the Acceptance Command's own pytest
        # imported a module, the interpreter cached it, and the path gate refused
        # a path no plan named. The artifact is prevented here rather
        # than excused in the gate, so no path rule is loosened. Both roles this
        # builder serves — the Worker's Sandbox and the gate's — are sealed and
        # ephemeral, and neither should leave bytecode behind.
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        # The same for pytest's own cache directory, for the same reason. An
        # explicit compile still writes bytecode whatever the environment says,
        # so the Checkout also drops both where it imports a Worker's output
        # (`workspace.is_artifact`).
        "-e", "PYTEST_ADDOPTS=-p no:cacheprovider",
    ]
    if parent:
        argv += ["--cgroup-parent", parent]
    for key, value in sorted((labels or {}).items()):
        argv += ["--label", f"{key}={value}"]
    argv += [image, "sleep", "infinity"]
    return argv


def _run(argv: list[str], *, input: bytes | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(argv, input=input, capture_output=True)
    if proc.returncode != 0:
        raise SandboxError(
            f"{' '.join(argv[:3])} failed: {proc.stderr.decode(errors='replace').strip()}"
        )
    return proc


def _correlation(labels: dict) -> dict:
    """task and epoch as ints, from the tomsquad labels, when present."""
    correlation = {}
    for key, name in (("tomsquad.task", "task"), ("tomsquad.epoch", "epoch")):
        raw = (labels or {}).get(key)
        if raw is None:
            continue
        try:
            correlation[name] = int(raw)
        except (TypeError, ValueError):
            pass
    return correlation


class Sandbox:
    def __init__(self, name: str, labels: dict | None = None, limits: Limits | None = None):
        self.name = name
        self.labels = dict(labels or {})
        self.limits = limits or Limits()
        # The programs a command of this Sandbox asked for and did not find,
        # as its shell named them. One Sandbox is one attempt, so this is the
        # attempt's record; the Scheduler writes it on the attempt's row.
        self.missing_programs: list[str] = []

    @classmethod
    def create(cls, image, *, name, labels, limits=Limits()) -> "Sandbox":
        _run(create_argv(image, name, labels, limits,
                         parent=os.environ.get("SANDBOX_CGROUP_PARENT", "")))
        _run(["docker", "start", name])
        return cls(name, labels, limits)

    def copy_in(self, src) -> None:
        """Copy a file or directory in as a tar: owned by 10001, no .git."""
        src = Path(src)
        with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as handle:
            tar_path = Path(handle.name)
        try:
            _build_tar(src, tar_path)
            _run(["docker", "cp", "-a", "-", f"{self.name}:/workspace"],
                 input=tar_path.read_bytes())
        finally:
            tar_path.unlink(missing_ok=True)

    def exec(self, command, *, timeout, stdin=None) -> ExecResult:
        """Run one command with both pipes drained while it runs.

        The capture is bounded *while it runs*: stdout and
        stderr are read as they arrive and at most ``MAX_OUTPUT_BYTES`` of them
        is retained for the model, so a command that writes without end cannot
        grow the builder's memory. Two things are deliberate. The command is not
        killed at the cap — ``truncated`` is a fact about the model's copy, not a
        reason to stop the work. And no evidence is lost to the bound: while the
        debug sink is on, every chunk read is handed to it as a blob, and the
        sink's own capped blob path is the only cap on the evidence.
        """
        argv = [
            "docker", "exec", "-i", "-u", str(_WORKER_UID), "-w", "/workspace", self.name,
            "timeout", "-s", "KILL", str(timeout), "sh", "-c", command,
        ]
        correlation = {name: _correlation(self.labels).get(name)
                       for name in ("task", "epoch")}
        correlation = {name: value for name, value in correlation.items() if value is not None}
        started = time.monotonic()

        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        retained = bytearray()
        overflow = False
        lock = threading.Lock()

        def drain(stream) -> None:
            """Read one pipe, retaining at most the model's cap of it."""
            nonlocal overflow
            try:
                while True:
                    chunk = stream.read(MAX_OUTPUT_BYTES)
                    if not chunk:
                        break
                    with lock:
                        room = MAX_OUTPUT_BYTES - len(retained)
                        if room > 0:
                            retained.extend(chunk[:room])
                        if len(chunk) > room:
                            overflow = True
                    if debuglog.enabled():
                        debuglog.emit_blob(COMPONENT, "sandbox.output", "output", chunk,
                                           **correlation)
            finally:
                stream.close()

        readers = [
            threading.Thread(target=drain, args=(proc.stdout,), daemon=True),
            threading.Thread(target=drain, args=(proc.stderr,), daemon=True),
        ]
        for reader in readers:
            reader.start()
        if stdin is not None:
            try:
                proc.stdin.write(stdin)
            except OSError:
                pass  # the command closed its end; its exit code is the answer
            try:
                proc.stdin.close()
            except OSError:
                pass  # already broken; the command has exited either way
        timed_out = False
        try:
            proc.wait(timeout=timeout + 15)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait()
            exit_code = 137
        else:
            exit_code = proc.returncode
        for reader in readers:
            reader.join()
        if exit_code == 137:  # killed by our `timeout -s KILL` (or the OOM killer)
            timed_out = True
        duration_ms = int((time.monotonic() - started) * 1000)

        truncated = overflow
        output = bytes(retained).decode("utf-8", errors="replace")

        debuglog.emit(COMPONENT, "sandbox.exec",
                      exit_code=exit_code, duration_ms=duration_ms, truncated=truncated,
                      **correlation, command=command)
        if exit_code == NOT_FOUND_EXIT:
            self._note_missing(output, correlation)
        return ExecResult(exit_code, output, truncated, timed_out)

    def _note_missing(self, output: str, correlation: dict) -> None:
        """Record the programs the shell said it did not find, within the bound."""
        new = [name for name in missing_programs(output)
               if name not in self.missing_programs]
        new = new[:max(0, MAX_MISSING_PROGRAMS - len(self.missing_programs))]
        if not new:
            return
        self.missing_programs.extend(new)
        debuglog.emit(COMPONENT, "sandbox.missing_program", **correlation,
                      programs=new)

    def copy_out(self, dest, *, max_file_bytes=10_000_000, max_total_bytes=500_000_000) -> None:
        """`docker cp` the workspace back and extract it, refusing hostile data."""
        proc = subprocess.Popen(
            ["docker", "cp", f"{self.name}:/workspace", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = proc.stdout.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_total_bytes + (1 << 20):
                    proc.kill()
                    raise UnsafeOutput(
                        f"workspace exceeds max_total_bytes ({max_total_bytes})"
                    )
                chunks.append(chunk)
        finally:
            proc.stdout.close()
            stderr = proc.stderr.read()
            proc.stderr.close()
            proc.wait()
        if proc.returncode != 0:
            raise SandboxError(f"docker cp failed: {stderr.decode(errors='replace').strip()}")

        try:
            files, bytes_total = _extract_tar(
                b"".join(chunks), Path(dest),
                max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes,
            )
        except UnsafeOutput as unsafe:
            debuglog.emit(COMPONENT, "sandbox.unsafe_output",
                          task=_correlation(self.labels).get("task"),
                          epoch=_correlation(self.labels).get("epoch"),
                          reason=str(unsafe))
            raise
        debuglog.emit(COMPONENT, "sandbox.copied_out",
                      task=_correlation(self.labels).get("task"),
                      epoch=_correlation(self.labels).get("epoch"),
                      files=files, bytes=bytes_total)

    def _refuse(self, path, reason: str) -> UnsafeOutput:
        """Name a hostile path, record it, and hand back the refusal to raise."""
        debuglog.emit(COMPONENT, "sandbox.read_refused", path=str(path), reason=reason,
                      **_correlation(self.labels))
        return UnsafeOutput(f"{path} is refused: {reason}")

    def read_file(self, path, *, max_bytes=5_000_000, deadline=READ_DEADLINE) -> bytes | None:
        """Read one regular file out of the Sandbox, or None when there is none.

        `docker cp` cannot read `/tmp`, which is a tmpfs — and the JUnit
        report the Acceptance Command writes lives there. The path is
        written by the code under judgment, so nothing about it is trusted:
        a symlink, a directory, a FIFO, a device, a socket
        or any other special file is refused by name *before* anything is
        opened — `test` stats and never opens, so a FIFO cannot make the read
        wait for a writer that never comes — and the read that follows is
        bounded by a host-side ``deadline``, after which the reader is killed
        and reaped. A file past ``max_bytes`` is not a report but an attack
        surface: the read stops there and raises, exactly as it always has.
        """
        proc = subprocess.Popen(
            ["docker", "exec", "-u", str(_WORKER_UID), self.name,
             "timeout", "-s", "KILL", str(int(deadline) + 1),
             "sh", "-c", _READ_SCRIPT, "tomsquad-read", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        read: dict = {}
        answered = threading.Event()

        def pump() -> None:
            """Drain the reader, at most the model's cap plus the byte that
            proves there was more. stdout is closed before stderr is read: a
            file past the cap leaves the command still writing, and only this
            end closing lets it finish instead of deadlocking the two pipes."""
            try:
                read["stdout"] = proc.stdout.read(max_bytes + 1)
            finally:
                proc.stdout.close()
                try:
                    read["stderr"] = proc.stderr.read()
                finally:
                    proc.stderr.close()
                    answered.set()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        if not answered.wait(deadline):
            proc.kill()
            proc.wait()          # reaped: it does not go on holding the pipe
            reader.join(timeout=1)
            raise self._refuse(path, f"no answer within the read deadline ({deadline}s)")
        proc.wait()
        data = read.get("stdout") or b""
        if proc.returncode == _READ_REFUSED and not data:
            kind = (read.get("stderr") or b"").decode("utf-8", "replace").strip()
            raise self._refuse(path, kind or "not a regular file")
        if len(data) > max_bytes:
            raise UnsafeOutput(f"{path} exceeds max_bytes ({max_bytes})")
        if proc.returncode != 0:
            return None
        return data

    def destroy(self) -> None:
        proc = subprocess.run(["docker", "rm", "-f", "-v", self.name], capture_output=True)
        stderr = proc.stderr.decode(errors="replace")
        if proc.returncode != 0 and "No such container" not in stderr:
            raise SandboxError(f"docker rm {self.name} failed: {stderr.strip()}")


def _build_tar(src: Path, dest: Path) -> None:
    """A tar of `src`'s contents: a file lands under its own name, a
    directory's contents land at the archive root (the `docker cp src/.`
    semantics, so a task's exported tree is `/workspace` and not
    `/workspace/<tmp name>`), every entry owned by 10001, every `.git`
    skipped. A file with any execute bit lands `0755` and every other file
    `0644`; a directory lands `0755`. Symlinks in the
    source are not copied."""
    with tarfile.open(dest, "w") as tar:

        def add_file(path: Path, arcname: str) -> None:
            info = tarfile.TarInfo(arcname)
            info.size = path.stat().st_size
            # Only two normalized modes cross this seam, and they are
            # built from the execute bit rather than copied.
            # `workspace.export_tree` already turned Git's 100755/100644 into
            # 0755/0644, so a tracked executable arrives executable and returns
            # executable — a no-op Worker leaves an empty diff, and a clean
            # `./run.sh` acceptance is not refused for a mode. Setuid, setgid
            # and sticky cannot enter: 0644 and 0755 are the only values here.
            info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            _own(info)
            with open(path, "rb") as handle:
                tar.addfile(info, handle)

        def add_dir(arcname: str) -> None:
            info = tarfile.TarInfo(arcname)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            _own(info)
            tar.addfile(info)

        if src.is_file():
            add_file(src, src.name)
            return
        for path in sorted(src.rglob("*")):
            relative = path.relative_to(src)
            if any(part == ".git" for part in relative.parts):
                continue
            arcname = relative.as_posix()
            if path.is_dir():
                add_dir(arcname)
            elif path.is_file():
                add_file(path, arcname)
            # symlinks in the source tree are not copied: output stays plain


def _own(info: tarfile.TarInfo) -> None:
    info.uid = _WORKER_UID
    info.gid = _WORKER_UID
    info.uname = "worker"
    info.gname = "worker"


def _extract_tar(data: bytes, dest, *, max_file_bytes=10_000_000,
                 max_total_bytes=500_000_000) -> tuple[int, int]:
    """Extract a `docker cp` tar, stripping the leading `workspace/`
    component, refusing links, devices, escaping paths and oversized files.
    Returns (files, bytes)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    files = 0
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
        while True:
            member = tf.next()
            if member is None:
                break
            parts = member.name.split("/")
            if parts and parts[0] == "workspace":
                parts = parts[1:]
            rel = "/".join(parts)
            if rel in ("", "."):
                continue  # the workspace directory itself
            _check_path(rel, member.name)
            if member.issym() or member.islnk():
                raise UnsafeOutput(f"link in workspace output: {member.name}")
            if member.isdev():
                raise UnsafeOutput(f"device or FIFO in workspace output: {member.name}")
            if member.size > max_file_bytes:
                raise UnsafeOutput(
                    f"file {rel} is {member.size} bytes, over max_file_bytes ({max_file_bytes})"
                )
            total += member.size
            if total > max_total_bytes:
                raise UnsafeOutput(
                    f"workspace exceeds max_total_bytes ({max_total_bytes})"
                )
            fixed = member.replace(name=rel)
            if member.isreg():
                files += 1
            tf.extract(fixed, path=dest, filter="data")
    return files, total


def _check_path(rel: str, original: str) -> None:
    if rel.startswith("/") or rel.startswith("\\"):
        raise UnsafeOutput(f"absolute path in workspace output: {original}")
    if ".." in Path(rel).parts:
        raise UnsafeOutput(f"path escapes the workspace: {original}")


def sweep(label_filter, keep=frozenset()) -> int:
    """Remove every container carrying the labels, except `keep`."""
    if isinstance(label_filter, str):
        filters = [label_filter]
    else:
        filters = [f"{key}={value}" for key, value in sorted(label_filter.items())]
    argv = ["docker", "ps", "-a", "--format", "{{.Names}}"]
    for item in filters:
        argv += ["--filter", f"label={item}"]
    names = [name for name in _run(argv).stdout.decode().split() if name]
    removed = 0
    for name in names:
        if name in keep:
            continue
        _run(["docker", "rm", "-f", "-v", name])
        removed += 1
    debuglog.emit(COMPONENT, "sandbox.swept", labels=filters, removed=removed)
    return removed


def ensure_image(tag, dockerfile, context, *, extra=(), **kwargs) -> str:
    """Build the addressed image only when the daemon does not have it yet.

    The address comes from :mod:`agentctl.images`, so the tag a build
    produces is ``<tag>-<address>``: a rebuild with nothing changed finds the image
    and runs no build, and a change anywhere in the inputs produces a new identity.
    The **fixed tag still names the same build** — ``images.ensure`` tags both — so
    a caller that types or resolves ``tomsquad-worker-base:1`` is unaffected.
    Returns the addressed tag.
    """
    from . import images

    try:
        return images.ensure(tag, dockerfile, context, extra=extra, **kwargs)
    except images.ImageError as error:
        raise SandboxError(str(error)) from None


def ensure_base_image() -> str:
    """Build the Worker base image if the daemon lacks it; return its addressed tag.

    The one seam for the base's build inputs: every caller — the builder
    at startup, a project overlay's ``FROM`` and the tests' fixtures — names the
    same Dockerfile and the same ``docker/worker`` context by calling this, so
    they compute one address and contend for one build rather than each racing
    its own.
    """
    return ensure_image(BASE_IMAGE, BASE_DOCKERFILE, BASE_CONTEXT)


def image_identity(image) -> dict:
    """What the daemon says an image *is*: its id, beside the name it was asked by.

    ``id`` is the image's content digest (``sha256:…``) — the one name that
    cannot move to another build — and ``repo_digests`` the registry digests of
    an image that was pulled or pushed. A Sandbox may be created from the id as
    from a tag. An image the daemon does not hold, or a daemon that does not
    answer, is ``id: None``: the caller keeps the tag and the Sandbox that asks
    for it reports why there is none.
    """
    identity = {"ref": image, "id": None, "repo_digests": []}
    try:
        done = subprocess.run(
            ["docker", "image", "inspect", "--format",
             "{{.Id}} {{json .RepoDigests}}", image], capture_output=True)
    except OSError:
        return identity
    if done.returncode != 0:
        return identity
    found, _, digests = done.stdout.decode("utf-8", "replace").strip().partition(" ")
    identity["id"] = found or None
    try:
        identity["repo_digests"] = list(json.loads(digests or "[]") or [])
    except ValueError:
        pass
    return identity


def image_for(project) -> str:
    """The image for a project: the base, or the overlay's content address."""
    overlay = (project.get("worker_image") if isinstance(project, dict) else project) or None
    if not overlay:
        return BASE_IMAGE
    path = Path(overlay)
    try:
        content = path.read_bytes()
    except OSError as error:
        raise SandboxError(f"cannot read the project overlay {overlay}: {error}") from error
    for line in content.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            if not stripped.startswith(f"FROM {BASE_IMAGE}"):
                raise ValueError(
                    f"project overlay must start with 'FROM {BASE_IMAGE}', got: {stripped!r}"
                )
            break
    slug = project.get("slug") if isinstance(project, dict) else "project"
    # An overlay extends the base, so the base's own address is one of its
    # inputs — an overlay over a new base is a new image even when its bytes did not
    # move, which a tag over the overlay's bytes alone cannot say. The base's address
    # is read alone: this runs inside the application image, which does not carry
    # `docker/app/`, and every address there would read an input it does not hold.
    from . import images

    name = images.overlay_address(slug, path, base_address=images.base_address())
    return f"tomsquad-worker-{slug}:{name}"


def overlay_context(overlay) -> Path:
    """The directory a project overlay's Dockerfile lives in, as build context.

    ``ensure_image`` builds with the Dockerfile's own directory as the context —
    the base image is built exactly that way — so a case's overlay COPYs its
    ``requirements.txt`` from beside the Dockerfile rather than from the whole
    repository. The path is resolved, and refused when it escapes the repository
    root: a context is read by the daemon, and nothing outside this repository
    may become one.
    """
    path = Path(overlay)
    resolved = path.resolve() if path.is_absolute() else (ROOT / path).resolve()
    context = resolved.parent
    if not context.is_relative_to(ROOT):
        raise SandboxError(
            f"the project overlay {overlay} escapes the repository root {ROOT}")
    return context


def _image_row(project) -> dict:
    """The two keys ``image_for`` reads, from a project row or a plain dict."""
    if isinstance(project, dict):
        return project
    return {"slug": getattr(project, "slug", "project"),
            "worker_image": getattr(project, "worker_image", None)}


def pinned_image(digest: str) -> str:
    """The image id a project pinned (``sandbox.image_digest``), if the daemon holds it.

    A pin the daemon does not hold is refused here, by name, rather than as a
    ``docker create`` error inside an attempt: the remedy is to load or build
    that image, or to clear the setting.
    """
    identity = image_identity(digest)
    if identity.get("id") != digest:
        raise SandboxError(
            f"the project pins its Sandbox image to {digest} (sandbox.image_digest),"
            f" and this daemon does not hold it — load or build that image, or"
            f" clear the setting")
    return digest


def _offline(project) -> bool:
    """Whether the project's settings say it runs offline (``sandbox.offline``)."""
    slug = _image_row(project).get("slug")
    try:
        from . import projects
        return bool(projects.settings_for(slug)[0].get("sandbox.offline"))
    except Exception:
        return False


def ensure_project_image(project, *, offline=None) -> str:
    """Build a project's overlay image: the call ``image_for`` never had.

    ``image_for`` decides the tag — the base, or the overlay's content address —
    and this builds it, once, before the project's loop claims anything. The
    network here is the **docker build's**, in the daemon; the Sandbox that runs
    afterwards still carries ``--network none``.
    A project with no overlay is the base image and nothing else
    is built: the base itself is ensured first, here and at the builder's startup.
    A project that runs offline (``sandbox.offline``, read from its settings
    when ``offline`` is not given) builds its overlay with no network at all,
    so its packages come from the overlay's own wheels.
    """
    # The fixed tag must exist before an overlay builds `FROM` it, so the
    # base is ensured first even when the overlay itself is already built.
    ensure_base_image()
    row = _image_row(project)
    tag = image_for(row)
    overlay = row.get("worker_image") or None
    if not overlay:
        return tag
    path = Path(overlay)
    if not path.is_absolute():
        path = ROOT / path
    if offline is None:
        offline = _offline(row)
    ensure_image(tag, path, overlay_context(overlay),
                 **({"network": "none"} if offline else {}))
    return tag