"""tests/test_agent_tools.py — a Worker reads before it overwrites.

The first ``write_file`` to a path that already exists in the
Sandbox is refused, unless the same attempt has already read that path with
``read_file``; the refusal is an ordinary tool result that names the path;
creating a new file is never refused. The rule is per attempt and lives in the
builder's memory — one Sandbox is one attempt — and it is not a gate: it
changes no verdict.

The double runs the tool's own command with a real ``sh`` in a temporary
directory, because the guard is a shell test: a Python re-implementation of it
would only test itself.
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog  # noqa: E402
from agentctl.agent import tools  # noqa: E402
from agentctl.agent.tools import execute  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402


class LocalSandbox:
    """A Sandbox double: the tool's command, run by ``sh`` in a temp directory.

    ``/workspace`` is this directory; every command the tools issue is a plain
    shell command, so running it here is what the Sandbox would do. The docker
    plumbing (``timeout``, the uid, the read-only root) is not modelled: none of
    it is what these tests are about.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.calls = []

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        proc = subprocess.run(["sh", "-c", command], cwd=self.root, input=stdin,
                              capture_output=True)
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        return ExecResult(proc.returncode, output, False, False)


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return LocalSandbox(root)


def _write(box, path, content):
    return execute(box, "write_file", {"path": path, "content": content})


def _read(box, path):
    return execute(box, "read_file", {"path": path})


# --- creating a file is never refused ------------------------------------------


def test_creating_a_new_file_is_never_refused(box):
    assert _write(box, "src/new.py", "print(1)\n") == "ok"
    assert (box.root / "src" / "new.py").read_text() == "print(1)\n"


def test_a_second_write_to_a_file_this_attempt_created_is_refused(box):
    """It exists now, and this attempt has not read it."""
    assert _write(box, "src/new.py", "first\n") == "ok"
    assert _write(box, "src/new.py", "second\n") == "refused: read src/new.py before overwriting it"
    assert (box.root / "src" / "new.py").read_text() == "first\n"


# --- reading before overwriting -------------------------------------------------


def test_a_write_to_an_existing_unread_file_is_refused_and_writes_nothing(box):
    (box.root / "src").mkdir()
    (box.root / "src" / "x.py").write_text("original\n")
    assert _write(box, "src/x.py", "replaced\n") == \
        "refused: read src/x.py before overwriting it"
    assert (box.root / "src" / "x.py").read_text() == "original\n"


def test_a_write_after_a_read_succeeds(box):
    (box.root / "src").mkdir()
    (box.root / "src" / "x.py").write_text("original\n")
    assert _read(box, "src/x.py") == "original\n"
    assert _write(box, "src/x.py", "replaced\n") == "ok"
    assert (box.root / "src" / "x.py").read_text() == "replaced\n"


def test_a_read_that_found_nothing_does_not_license_an_overwrite(box):
    """A failed ``cat`` is not a read of a file: the Worker saw no content."""
    assert _read(box, "src/x.py").startswith("exit 1")
    assert _write(box, "src/x.py", "created\n") == "ok"      # a new path
    assert _write(box, "src/x.py", "blind\n") == \
        "refused: read src/x.py before overwriting it"
    assert (box.root / "src" / "x.py").read_text() == "created\n"


# --- the rule is per Sandbox ----------------------------------------------------


def test_the_read_set_is_per_sandbox(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "x.py").write_text("original\n")
    first, second = LocalSandbox(root), LocalSandbox(root)
    assert _read(first, "x.py") == "original\n"
    assert _write(first, "x.py", "replaced\n") == "ok"
    # a second Sandbox — a second attempt — starts with nothing read
    assert _write(second, "x.py", "blind\n") == \
        "refused: read x.py before overwriting it"


# --- instrumentation ------------------------------------------------------------


def test_the_refusal_is_emitted(box, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))

    (box.root / "x.py").write_text("original\n")
    assert _write(box, "x.py", "blind\n").startswith("refused")
    assert ("agent", "agent.write_refused", {"path": "x.py"}) in emitted


def test_an_allowed_write_emits_no_refusal(box, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))

    assert _write(box, "x.py", "new\n") == "ok"
    assert [kind for _c, kind, _f in emitted] == []


# --- The profile gate does not replace the read-before-write rule ------


def test_an_offered_write_file_still_obeys_read_before_write(tmp_path):
    """A profile that offers ``write_file`` gets the tool's own refusal for a
    blind overwrite: the profile gate refuses only what was not offered."""
    from agentctl.agent.loop import run_worker
    from agentctl.agent.model import ModelClient
    from agentctl.config import ModelSettings
    from agentctl.testing.fake_model import FakeModel

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "x.py").write_text("original\n", encoding="utf-8")
    box = LocalSandbox(root)
    prompt = tmp_path / "sys.md"
    prompt.write_text("YOU ARE A WORKER", encoding="utf-8")
    profile = {"name": "test-profile", "stage": "test",
               "system_prompt": str(prompt), "allowed_tools": ["write_file"],
               "max_turns": 4, "timeout": 60}
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return {"content": "",
                    "tool_calls": [{"name": "write_file",
                                    "arguments": {"path": "x.py",
                                                  "content": "blind\n"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return {"content": "done", "tool_calls": [],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        result = run_worker(sandbox=box, briefing="overwrite x.py",
                            profile=profile,
                            client=ModelClient(
                                ModelSettings(base_url=base_url,
                                              model_id="fake-model", api_key=None),
                                timeout=10),
                            correlation={"project": 1, "task": 7, "epoch": 2},
                            deadline_s=30)
    finally:
        fake.stop()

    assert result.stop_reason == "done"
    assert seen[1]["messages"][-1]["content"] == \
        "refused: read x.py before overwriting it"
    assert (root / "x.py").read_text(encoding="utf-8") == "original\n"
