"""tests/test_ci_report.py — the CI's verdicts, said once on GitHub.

The CI runs where its Forgejo is, and that may be a machine no server can
reach. ``ci/report-status.py`` copies each branch head's verdict to GitHub as
a commit status, so a deploy on a host — and a person reading a pull request —
can ask GitHub. Proved here without a network: what is reported, that it is
reported once per verdict, and that the token is sent and never printed.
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
    "ci_report", ROOT / "ci" / "report-status.py")
report = importlib.util.module_from_spec(spec)
sys.modules["ci_report"] = report
spec.loader.exec_module(report)

A, B, C = "a" * 40, "b" * 40, "c" * 40


def test_a_verdict_is_due_once_and_again_only_when_it_changes():
    states = {A: "success", B: "pending", C: ""}

    assert report.due(states, reported={}) == {A: "success", B: "pending"}
    assert report.due(states, reported={A: "success", B: "pending"}) == {}
    assert report.due({A: "success", B: "failure"},
                      reported={A: "success", B: "pending"}) == {B: "failure"}


def test_a_commit_nobody_tested_is_not_reported_at_all():
    """Saying `pending` for it would read as "a run is under way"."""
    assert report.due({C: ""}, reported={}) == {}
    assert report.due({C: "skipped"}, reported={}) == {}


def test_the_forge_address_is_the_push_addresses_origin():
    assert report.forge_of("http://127.0.0.1:3300/ci-owner/squad.git") == \
        "http://127.0.0.1:3300"
    assert report.github_repository(
        "https://github.com/tschweder/public_tommys_squad.git") == \
        "tschweder/public_tommys_squad"
    assert report.github_repository("https://example.org/x/y.git") == ""


def test_a_status_is_posted_with_the_token_in_a_header(monkeypatch, capsys):
    sent = []

    def urlopen(request, timeout=0):
        sent.append(request)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(report.urllib.request, "urlopen", urlopen)

    assert report.post("owner/squad", A, "failure", "gh-s3cret") is True

    request = sent[0]
    assert request.full_url == f"https://api.github.com/repos/owner/squad/statuses/{A}"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer gh-s3cret"
    body = json.loads(request.data)
    assert body["state"] == "failure" and body["context"] == report.CONTEXT
    assert "gh-s3cret" not in capsys.readouterr().out


def test_a_refused_post_is_not_remembered_as_reported(monkeypatch, tmp_path):
    def refuse(request, timeout=0):
        raise report.urllib.error.HTTPError(request.full_url, 403, "no", {}, None)

    monkeypatch.setattr(report.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(report, "heads", lambda mirror: [A])
    monkeypatch.setattr(report, "verdict", lambda forge, repo, token, commit: "success")
    remembered = tmp_path / "reported.json"

    code = report.run(forge="http://forge", repository="o/r", read_token="",
                      github="owner/squad", github_token="t", mirror=tmp_path,
                      remembered=remembered)

    assert code == 1
    assert not remembered.exists() or json.loads(remembered.read_text()) == {}


def test_what_was_reported_is_remembered_for_the_heads_that_still_exist(
        monkeypatch, tmp_path):
    posted = []
    monkeypatch.setattr(report, "post",
                        lambda repo, commit, state, token: posted.append(
                            (commit, state)) or True)
    monkeypatch.setattr(report, "heads", lambda mirror: [A, B])
    monkeypatch.setattr(report, "verdict",
                        lambda forge, repo, token, commit: {A: "success",
                                                            B: "pending"}[commit])
    remembered = tmp_path / "reported.json"
    remembered.write_text(json.dumps({A: "success", C: "failure"}), encoding="utf-8")

    code = report.run(forge="http://forge", repository="o/r", read_token="",
                      github="owner/squad", github_token="t", mirror=tmp_path,
                      remembered=remembered)

    assert code == 0 and posted == [(B, "pending")]
    assert json.loads(remembered.read_text()) == {A: "success", B: "pending"}


def test_without_a_token_nothing_is_asked_and_nothing_fails(monkeypatch):
    for name in ("CI_GITHUB_TOKEN_FILE", "CI_PUSH_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(report.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("asked"))

    assert report.main([]) == 0
