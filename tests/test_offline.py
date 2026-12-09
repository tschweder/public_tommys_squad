"""tests/test_offline.py — a Sandbox that is reproducible and needs no internet.

Three things make a run on a machine without internet repeatable:

- **the images are held by digest.** The Worker base starts from a Python image
  named by its digest and pins its test runner, so a rebuild next month builds
  the same toolchain; and a project may pin its Sandbox image to one image id
  (``sandbox.image_digest``) — every attempt and gate then runs in exactly that
  image, or the run stops with a clear reason when the daemon does not hold it.
- **the packages are local.** An overlay may carry its wheels in its own build
  context (``scripts/wheelhouse.py`` fills it once) and install them with
  ``--no-index``: the wheels are then part of the image's content address.
- **offline is a switch and a gate.** ``sandbox.offline`` builds the project's
  image with no network, and a red or green run whose failure is the network
  missing is refused by the gate ``offline`` with the line that says so — a
  test that fails because it cannot reach the internet proves nothing, least
  of all red.

The Sandbox itself has no network in any case (``--network none``); nothing here
loosens that. No Docker daemon is needed: builds are captured.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import gates, images, sandbox, settings  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
BASE = REPO / "docker" / "worker" / "Dockerfile.base"
DIGEST = "sha256:" + "ab" * 32


# --- the images -----------------------------------------------------------------


def test_the_worker_base_starts_from_an_image_named_by_its_digest():
    lines = [line for line in BASE.read_text(encoding="utf-8").splitlines()
             if line.startswith("FROM ")]
    assert len(lines) == 1
    assert re.fullmatch(r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}", lines[0])


def test_the_worker_base_pins_its_test_runner():
    text = BASE.read_text(encoding="utf-8")
    assert re.search(r"pip install [^\n]*\bpytest==\d+\.\d+\.\d+", text)


def test_a_project_may_pin_its_sandbox_image_by_digest():
    assert settings.check("sandbox.image_digest", DIGEST) == DIGEST
    assert settings.resolve().get("sandbox.image_digest") is None
    for wrong in ("latest", "sha256:abc", "tomsquad-worker-base:1", 7):
        with pytest.raises(settings.SettingsError):
            settings.check("sandbox.image_digest", wrong)


def test_a_pinned_image_is_the_one_every_sandbox_uses(monkeypatch):
    monkeypatch.setattr(sandbox, "image_identity",
                        lambda image: {"ref": image, "id": DIGEST, "repo_digests": []})
    assert sandbox.pinned_image(DIGEST) == DIGEST


def test_a_pinned_image_the_daemon_lacks_stops_the_run_with_its_reason(monkeypatch):
    monkeypatch.setattr(sandbox, "image_identity",
                        lambda image: {"ref": image, "id": None, "repo_digests": []})
    with pytest.raises(sandbox.SandboxError) as refused:
        sandbox.pinned_image(DIGEST)
    assert DIGEST in str(refused.value)
    assert "sandbox.image_digest" in str(refused.value)


# --- the build ------------------------------------------------------------------


class Builds:
    def __init__(self):
        self.argv = []

    def __call__(self, argv, **kwargs):
        self.argv.append(argv)
        # inspect misses, so a build runs
        return SimpleNamespace(returncode=1 if argv[:3] == ["docker", "image", "inspect"]
                               else 0, stderr=b"")


def test_an_offline_build_has_no_network(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")
    runner = Builds()
    images.ensure("demo:1", dockerfile, tmp_path, build=runner, network="none")
    build = next(argv for argv in runner.argv if argv[:2] == ["docker", "build"])
    assert build[build.index("--network") + 1] == "none"


def test_an_ordinary_build_is_as_before(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")
    runner = Builds()
    images.ensure("demo:1", dockerfile, tmp_path, build=runner)
    build = next(argv for argv in runner.argv if argv[:2] == ["docker", "build"])
    assert "--network" not in build


def test_the_project_switch_reaches_the_overlay_build(monkeypatch, tmp_path):
    overlay = REPO / "docker" / "worker" / "overlays" / "example.Dockerfile"
    built = []
    monkeypatch.setattr(sandbox, "ensure_base_image", lambda: sandbox.BASE_IMAGE)
    monkeypatch.setattr(sandbox, "ensure_image",
                        lambda tag, path, context, **kwargs: built.append(kwargs) or tag)
    project = {"slug": "demo", "worker_image": str(overlay.relative_to(REPO))}
    sandbox.ensure_project_image(project, offline=True)
    sandbox.ensure_project_image(project, offline=False)
    assert built == [{"network": "none"}, {}]


def test_offline_is_off_unless_a_project_says_so():
    assert settings.resolve().get("sandbox.offline") is False
    assert settings.check("sandbox.offline", True) is True


# --- the gate -------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "urllib.error.URLError: <urlopen error [Errno -3] Temporary failure in name resolution>",
    "socket.gaierror: [Errno -2] Name or service not known",
    "OSError: [Errno 101] Network is unreachable",
    "requests.exceptions.ConnectionError: HTTPSConnectionPool(host='api.example.com', port=443): "
    "Max retries exceeded (Caused by NewConnectionError('Failed to establish a new connection'))",
    "curl: (6) Could not resolve host: example.com",
    "npm ERR! network request to https://registry.npmjs.org/left-pad failed, reason: getaddrinfo EAI_AGAIN",
])
def test_a_run_that_needs_the_network_is_named(line):
    run = gates.AcceptanceRun(exit_code=1, junit=None,
                              output=f"FAILED tests/test_x.py::test_k1\n{line}\n")
    assert gates.network_need(run) == line.strip()
    with pytest.raises(gates.StageFailure) as refused:
        gates.check_offline(run)
    assert refused.value.facts["gate"] == "offline"
    assert "network" in str(refused.value)


def test_an_ordinary_failure_is_not_the_network():
    run = gates.AcceptanceRun(exit_code=1, junit=None,
                              output="E   AssertionError: assert 90 == 81\n")
    assert gates.network_need(run) is None
    gates.check_offline(run)


def test_the_report_is_read_too():
    report = (b'<testsuite><testcase classname="t" name="k1"><failure message="'
              b'ConnectionRefusedError: [Errno 111] Connection refused"/></testcase>'
              b'</testsuite>')
    run = gates.AcceptanceRun(exit_code=1, junit=None, output="1 failed", report=report)
    assert "Connection refused" in gates.network_need(run)


def test_carry_reads_the_switch_before_red_and_green():
    from agentctl import carry
    calls = []

    def fake(run):
        calls.append(run)
    original = gates.check_offline
    gates.check_offline = fake
    try:
        on = SimpleNamespace(settings=settings.resolve({"sandbox.offline": True}),
                             correlation={})
        off = SimpleNamespace(settings=settings.resolve(), correlation={})
        position = SimpleNamespace(attempt_id=1, position="1.1")
        carry._offline(on, position, "the run")
        carry._offline(off, position, "the run")
    finally:
        gates.check_offline = original
    assert calls == ["the run"]


# --- the wheelhouse -------------------------------------------------------------


def _script():
    spec = importlib.util.spec_from_file_location(
        "wheelhouse", REPO / "scripts" / "wheelhouse.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wheelhouse_downloads_into_the_overlays_own_context(tmp_path):
    overlay = tmp_path / "shop"
    overlay.mkdir()
    (overlay / "requirements.txt").write_text("pytest==9.2.0\n", encoding="utf-8")
    argv = _script().command(overlay, python="3.12")
    assert argv[:4] == ["python3", "-m", "pip", "download"]
    assert argv[argv.index("-r") + 1] == str(overlay / "requirements.txt")
    assert argv[argv.index("-d") + 1] == str(overlay / "wheels")
    assert "--only-binary=:all:" in argv
    assert argv[argv.index("--python-version") + 1] == "3.12"


def test_the_offline_overlay_installs_from_its_wheels_alone():
    text = (REPO / "docker" / "worker" / "overlays" / "example-offline.Dockerfile"
            ).read_text(encoding="utf-8")
    assert "FROM tomsquad-worker-base:1" in text
    assert "--no-index" in text and "--find-links" in text
