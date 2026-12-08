"""tests/test_ci_status.py — what the CI said about a commit, from two forges.

``scripts/ci/status.py`` is the one place a script asks whether a commit is
green; the deploy stops on anything but exit 0. The CI's own Forgejo is one
source. GitHub is the other: the CI reports each verdict there, and a host that
cannot reach the machine the CI runs on can still read it. The two answer the
same question in slightly different words, and both are read here without a
network.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ci_status", ROOT / "scripts" / "ci" / "status.py")
status = importlib.util.module_from_spec(spec)
sys.modules["ci_status"] = status
spec.loader.exec_module(status)

COMMIT = "b" * 40


@pytest.fixture
def asked(monkeypatch):
    """Every request the script makes, answered with ``asked.payload``."""
    seen = []

    class Asked(list):
        payload: dict = {}

    record = Asked()

    def urlopen(request, timeout=0):
        record.append(request)
        return io.BytesIO(json.dumps(record.payload).encode("utf-8"))

    monkeypatch.setattr(status.urllib.request, "urlopen", urlopen)
    for name in ("CI_KIND", "FORGEJO_URL", "CI_REPOSITORY", "FORGEJO_TOKEN",
                 "FORGEJO_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    return record


def test_forgejo_is_asked_at_its_api_with_its_token(asked, monkeypatch, tmp_path, capsys):
    token = tmp_path / "token"
    token.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("FORGEJO_URL", "http://forge:3000/")
    monkeypatch.setenv("CI_REPOSITORY", "ci-owner/squad")
    monkeypatch.setenv("FORGEJO_TOKEN_FILE", str(token))
    asked.payload = {"state": "success", "statuses": [
        {"context": "ci / gate (push)", "status": "success"}]}

    assert status.main([COMMIT]) == 0

    request = asked[0]
    assert request.full_url == (
        f"http://forge:3000/api/v1/repos/ci-owner/squad/commits/{COMMIT}/status")
    assert request.get_header("Authorization") == "token s3cret"
    out = capsys.readouterr().out
    assert "success  ci / gate (push)" in out and "s3cret" not in out


def test_github_is_asked_at_its_own_address_and_needs_no_token(asked, monkeypatch, capsys):
    monkeypatch.setenv("CI_KIND", "github")
    monkeypatch.setenv("CI_REPOSITORY", "owner/squad")
    asked.payload = {"state": "failure", "statuses": [
        {"context": "ci / gate (push)", "state": "failure"},
        {"context": "ci / quick (push)", "state": "success"}]}

    assert status.main([COMMIT]) == 1

    request = asked[0]
    assert request.full_url == (
        f"https://api.github.com/repos/owner/squad/commits/{COMMIT}/status")
    assert request.get_header("Authorization") is None
    out = capsys.readouterr().out
    assert "failure  ci / gate (push)" in out and "ci: failure" in out


def test_a_github_token_is_sent_as_a_bearer(asked, monkeypatch):
    monkeypatch.setenv("CI_KIND", "github")
    monkeypatch.setenv("CI_REPOSITORY", "owner/squad")
    monkeypatch.setenv("FORGEJO_TOKEN", "t0ken")
    asked.payload = {"state": "success", "statuses": [
        {"context": "ci", "state": "success"}]}

    status.main([COMMIT])

    assert asked[0].get_header("Authorization") == "Bearer t0ken"


@pytest.mark.parametrize("kind", ["forgejo", "github"])
def test_a_commit_nobody_tested_is_not_green_on_either(asked, monkeypatch, kind, capsys):
    """GitHub answers `pending` with an empty list for a commit it has no
    status for; that is "not tested", not "still running"."""
    monkeypatch.setenv("CI_KIND", kind)
    monkeypatch.setenv("FORGEJO_URL", "http://forge:3000")
    monkeypatch.setenv("CI_REPOSITORY", "owner/squad")
    asked.payload = {"state": "pending", "statuses": []}

    assert status.main([COMMIT]) == status.NO_STATUS
    assert "not tested" in capsys.readouterr().out


def test_a_forge_that_could_not_be_asked_is_neither_green_nor_red(
        asked, monkeypatch, capsys):
    """Exit 1 is a red run. A forge that is down, or a source nobody named,
    is its own answer — a script that stops on it should say which."""
    monkeypatch.setenv("CI_KIND", "gitlab")
    monkeypatch.setenv("CI_REPOSITORY", "owner/squad")
    with pytest.raises(SystemExit) as refusal:
        status.main([COMMIT])
    assert refusal.value.code == status.NOT_ASKED == 2
    assert "CI_KIND" in capsys.readouterr().err

    def down(request, timeout=0):
        raise status.urllib.error.URLError("connection refused")

    monkeypatch.setenv("CI_KIND", "forgejo")
    monkeypatch.setenv("FORGEJO_URL", "http://forge:3000")
    monkeypatch.setattr(status.urllib.request, "urlopen", down)
    with pytest.raises(SystemExit) as refusal:
        status.main([COMMIT])
    assert refusal.value.code == 2
    assert "unreachable" in capsys.readouterr().err
