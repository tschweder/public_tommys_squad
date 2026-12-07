"""tests/_support.py — helpers and fixtures shared across the test suite.

One definition each for what used to be copied into many test files. A test
module imports what it uses; an imported fixture behaves exactly as if it
were defined in that module (same scope, autouse still applies), so a module
opts in explicitly and nothing leaks into modules that do not ask for it.

Tier markers (see conftest.py):

- ``requires_docker`` — needs the Docker socket; runs when TOMSQUAD_DOCKER=1.
- ``requires_stack``  — needs the running stack; runs when TOMSQUAD_STACK=1.
- ``requires_e2e``    — the end-to-end tracer; runs when TOMSQUAD_E2E=1.
- ``requires_browser`` — needs a real browser, which only the `browser` service
  has; runs when TOMSQUAD_BROWSER=1.
- ``requires_workflow`` — the live workflow suite, which spends
  money, talks to a real model and creates a Forgejo repository; runs only when
  TOMSQUAD_WORKFLOW=1, and no other tier ever runs it.
- ``requires_public`` — the public-source pass, which spends money
  on a real model and imports a repository into this deployment's own Forgejo;
  runs only when TOMSQUAD_PUBLIC=1, and no other tier ever runs it.

Everything without one of these is the fast tier.
"""

from __future__ import annotations

import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from agentctl import debuglog

REPO = Path(__file__).resolve().parent.parent

# --- tiers ---------------------------------------------------------------------

requires_docker = pytest.mark.docker
requires_stack = pytest.mark.stack
requires_e2e = pytest.mark.e2e
# Not a fourth tier: a browser test is also a stack or e2e test, and
# this marker is the extra switch that keeps it out of the `check` service, where
# no browser exists.
requires_browser = pytest.mark.browser
# The marker is named `live` because the command that runs it says
# `-m live`, and the switch is TOMSQUAD_WORKFLOW because that is what it costs.
# A test marked here spends money: it calls a real model and creates a Forgejo
# repository. Nothing in this repository's gate may run one.
requires_workflow = pytest.mark.live
# The public-source pass measures the software with real
# work: it spends money on a real model, and it imports a foreign repository into
# this deployment's own Forgejo. The switch is TOMSQUAD_PUBLIC, no other tier
# collects the directory, and `--full` never implies it — a gate that runs a slow,
# paid tier by surprise is a gate that stops being trusted. The marker is named
# `public` because that is the command that runs it says `-m public`.
requires_public = pytest.mark.public

# --- HTTP servers in a thread -------------------------------------------------

#: ``serve_forever`` checks for shutdown every ``poll_interval`` seconds; the
#: stdlib default of 0.5 s made every server-backed test wait half a second in
#: teardown. 10 ms keeps the shutdown immediate at negligible CPU cost.
POLL_INTERVAL = 0.01


def start_server(httpd) -> threading.Thread:
    """Serve ``httpd`` in a daemon thread; stop it with ``httpd.shutdown()``."""
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": POLL_INTERVAL}, daemon=True
    )
    thread.start()
    return thread


def _port(panel) -> int:
    return panel.server_address[1]


def _raw_get(port, path, cookie):
    """An HTTP/1.1 GET over a raw socket. The outbound-request test patches
    ``http.client``, so its own request cannot travel through it."""
    request = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
               f"Cookie: {cookie}\r\nConnection: close\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(request)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].split(b" ")[1])
    return status, body


# --- the debug sink -------------------------------------------------------------


@pytest.fixture(autouse=True)
def _release_debug_sink():
    """The builder configures the database sink; release it after each test."""
    yield
    debuglog._reset_state()


@pytest.fixture(autouse=True)
def _reset_sink(monkeypatch):
    """A pristine sink per test: no database configured, no switch cached."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def events(monkeypatch):
    """Recorded emit() calls, and every emitted event in the events table."""
    records = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        original(component, kind, **fields)
        records.append((component, kind, fields))

    monkeypatch.setattr(debuglog, "emit", sink)
    return records


def wait_for_events(conn, kind: str, count: int, timeout: float = 5.0) -> None:
    """Wait until ``events`` holds ``count`` rows of ``kind``, read as the owner.

    The sink writes on its own thread and ``debuglog.flush()`` waits for its
    queue to drain, but a row is visible to another statement only once the
    writer's own transaction has committed. A test that emits and then reads on
    its own connection waits here, so a race reads as a failure naming what was
    waited for rather than as a zero surfacing somewhere far from its cause.
    """
    deadline = time.monotonic() + timeout
    while True:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()
        found = conn.execute("SELECT count(*) FROM events WHERE kind = %s",
                            (kind,)).fetchone()[0]
        conn.commit()
        if found >= count:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"waited for {count} {kind!r} events, found {found}")
        time.sleep(0.02)


# --- git and the forge ------------------------------------------------------------


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def _branch(task_id: int) -> str:
    return f"task/{task_id}"


def _remote_paths(remote, branch) -> list:
    proc = _git("ls-tree", "-r", "--name-only", branch, cwd=remote)
    return sorted(line for line in proc.stdout.splitlines() if line)


def _remote_file(remote, branch, path) -> str | None:
    proc = _git("cat-file", "-p", f"{branch}:{path}", cwd=remote)
    return proc.stdout if proc.returncode == 0 else None


# --- the queue and the builder ------------------------------------------------------


def _claim(conn, project_id, claimant="tester-1"):
    from agentctl import queue

    return queue.claim(conn, project_id, claimant, 300, 1)


def _project_row(conn, project_id):
    from agentctl import builder

    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,),
    ).fetchone()
    return builder.Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                           default_branch=row[4], concurrency_limit=row[5],
                           worker_image=row[6], protected_paths=tuple(row[7] or ()))


def _stage_of(messages):
    """Which Stage briefed this Worker, read from the briefing's own line."""
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


@pytest.fixture(scope="module")
def image():
    """The Worker base image, built once if the daemon lacks it."""
    from agentctl import sandbox as sb

    sb.ensure_base_image()
    return sb.BASE_IMAGE
