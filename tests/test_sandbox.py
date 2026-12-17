"""tests/test_sandbox.py — the Worker sandbox.

The seal is a property of construction: the unit tests prove
the shape of the command line, the tar we copy in and the extractor's
refusals; the Docker tests prove them against a real daemon and run in
the gate (the check service mounts the socket and sets TOMSQUAD_DOCKER=1).
"""

import io
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
import tracemalloc
import types
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog  # noqa: E402
from agentctl import sandbox as sb  # noqa: E402
from _support import requires_docker  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

requires_docker = requires_docker

LABELS = {
    "tomsquad.role": "worker",
    "tomsquad.db": "tomsquad_test",
    "tomsquad.task": "7",
    "tomsquad.epoch": "2",
}


@pytest.fixture(autouse=True)
def _pristine_sink():
    """A pristine debug sink per test — its switch is cached per process."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# --- the pure command line ----------------------------------------------------


def test_create_argv_seals_everything():
    argv = sb.create_argv(sb.BASE_IMAGE, "sbx-1", LABELS, sb.Limits())
    text = " ".join(argv)

    assert argv[:2] == ["docker", "create"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--security-opt" in argv and argv[argv.index("--security-opt") + 1] == "no-new-privileges"
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "512"
    assert "--memory" in argv and argv[argv.index("--memory") + 1] == "2g"
    assert "--cpus" in argv and argv[argv.index("--cpus") + 1] == "2"
    assert "--tmpfs" in argv and argv[argv.index("--tmpfs") + 1] == "/tmp:rw,size=512m,mode=1777"
    assert "--user" in argv and argv[argv.index("--user") + 1] == "10001:10001"

    mounts = [i for i, part in enumerate(argv) if part == "--mount"]
    assert len(mounts) == 1
    mount = argv[mounts[0] + 1]
    assert mount == "type=volume,dst=/workspace"

    assert argv[-3:] == [sb.BASE_IMAGE, "sleep", "infinity"]
    assert "--name" in argv and argv[argv.index("--name") + 1] == "sbx-1"
    assert argv[argv.index("--workdir") + 1] == "/workspace"

    # The seal: no socket, no bind mount, no -v, and exactly two environment
    # entries — HOME, and the bytecode switch, which is what keeps a Worker
    # from being refused for running the Acceptance Command.
    assert not any("docker.sock" in part for part in argv)
    assert "-v" not in argv
    envs = [argv[i + 1] for i, part in enumerate(argv) if part == "-e"]
    assert envs == ["HOME=/tmp/home", "PYTHONDONTWRITEBYTECODE=1",
                    "PYTEST_ADDOPTS=-p no:cacheprovider"]
    assert not any(_credential_looking(part) for part in argv)

    labels = [(argv[i + 1]) for i, part in enumerate(argv) if part == "--label"]
    assert "tomsquad.role=worker" in labels
    assert "tomsquad.task=7" in labels


def _credential_looking(value: str) -> bool:
    return bool(re.search(r"(?i)(token|password|passwd|secret|api[_-]?key)\s*[:=]", value))


# --- copy_in: the tar we hand the container -----------------------------------


def test_copy_in_tar_owned_by_worker_and_skips_git(tmp_path):
    src = tmp_path / "tree"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "config").write_text("secret")
    (src / "BRIEFING.md").write_text("hello")
    (src / "sub").mkdir()
    (src / "sub" / "a.py").write_text("print(1)\n")

    tar_path = tmp_path / "in.tar"
    sb._build_tar(src, tar_path)

    import tarfile

    with tarfile.open(tar_path) as tf:
        members = {m.name: m for m in tf}
    # The tree IS the workspace: the Scheduler exports a Task's commit to a
    # temp directory, copies it in, and the Worker's briefing calls that
    # directory /workspace — so the temp name must not survive.
    assert any(name == "BRIEFING.md" for name in members)
    assert any(name == "sub/a.py" for name in members)
    assert not any(name.startswith("tree/") for name in members)
    assert not any(".git" in name for name in members)
    for member in members.values():
        assert member.uid == 10001 and member.gid == 10001


# --- a copy preserves the executable bit and nothing else ----------------

def _tar_entries(tar_path: Path) -> dict:
    with tarfile.open(tar_path) as tf:
        return {member.name: member for member in tf}


def test_build_tar_normalizes_only_the_execute_bit(tmp_path):
    """An executable arrives 0755 and everything else 0644.

    The old `_build_tar` wrote every file entry 0644, so a tracked script Git
    marks executable reached the Sandbox non-executable: a clean `./run.sh`
    Acceptance Command failed with a permission error, and a no-op Worker's
    copy-back read as a mode change.
    """
    src = tmp_path / "tree"
    (src / "scripts").mkdir(parents=True)
    script = src / "scripts" / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    script.chmod(0o755)
    plain = src / "README.md"
    plain.write_text("hello\n", encoding="utf-8")
    plain.chmod(0o644)

    tar_path = tmp_path / "in.tar"
    sb._build_tar(src, tar_path)
    members = _tar_entries(tar_path)

    assert members["scripts/run.sh"].mode == 0o755
    assert members["README.md"].mode == 0o644
    assert members["scripts"].mode == 0o755
    assert members["scripts"].isdir()


def test_build_tar_strips_every_privilege_bit_but_execute(tmp_path):
    """A 04755 source arrives 0755; no setuid, setgid or sticky crosses.

    The mode is built from `st_mode & 0o111` alone, so the privilege bits have
    nowhere to enter the archive — a Worker cannot request one, and a hostile
    checkout cannot carry one into the Sandbox.
    """
    src = tmp_path / "tree"
    src.mkdir()
    script = src / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o4755)
    sticky = src / "tmp-dir"
    sticky.mkdir()
    sticky.chmod(0o1777)

    tar_path = tmp_path / "in.tar"
    sb._build_tar(src, tar_path)
    members = _tar_entries(tar_path)

    assert members["run.sh"].mode == 0o755
    assert not members["run.sh"].mode & 0o7000
    assert not members["run.sh"].mode & 0o022, "group and other write are not copied"
    assert members["tmp-dir"].mode == 0o755
    assert not members["tmp-dir"].mode & 0o7000


def test_build_tar_normalizes_a_single_file(tmp_path):
    """The single-file branch (`copy_in` of one file) is normalized too."""
    src = tmp_path / "run.sh"
    src.write_text("#!/bin/sh\n", encoding="utf-8")
    src.chmod(0o755)

    tar_path = tmp_path / "in.tar"
    sb._build_tar(src, tar_path)
    members = _tar_entries(tar_path)

    assert members["run.sh"].mode == 0o755


# --- copy_out: hostile data is refused ----------------------------------------


def _tar_bytes(members) -> bytes:
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        for info, data in members:
            if isinstance(info, str):
                ti = tarfile.TarInfo(info)
                payload = data or b""
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            else:
                tf.addfile(info, data if isinstance(data, io.BytesIO) else None)
    return buffer.getvalue()


def _member(name: str, data: bytes = b"") -> tuple[str, bytes]:
    return name, data


def test_copy_out_rejects_symlink(tmp_path):
    import tarfile

    ti = tarfile.TarInfo("workspace/link")
    ti.type = tarfile.SYMTYPE
    ti.linkname = "/etc/passwd"
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes([(ti, None)]), tmp_path / "out")


def test_copy_out_rejects_hardlink(tmp_path):
    import tarfile

    ti = tarfile.TarInfo("workspace/hard")
    ti.type = tarfile.LNKTYPE
    ti.linkname = "workspace/a.txt"
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes([(ti, None)]), tmp_path / "out")


def test_copy_out_rejects_fifo(tmp_path):
    import tarfile

    ti = tarfile.TarInfo("workspace/pipe")
    ti.type = tarfile.FIFOTYPE
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes([(ti, None)]), tmp_path / "out")


def test_copy_out_rejects_escaping_path(tmp_path):
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes([_member("workspace/../x", b"no")]), tmp_path / "out")
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes([_member("workspace//etc/x", b"no")]), tmp_path / "out")


def test_copy_out_rejects_oversized_file_and_total(tmp_path):
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(
            _tar_bytes([_member("workspace/big", b"x" * 101)]),
            tmp_path / "out1",
            max_file_bytes=100,
        )
    members = [_member("workspace/one", b"a" * 60), _member("workspace/two", b"b" * 60)]
    with pytest.raises(sb.UnsafeOutput):
        sb._extract_tar(_tar_bytes(members), tmp_path / "out2", max_total_bytes=100)


def test_copy_out_extracts_without_top_directory(tmp_path):
    members = [_member("workspace/a.txt", b"one"), _member("workspace/sub/b.txt", b"two")]
    dest = tmp_path / "out"
    sb._extract_tar(_tar_bytes(members), dest)
    assert (dest / "a.txt").read_bytes() == b"one"
    assert (dest / "sub" / "b.txt").read_bytes() == b"two"


# --- a command's output is captured under a bound -----------------------


#: How much one fake read hands back. Small, so a burst is made of many reads,
#: the way a real pipe delivers them.
_FAKE_CHUNK = 4096


class _FakeStream:
    """The reader's end of one of the command's pipes.

    ``read`` hands back the next scripted chunk and then EOF, exactly as a pipe
    does when the command is quiet. ``endless=True`` keeps producing until the
    process is killed: the "no end in sight" a noisy command writes into it.
    """

    def __init__(self, chunks=(), *, endless=False):
        self._chunks = list(chunks)
        self._endless = endless
        self.closed = False
        self.killed = False
        self.bytes = 0

    def read(self, size=-1):
        if self.closed or self.killed:
            return b""
        if self._chunks:
            chunk = self._chunks.pop(0)
        elif self._endless:
            chunk = b"x" * _FAKE_CHUNK
        else:
            return b""
        self.bytes += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class _FakeProc:
    """The process `Sandbox.exec` talks to: its pipes, its exit and its kill.

    ``kill_after`` is the byte count the two streams reach before the command is
    killed — the fake stands in for the ``timeout -s KILL`` the real command
    carries, so a test needs to wait for no real seconds.
    """

    def __init__(self, stdout, stderr, *, exit_code=0, kill_after=None):
        self.stdout = stdout
        self.stderr = stderr
        self.stdin = None
        self.returncode = exit_code
        self.waits = 0
        self.killed = False
        self._kill_after = kill_after

    def wait(self, timeout=None):
        self.waits += 1
        if self._kill_after is not None and not self.killed:
            deadline = time.monotonic() + 10
            while self.stdout.bytes + self.stderr.bytes < self._kill_after:
                if time.monotonic() > deadline:
                    break
                time.sleep(0.001)
            if not self.killed:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = 137
        for stream in (self.stdout, self.stderr):
            stream.killed = True


def _fake_docker_process(monkeypatch, proc):
    """Make `Sandbox.exec` talk to `proc` with no docker daemon involved.

    ``subprocess.run`` is refused rather than faked: the defect under test
    is that the whole output was captured *before* it was truncated, so a test
    that let `run` through could not see the capture grow.
    """

    def refuse_run(*_args, **_kwargs):
        raise AssertionError(
            "Sandbox.exec asked subprocess.run to capture the whole output; the "
            "pipes must be drained as they arrive, at most the cap retained")

    monkeypatch.setattr(sb, "subprocess", types.SimpleNamespace(
        PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
        Popen=lambda *_args, **_kwargs: proc, run=refuse_run,
    ))
    return proc


def _record_blobs(monkeypatch):
    """Record every `emit_blob` call as ``(kind, name, content)``."""
    calls = []
    monkeypatch.setattr(
        debuglog, "emit_blob",
        lambda component, kind, name, content, **fields: calls.append((kind, name, content)))
    return calls


def test_the_output_cap_is_the_documented_constant():
    """The cap is a named module constant, and it is the present 64 KiB."""
    assert sb.MAX_OUTPUT_BYTES == 64 * 1024


def test_exec_bounds_an_endless_burst_and_cleans_up(monkeypatch):
    """Whatever a command writes, the host buffer stops at the cap.

    The old `exec` asked `subprocess.run` for `capture_output=True`, so the
    fake process could never be reached: it was the pytest assertion that
    `subprocess.run` was not called for the whole output.
    """
    cap = sb.MAX_OUTPUT_BYTES
    out = _FakeStream(endless=True)
    err = _FakeStream(endless=True)
    proc = _FakeProc(out, err, kill_after=2000 * _FAKE_CHUNK)  # ~8 MiB, far past the cap
    _fake_docker_process(monkeypatch, proc)

    tracemalloc.start()
    try:
        result = sb.Sandbox("fake").exec("noisy", timeout=1)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    produced = out.bytes + err.bytes
    assert produced > cap, "the burst must exceed the cap for this to mean anything"
    assert len(result.output) == cap          # it filled, and it stopped there
    assert result.truncated is True
    assert result.timed_out is True           # the fake only stops when it is killed
    assert proc.waits >= 2                    # waited for, then reaped after the kill
    assert out.closed and err.closed
    assert peak < produced // 2, f"held {peak} bytes of a {produced}-byte burst"


def test_exec_keeps_output_written_exactly_at_the_cap(monkeypatch):
    """A command that writes the cap and no more is not truncated."""
    cap = sb.MAX_OUTPUT_BYTES
    out = _FakeStream([b"y" * cap])
    err = _FakeStream()
    proc = _FakeProc(out, err)
    _fake_docker_process(monkeypatch, proc)

    result = sb.Sandbox("fake").exec("quiet", timeout=5)

    assert result.exit_code == 0
    assert result.truncated is False
    assert result.output == "y" * cap
    assert out.closed and err.closed


def test_exec_sends_the_bytes_past_the_cap_to_the_sink(monkeypatch):
    """The cap bounds the host buffer, not the evidence.

    The model sees the first cap bytes; every byte past it, including the last,
    still reaches the debug sink as a blob — asserted on the emit call, not on
    a file, because the sink's own cap is the only cap on the evidence.
    """
    cap = sb.MAX_OUTPUT_BYTES
    beyond = b"z" * 1234
    out = _FakeStream([b"y" * cap, beyond])
    err = _FakeStream()
    proc = _FakeProc(out, err)
    _fake_docker_process(monkeypatch, proc)
    monkeypatch.setenv("AGENTCTL_DEBUG", "1")  # the sink's blob path is on
    calls = _record_blobs(monkeypatch)

    result = sb.Sandbox("fake").exec("noisy", timeout=5)

    assert result.truncated is True
    assert result.output == "y" * cap
    assert any(beyond in content for _kind, _name, content in calls), \
        "the bytes past the cap must still reach the sink as a blob"


def test_exec_ignores_a_broken_stdin_pipe(monkeypatch):
    """A command that never reads its stdin must not raise out of `exec`.

    The guarded `write_file` exits before it reads stdin, so the
    pipe is already closed when the builder writes — the old
    `subprocess.run(input=...)` ignored that, and the drained version must too,
    or a legitimate refusal would reach the model as a tool crash.
    """

    class _BrokenStdin:
        def write(self, _data):
            raise BrokenPipeError("closed")

        def close(self):
            raise BrokenPipeError("closed")

    out = _FakeStream([b"refused\n"])
    proc = _FakeProc(out, _FakeStream(), exit_code=3)
    proc.stdin = _BrokenStdin()
    _fake_docker_process(monkeypatch, proc)

    result = sb.Sandbox("fake").exec("guarded", timeout=5, stdin=b"content")

    assert result.exit_code == 3
    assert result.output == "refused\n"


# --- a program the Sandbox did not have ---------------------------------------
#
# A command the shell cannot find ends with exit code 127, and the shell itself
# names the program in its message. That name is a fact of the Sandbox, read
# from what the shell wrote and never from the command a model sent; it is
# still output of a Sandbox, so only what a program name can be is kept, and
# the record is bounded.


def test_the_missing_program_names_are_read_from_each_shell_s_own_message():
    # dash, the Worker image's /bin/sh, and the shell every `run` call uses
    assert sb.missing_programs("sh: 1: rg: not found\n") == ["rg"]
    # bash, as `bash -c` and as a POSIX `sh`, and busybox's ash
    assert sb.missing_programs("bash: line 1: jq: command not found\n") == ["jq"]
    assert sb.missing_programs("bash: jq: command not found") == ["jq"]
    assert sb.missing_programs("sh: line 3: yq: command not found\n") == ["yq"]
    assert sb.missing_programs("sh: shellcheck: not found\r\n") == ["shellcheck"]
    assert sb.missing_programs("/bin/sh: 1: g++-14: not found") == ["g++-14"]
    # several programs, in the order the shell named them, each once
    assert sb.missing_programs(
        "collecting\nsh: 1: rg: not found\nsh: 1: fd: not found\n"
        "sh: 2: rg: not found\n") == ["rg", "fd"]


def test_only_a_shell_s_message_naming_a_program_is_taken():
    for output in (
        "sh: 1: ./build.sh: not found",           # a path in the Workspace, not a program
        "sh: 1: /usr/local/bin/tool: not found",  # a path again
        "make: rg: not found",                    # not a shell's own message
        "error: thing: not found",
        "please install rg: not found",           # a sentence
        "sh: 1: r$g: not found",                  # not a program name
        "sh: 1: " + "x" * 65 + ": not found",     # longer than a name can be
        "rg: not found",
        "sh: 1: rg: not found here",
        "",
    ):
        assert sb.missing_programs(output) == [], output


def test_the_names_one_output_yields_are_bounded():
    output = "".join(f"sh: 1: tool{index}: not found\n" for index in range(40))
    found = sb.missing_programs(output)
    assert found == [f"tool{index}" for index in range(sb.MAX_MISSING_PROGRAMS)]
    assert len(max(found, key=len)) <= sb.PROGRAM_NAME_CHARS


def test_exec_records_a_missing_program_on_its_sandbox_only_at_exit_127(monkeypatch):
    box = sb.Sandbox("fake")
    assert box.missing_programs == []

    # The same words with any other exit code are output, not the shell's verdict.
    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream([b"sh: 1: rg: not found\n"]), _FakeStream(), exit_code=1))
    box.exec("grep -r x .; echo 'sh: 1: rg: not found'; exit 1", timeout=5)
    assert box.missing_programs == []

    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream(), _FakeStream([b"sh: 1: rg: not found\n"]), exit_code=127))
    result = box.exec("rg needle", timeout=5)
    assert result.exit_code == 127
    assert box.missing_programs == ["rg"]

    # A second command of the same attempt adds what is new, and nothing twice.
    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream(), _FakeStream([b"sh: 1: jq: not found\nsh: 1: rg: not found\n"]),
        exit_code=127))
    box.exec("jq . x.json || rg needle", timeout=5)
    assert box.missing_programs == ["rg", "jq"]


def test_a_missing_program_is_emitted_at_exit_127_with_its_names_and_only_then(
        monkeypatch):
    emitted = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda component, kind, **fields: emitted.append(
                            (component, kind, fields)))
    box = sb.Sandbox("fake", labels=LABELS)

    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream(), _FakeStream([b"sh: 1: rg: not found\n"]), exit_code=2))
    box.exec("rg needle", timeout=5)
    assert [kind for _c, kind, _f in emitted if kind == "sandbox.missing_program"] == []

    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream(), _FakeStream([b"sh: 1: rg: not found\nsh: 1: jq: not found\n"]),
        exit_code=127))
    box.exec("rg needle; jq .", timeout=5)
    missing = [(component, fields) for component, kind, fields in emitted
               if kind == "sandbox.missing_program"]
    assert missing == [("sandbox", {"task": 7, "epoch": 2, "programs": ["rg", "jq"]})]

    # Nothing new at the next 127: no second event.
    _fake_docker_process(monkeypatch, _FakeProc(
        _FakeStream(), _FakeStream([b"sh: 1: rg: not found\n"]), exit_code=127))
    box.exec("rg needle", timeout=5)
    assert len([kind for _c, kind, _f in emitted
                if kind == "sandbox.missing_program"]) == 1


def test_one_sandbox_records_at_most_the_bound(monkeypatch):
    box = sb.Sandbox("fake")
    for index in range(3):
        burst = "".join(f"sh: 1: p{index}x{n}: not found\n"
                        for n in range(sb.MAX_MISSING_PROGRAMS))
        _fake_docker_process(monkeypatch, _FakeProc(
            _FakeStream(), _FakeStream([burst.encode()]), exit_code=127))
        box.exec("many", timeout=5)
    assert len(box.missing_programs) == sb.MAX_MISSING_PROGRAMS
    assert box.missing_programs[0] == "p0x0"


# --- a report read is bounded, and never follows a hostile path ----------


def test_the_read_deadline_is_the_documented_constant():
    """The read's bound is a named module constant, with a sane default."""
    assert sb.READ_DEADLINE == 30


class _SilentStream:
    """A pipe whose reader never gets a byte and never gets an end.

    This is the shape of the defect: a path that answers nothing at all — a FIFO
    with no writer — leaves `read()` waiting for ever, so a read with no deadline
    has no way back.
    """

    def __init__(self):
        self.closed = False

    def read(self, size=-1):
        while not self.closed:
            time.sleep(0.005)
        return b""

    def close(self):
        self.closed = True


class _SilentProc:
    """The `docker exec` reader that never answers, and what happened to it."""

    def __init__(self):
        self.stdout = _SilentStream()
        self.stderr = _SilentStream()
        self.stdin = None
        self.returncode = None
        self.killed = False
        self.waits = 0

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stdout.close()
        self.stderr.close()

    def wait(self, timeout=None):
        self.waits += 1
        return self.returncode


def test_read_file_kills_and_reaps_a_reader_that_never_answers(monkeypatch):
    """The host-side deadline ends the read, and the reader is reaped.

    The type check refuses a FIFO before anything is opened; this is the backstop
    for the path that stops answering after it — swapped between the stat and the
    open, or a daemon that goes quiet. Without it the read blocks for ever and
    the gate never reaches its cleanup, its retries or its Failure Report.
    """
    proc = _SilentProc()
    monkeypatch.setattr(sb, "subprocess", types.SimpleNamespace(
        PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
        Popen=lambda *_args, **_kwargs: proc,
    ))

    started = time.monotonic()
    with pytest.raises(sb.UnsafeOutput) as caught:
        sb.Sandbox("fake").read_file("/tmp/tomsquad/junit.xml", deadline=0.5)
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"the deadline must end the read, took {elapsed:.1f}s"
    assert "junit.xml" in str(caught.value)
    assert "deadline" in str(caught.value)
    assert proc.killed, "the reader must be killed, not abandoned"
    assert proc.waits >= 1, "and reaped"
    assert proc.stdout.closed and proc.stderr.closed


def test_read_file_refuses_a_hostile_path_before_it_opens_anything(monkeypatch):
    """The refusal is decided in the Sandbox, from the path's own type.

    The command `read_file` runs is asserted, not faked: it stats the path with
    `test` — which never opens it, so a FIFO cannot make it wait — and refuses a
    symlink rather than following it, before `cat` is ever reached.
    """
    proc = _SilentProc()
    argv: dict = {}

    def popen(args, **_kwargs):
        argv["args"] = list(args)
        return proc

    monkeypatch.setattr(sb, "subprocess", types.SimpleNamespace(
        PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired, Popen=popen,
    ))

    with pytest.raises(sb.UnsafeOutput):
        sb.Sandbox("fake").read_file("/tmp/tomsquad/junit.xml", deadline=0.2)

    command = argv["args"]
    script = command[command.index("-c") + 1]
    assert "-L" in script and "-f" in script and "cat" in script
    assert script.index("-L") < script.index("cat"), "a symlink is refused before the read"
    assert command[command.index("-u") + 1] == "10001"
    assert "/tmp/tomsquad/junit.xml" in command, "the path travels as a parameter"


# --- the Worker base image -----------------------------------------------------


def test_worker_base_image_names_the_toolchain():
    dockerfile = (REPO / "docker" / "worker" / "Dockerfile.base").read_text(encoding="utf-8")
    for needle in ("python", "node", "git", "pytest", "build-essential", "10001"):
        assert needle in dockerfile, f"the base image must mention {needle}"
    assert "agentctl" not in dockerfile
    assert "planner_panel" not in dockerfile


# --- the project overlay image ----------------------
#
# ``image_for`` already decides a project's tag — the base, or the overlay's
# content address — but nothing built the overlay, so a project whose
# dependencies are not in the base image could not run at all (a
# Sandbox has no network and installs nothing). These are the pure tests: the
# context the loader defines, the tag the build gets, and the refusal.

OVERLAYS = REPO / "docker" / "worker" / "overlays"
#: The one overlay the repository ships: the worked example, exactly the path the
#: example case's manifest names. The cases' own overlays (click, pluggy,
#: sketchpad) left with their projects.
CASE_OVERLAYS = {"example": OVERLAYS / "example.Dockerfile"}
CASE_REQUIREMENTS = {"example": OVERLAYS / "example" / "requirements.txt"}


def test_overlay_context_is_the_directory_the_dockerfile_lives_in():
    overlay = CASE_OVERLAYS["example"]
    assert sb.overlay_context(overlay) == overlay.parent.resolve()


def test_overlay_context_refuses_a_dockerfile_outside_the_repository(tmp_path):
    """A path that resolves out of the repository is refused by name."""
    outside = tmp_path / "escape.Dockerfile"
    outside.write_text(f"FROM {sb.BASE_IMAGE}\n", encoding="utf-8")

    with pytest.raises(sb.SandboxError) as caught:
        sb.overlay_context(outside)

    assert str(outside) in str(caught.value)
    assert "repository" in str(caught.value)


def test_overlay_context_accepts_a_repository_relative_path():
    """The manifests name a repository-relative path; a relative one resolves."""
    assert sb.overlay_context("docker/worker/overlays/example.Dockerfile") \
        == (REPO / "docker" / "worker" / "overlays").resolve()


def test_ensure_project_image_returns_the_base_without_building_anything(monkeypatch):
    """A project with no overlay is the base image: only the base is ensured."""
    built = []
    monkeypatch.setattr(sb, "ensure_image", lambda *a, **k: built.append(a))

    assert sb.ensure_project_image({"slug": "demo", "worker_image": None}) == sb.BASE_IMAGE
    # The base is ensured first, so an overlay's `FROM` names a tag that exists.
    assert built == [(sb.BASE_IMAGE, sb.BASE_DOCKERFILE, sb.BASE_CONTEXT)]


def test_ensure_project_image_builds_image_fors_content_address(monkeypatch):
    """The tag is ``image_for``'s, and the context is ``overlay_context``'s."""
    calls = []
    monkeypatch.setattr(sb, "ensure_image",
                        lambda tag, dockerfile, context: calls.append((tag, dockerfile, context)))
    project = {"slug": "click", "worker_image": str(CASE_OVERLAYS["example"])}

    tag = sb.ensure_project_image(project)

    assert tag == sb.image_for(project)
    assert tag.startswith("tomsquad-worker-click:")
    # The base is ensured before the overlay is built over it.
    assert calls == [(sb.BASE_IMAGE, sb.BASE_DOCKERFILE, sb.BASE_CONTEXT),
                     (tag, CASE_OVERLAYS["example"], CASE_OVERLAYS["example"].parent.resolve())]


def test_ensure_project_image_takes_a_project_row_too(monkeypatch):
    """``project_or_row``: a ``builder.Project`` row works the same way."""
    calls = []
    monkeypatch.setattr(sb, "ensure_image", lambda *a: calls.append(a))
    row = types.SimpleNamespace(slug="click", worker_image=str(CASE_OVERLAYS["example"]))

    assert sb.ensure_project_image(row) == sb.image_for(
        {"slug": "click", "worker_image": str(CASE_OVERLAYS["example"])})
    # One base ensure, then one overlay build.
    expected = sb.image_for(
        {"slug": "click", "worker_image": str(CASE_OVERLAYS["example"])})
    assert [call[0] for call in calls] == [sb.BASE_IMAGE, expected]


def test_an_unchanged_overlay_is_not_rebuilt(monkeypatch, tmp_path):
    """``ensure_image`` asks the daemon first: an image it already has is kept."""
    calls = []

    class Proc:
        returncode = 0
        stderr = b""

    monkeypatch.setattr(sb.subprocess, "run", lambda argv, **kwargs: calls.append(argv) or Proc())
    overlay = tmp_path / "x.Dockerfile"
    overlay.write_text(f"FROM {sb.BASE_IMAGE}\n", encoding="utf-8")

    sb.ensure_image(f"tomsquad-worker-x:{'0' * 12}", overlay, overlay.parent)

    assert calls and calls[0][:3] == ["docker", "image", "inspect"]
    assert not any(argv[:2] == ["docker", "build"] for argv in calls)


def test_every_case_overlay_starts_from_the_base_image():
    """``image_for`` refuses anything else, so the first line is pinned here."""
    for case, path in CASE_OVERLAYS.items():
        assert path.is_file(), f"{case}: no overlay at {path}"
        text = path.read_text(encoding="utf-8")
        first = next(line.strip() for line in text.splitlines()
                     if line.strip() and not line.strip().startswith("#"))
        assert first == f"FROM {sb.BASE_IMAGE}", f"{case}: {first!r}"
        # And the tag it derives is a content address, so a changed overlay is a
        # different image and an unchanged one is the same image.
        tag = sb.image_for({"slug": case, "worker_image": str(path)})
        assert tag.startswith(f"tomsquad-worker-{case}:")
        # The overlay's identity is `images.overlay_address`'s, so it is the
        # same length as every other address this deployment computes.
        assert len(tag.rsplit(":", 1)[1]) == 16


def test_every_case_overlay_pins_its_requirements_by_equality():
    for case, path in CASE_REQUIREMENTS.items():
        assert path.is_file(), f"{case}: no requirements at {path}"
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            assert "==" in line, f"{case}: {line!r} is not pinned by =="


def test_the_example_manifest_names_the_overlay_the_repository_ships():
    """The manifest owns the path: the example case names the example overlay,
    so the template a person copies points at a file that exists."""
    import yaml

    manifest = yaml.safe_load(
        (REPO / "config" / "cases" / "_example.yaml").read_text(encoding="utf-8"))
    assert manifest["overlay"] == \
        CASE_OVERLAYS["example"].relative_to(REPO).as_posix()


# --- against a real daemon -----------------------------------------------------


@pytest.fixture
def sandbox():
    sb.ensure_base_image()
    name = f"sbx-test-{uuid.uuid4().hex[:12]}"
    box = sb.Sandbox.create(sb.BASE_IMAGE, name=name, labels=LABELS)
    try:
        yield box
    finally:
        box.destroy()


@requires_docker
def test_docker_copy_in_and_cat_back(sandbox, tmp_path):
    src = tmp_path / "note.txt"
    src.write_text("sealed bytes")
    sandbox.copy_in(src)
    result = sandbox.exec("cat note.txt", timeout=30)
    assert result.exit_code == 0
    assert result.output.strip() == "sealed bytes"
    assert result.truncated is False and result.timed_out is False


@requires_docker
def test_docker_runs_as_worker_uid(sandbox):
    result = sandbox.exec("id -u", timeout=10)
    assert result.exit_code == 0 and result.output.strip() == "10001"


@requires_docker
def test_docker_has_no_network(sandbox):
    result = sandbox.exec(
        "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)\"",
        timeout=20,
    )
    assert result.exit_code != 0


@requires_docker
def test_docker_cannot_write_outside_workspace(sandbox):
    assert sandbox.exec("touch /nope", timeout=10).exit_code != 0
    assert sandbox.exec("touch /tmp/fine && echo ok", timeout=10).exit_code == 0


@requires_docker
def test_docker_writes_no_bytecode(sandbox):
    """The artifact the path gate refused is never created.

    Task 73 lost two model attempts to `paths: ...__pycache__...pyc`, because
    the Acceptance Command's own `pytest` imported a module in this Sandbox and
    the interpreter cached it. The environment now sets
    ``PYTHONDONTWRITEBYTECODE``, so nothing is written and the gate never sees a
    path no plan named.
    """
    assert sandbox.exec(
        "python3 -c \"import sys; print(sys.dont_write_bytecode)\"", timeout=30
    ).output.strip() == "True"

    written = sandbox.exec(
        "printf 'value = 1\\n' > /workspace/imported.py"
        " && python3 -c \"import imported\""
        " && find /workspace -name __pycache__", timeout=30)
    assert written.exit_code == 0, written.output
    assert written.output.strip() == "", written.output

    # The counter-proof: with the variable taken away the same import does leave
    # the artifact, so the assertion above is about the variable and not about
    # a filesystem that would never have written one anyway.
    without = sandbox.exec(
        "rm -rf /workspace/__pycache__"
        " && env -u PYTHONDONTWRITEBYTECODE python3 -c \"import imported\""
        " && find /workspace -name __pycache__", timeout=30)
    assert without.exit_code == 0, without.output
    assert "__pycache__" in without.output, without.output


@requires_docker
def test_docker_a_program_the_image_lacks_is_recorded_by_name(sandbox):
    """Against the real Worker image: its shell's own message, read back."""
    result = sandbox.exec("tomsquad-no-such-program --version", timeout=10)
    assert result.exit_code == 127, result.output
    assert sandbox.missing_programs == ["tomsquad-no-such-program"], result.output
    assert sandbox.exec("true", timeout=10).exit_code == 0
    assert sandbox.missing_programs == ["tomsquad-no-such-program"]


@requires_docker
def test_docker_exec_timeout_kills(sandbox):
    result = sandbox.exec("sleep 60", timeout=2)
    assert result.timed_out is True
    assert result.exit_code == 137


@requires_docker
def test_docker_exec_bounds_a_noisy_command(sandbox):
    """Against a real daemon: far more output than the cap, and the call
    still returns promptly with a bounded result and a healthy container.

    The unit tests above prove the bound with a fake process; here the command
    really writes 4 MiB into the pipe the builder is draining.
    """
    started = time.monotonic()
    result = sandbox.exec(
        "python3 -c \"import sys; sys.stdout.write('n' * (4 * 1024 * 1024))\"",
        timeout=60,
    )
    elapsed = time.monotonic() - started

    assert result.exit_code == 0, result.output
    assert result.timed_out is False         # the cap never costs the command its life
    assert len(result.output) == sb.MAX_OUTPUT_BYTES
    assert result.truncated is True
    assert elapsed < 30, f"a bounded capture must return promptly, took {elapsed:.1f}s"
    # The container is untouched: it is still there and still answers.
    assert sandbox.exec("printf alive", timeout=10).output.strip() == "alive"


@requires_docker
def test_docker_copy_out_returns_the_file(sandbox, tmp_path):
    sandbox.exec("printf 'from the sandbox' > produced.txt", timeout=10)
    dest = tmp_path / "out"
    sandbox.copy_out(dest)
    assert (dest / "produced.txt").read_text() == "from the sandbox"


@requires_docker
def test_docker_copy_in_a_directory_lands_at_the_workspace_root(sandbox, tmp_path):
    """A tree copied in IS the workspace, not a directory inside it.

    The Scheduler exports a Task's commit to a temp directory and copies it
    in, and the Worker's briefing calls that directory `/workspace` — so the
    top-level name must not survive the copy.
    """
    tree = tmp_path / "export-9f3a"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "b.py").write_text("x = 1\n", encoding="utf-8")
    (tree / "a.py").write_text("y = 2\n", encoding="utf-8")
    sandbox.copy_in(tree)
    listed = sandbox.exec("find /workspace -mindepth 1 -maxdepth 2", timeout=30)
    assert listed.exit_code == 0
    assert "/workspace/a.py" in listed.output
    assert "/workspace/sub/b.py" in listed.output
    assert "export-9f3a" not in listed.output


@requires_docker
def test_docker_copy_in_keeps_the_execute_bit(sandbox, tmp_path):
    """Against a real daemon: the executable bit is what really arrives.

    The tar's mode is a claim until `docker cp -a` has landed it and the Worker
    runs it: `/workspace/run.sh` must be executable and must run, and a plain
    file must not be.
    """
    tree = tmp_path / "tree"
    tree.mkdir()
    script = tree / "run.sh"
    script.write_text("#!/bin/sh\necho ran\n", encoding="utf-8")
    script.chmod(0o755)
    plain = tree / "plain.txt"
    plain.write_text("x\n", encoding="utf-8")
    plain.chmod(0o644)

    sandbox.copy_in(tree)

    assert sandbox.exec("test -x /workspace/run.sh", timeout=10).exit_code == 0
    assert sandbox.exec("/workspace/run.sh", timeout=10).output.strip() == "ran"
    assert sandbox.exec("test -x /workspace/plain.txt", timeout=10).exit_code != 0


@requires_docker
def test_docker_read_file_returns_bytes_and_none(sandbox):
    """`docker cp` cannot read /tmp, so the JUnit report is read directly."""
    sandbox.exec("printf 'report' > /tmp/tomsquad-junit.xml", timeout=10)
    assert sandbox.read_file("/tmp/tomsquad-junit.xml") == b"report"
    assert sandbox.read_file("/tmp/absent.xml") is None
    with pytest.raises(sb.UnsafeOutput):
        sandbox.read_file("/tmp/tomsquad-junit.xml", max_bytes=3)


# --- read_file trusts nothing about the path a Worker wrote -------------


def _answers_within(seconds, call):
    """Run `call`, or fail after `seconds` instead of hanging.

    The defect guarded against is an unbounded block, so a test that simply called
    `read_file` on a FIFO would hang the suite rather than fail it — and a hang
    is not an assertion. This turns it into the failure it is.
    """
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = call()
        except BaseException as error:  # noqa: BLE001 — re-raised for the caller
            box["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"it did not answer within {seconds}s"
    if "error" in box:
        raise box["error"]
    return box["value"]


@requires_docker
def test_docker_read_file_refuses_a_fifo_without_waiting(sandbox):
    """A FIFO where the report belongs is refused before a byte exists.

    `cat` on a FIFO waits for a writer for ever, so a read with no deadline never
    returns and the gate never reaches its cleanup, its retries or its Failure
    Report. The refusal names the path and the type, and it is
    immediate — a bound far under the deadline proves the path was stat'ed and
    refused, not waited out.
    """
    made = sandbox.exec("mkdir -p /tmp/tomsquad && mkfifo /tmp/tomsquad/junit.xml", timeout=10)
    assert made.exit_code == 0, made.output   # the path really is a FIFO

    started = time.monotonic()
    with pytest.raises(sb.UnsafeOutput) as caught:
        _answers_within(5, lambda: sandbox.read_file("/tmp/tomsquad/junit.xml"))
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"a FIFO must be refused at once, took {elapsed:.1f}s"
    assert "junit.xml" in str(caught.value)
    assert "fifo" in str(caught.value)
    assert sandbox.exec("printf alive", timeout=10).output.strip() == "alive"


@requires_docker
def test_docker_read_file_never_follows_a_symlink(sandbox):
    """A symlink is refused, not followed — even to a regular file.

    The target really is a readable report, so a read that returned its bytes
    would be a read that followed the link.
    """
    made = sandbox.exec("mkdir -p /tmp/tomsquad && printf 'report' > /tmp/real.xml"
                        " && ln -sf /tmp/real.xml /tmp/tomsquad/junit.xml", timeout=10)
    assert made.exit_code == 0, made.output   # the path really is a symlink to a report

    with pytest.raises(sb.UnsafeOutput) as caught:
        _answers_within(5, lambda: sandbox.read_file("/tmp/tomsquad/junit.xml"))

    assert "symlink" in str(caught.value)
    assert "junit.xml" in str(caught.value)


@requires_docker
def test_docker_read_file_refuses_a_directory_and_a_device(sandbox):
    """A directory and a device are refused by name, not read."""
    sandbox.exec("mkdir -p /tmp/tomsquad/junit.xml", timeout=10)
    with pytest.raises(sb.UnsafeOutput) as caught:
        _answers_within(5, lambda: sandbox.read_file("/tmp/tomsquad/junit.xml"))
    assert "directory" in str(caught.value)

    with pytest.raises(sb.UnsafeOutput) as caught:
        _answers_within(5, lambda: sandbox.read_file("/dev/zero"))
    assert "device" in str(caught.value)


@requires_docker
def test_docker_read_file_still_returns_a_regular_files_bytes(sandbox):
    """Nothing changes for the report the Acceptance Command really writes."""
    made = sandbox.exec("mkdir -p /tmp/tomsquad && printf 'report' > /tmp/tomsquad/junit.xml",
                        timeout=10)
    assert made.exit_code == 0, made.output
    assert sandbox.read_file("/tmp/tomsquad/junit.xml", deadline=10) == b"report"
    assert sandbox.read_file("/tmp/absent.xml", deadline=10) is None


@requires_docker
def test_docker_read_file_gives_up_at_the_deadline_and_leaves_the_sandbox_healthy(sandbox):
    """The deadline is the backstop the type check cannot give.

    A path that was a regular file when it was stat'ed and is not when it is
    opened — or a daemon that stops answering — must not hold the gate open. The
    reader is killed and reaped, and the Sandbox is untouched by it.
    """
    sandbox.exec("mkdir -p /tmp/tomsquad && printf 'report' > /tmp/tomsquad/junit.xml",
                 timeout=10)

    started = time.monotonic()
    with pytest.raises(sb.UnsafeOutput) as caught:
        sandbox.read_file("/tmp/tomsquad/junit.xml", deadline=0.001)
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"the deadline must end the read, took {elapsed:.1f}s"
    assert "deadline" in str(caught.value)
    assert sandbox.exec("printf alive", timeout=10).output.strip() == "alive"


@requires_docker
def test_docker_destroy_removes_the_container():
    sb.ensure_base_image()
    name = f"sbx-test-{uuid.uuid4().hex[:12]}"
    box = sb.Sandbox.create(sb.BASE_IMAGE, name=name, labels=LABELS)
    box.destroy()
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
    box.destroy()  # idempotent


@requires_docker
def test_docker_sweep_removes_a_labelled_stray():
    sb.ensure_base_image()
    stray = f"sbx-stray-{uuid.uuid4().hex[:12]}"
    marker = f"sweep-{uuid.uuid4().hex[:12]}"
    argv = sb.create_argv(sb.BASE_IMAGE, stray, dict(LABELS, marker=marker), sb.Limits())
    subprocess.run(argv, check=True, capture_output=True)
    subprocess.run(["docker", "start", stray], check=True)

    assert sb.sweep({"marker": marker}, keep=frozenset({stray})) == 0  # keep protects it
    assert subprocess.run(["docker", "inspect", stray], capture_output=True).returncode == 0
    assert sb.sweep({"marker": marker}) == 1
    assert subprocess.run(["docker", "inspect", stray], capture_output=True).returncode != 0


@requires_docker
def test_docker_a_case_overlay_imports_its_tree_offline(tmp_path):
    """The case's own ``src`` layout is importable, and the
    case's test command's dependency is installed, in a Sandbox that reaches no
    network and installs nothing.

    The tree under test is the project's exported checkout, not a released copy,
    so the code under judgment is the commit the case is frozen at — which is the
    whole point of the overlay. A project without this would leave every case
    unable to import its own package at all.
    """
    for case, module in (("example", "example"),):
        project = {"slug": case, "worker_image": str(CASE_OVERLAYS[case])}
        tag = sb.ensure_project_image(project)

        tree = tmp_path / case
        (tree / "src" / module).mkdir(parents=True)
        (tree / "src" / module / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")

        name = f"sbx-overlay-{uuid.uuid4().hex[:12]}"
        box = sb.Sandbox.create(tag, name=name, labels={**LABELS, "tomsquad.role": "gate"})
        try:
            box.copy_in(tree)
            # The seal: the argv the Sandbox is created with is still networkless.
            argv = sb.create_argv(tag, name, LABELS, sb.Limits())
            assert argv[argv.index("--network") + 1] == "none"
            # The case's test command's dependency is in the image, not fetched.
            # The tree is off the path for this one: pytest itself imports the
            # `pluggy` the tree would shadow, so the two probes stay separate.
            deps = box.exec("PYTHONPATH= python3 -c 'import pytest'", timeout=120)
            assert deps.exit_code == 0, deps.output
            # And the exported tree's own package is what imports, not a copy
            # left in site-packages by the image.
            probe = box.exec(f"python3 -c 'import {module}; print({module}.__file__)'",
                             timeout=120)
            assert probe.exit_code == 0, probe.output
            assert probe.output.strip().startswith(f"/workspace/src/{module}"), probe.output
        finally:
            box.destroy()