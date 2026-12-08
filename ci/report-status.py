#!/usr/bin/env python3
"""report-status.py — say on GitHub what the CI said about each branch head.

The CI runs in the Forgejo that holds the copy of the repository, and that may
be a machine nothing else can reach — a developer's PC. A deploy on a server
then cannot ask it whether a commit is green. GitHub can be asked from
anywhere, so each verdict is copied there as a commit status under the context
`tomsquad-ci`: `scripts/ci/status.py` reads it back with `CI_KIND=github`, and
a pull request shows it.

Run by `ci/sync-from-github.sh` after each sync, when a token is named. It
reads its settings from the environment (ci.env, docs/CI.md):

    CI_PUSH_URL            the Forgejo repository; its origin is the forge
    CI_REPOSITORY          that repository's owner/name
    FORGEJO_TOKEN_FILE     a token that may read it
    CI_SOURCE_URL          the GitHub repository the statuses go to
    CI_GITHUB_TOKEN_FILE   a GitHub token that may write commit statuses there
    CI_MIRROR_DIR          the bare copy; its branch heads are what is reported

A verdict is reported once and again only when it changes; a commit nobody
tested is not reported at all. The token is sent in a header and never printed.

Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

GITHUB_API = "https://api.github.com"
CONTEXT = "tomsquad-ci"
#: The states GitHub takes; the forge's own words for a verdict are the same.
STATES = ("success", "failure", "error", "pending")
DESCRIPTION = {"success": "quick and gate passed", "failure": "a job failed",
               "error": "a job could not run", "pending": "running"}


def forge_of(push_url: str) -> str:
    found = re.match(r"^(https?://[^/]+)/", push_url or "")
    return found.group(1) if found else ""


def github_repository(source_url: str) -> str:
    found = re.match(r"^https://github\.com/([^/]+/[^/]+?)(\.git)?/?$", source_url or "")
    return found.group(1) if found else ""


def _secret(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip() if path else ""
    except OSError:
        return ""


def heads(mirror) -> list[str]:
    """The commit of every branch in the copy, each once."""
    listed = subprocess.run(
        ["git", "-C", str(mirror), "for-each-ref", "--format=%(objectname)",
         "refs/heads"], capture_output=True, text=True)
    return sorted(set(listed.stdout.split())) if listed.returncode == 0 else []


def verdict(forge: str, repository: str, token: str, commit: str) -> str:
    """The forge's combined state for a commit; empty when it has no status."""
    request = urllib.request.Request(
        f"{forge}/api/v1/repos/{repository}/commits/{commit}/status",
        headers={"Accept": "application/json"})
    if token:
        request.add_header("Authorization", f"token {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError):
        return ""
    return str(payload.get("state") or "") if payload.get("statuses") else ""


def due(states: dict, reported: dict) -> dict:
    """The verdicts GitHub has not been told yet."""
    return {commit: state for commit, state in states.items()
            if state in STATES and reported.get(commit) != state}


def post(repository: str, commit: str, state: str, token: str) -> bool:
    body = json.dumps({"state": state, "context": CONTEXT,
                       "description": DESCRIPTION[state]}).encode("utf-8")
    request = urllib.request.Request(
        f"{GITHUB_API}/repos/{repository}/statuses/{commit}", data=body,
        method="POST", headers={"Accept": "application/vnd.github+json",
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30):
            return True
    except urllib.error.HTTPError as error:
        print(f"report-status: GitHub answered HTTP {error.code} for"
              f" {commit[:12]}", file=sys.stderr)
    except (urllib.error.URLError, OSError) as error:
        print(f"report-status: GitHub is unreachable: {error}", file=sys.stderr)
    return False


def run(*, forge, repository, read_token, github, github_token, mirror,
        remembered: Path) -> int:
    try:
        reported = json.loads(remembered.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        reported = {}
    commits = heads(mirror)
    states = {commit: verdict(forge, repository, read_token, commit)
              for commit in commits}
    failed = False
    for commit, state in sorted(due(states, reported).items()):
        if post(github, commit, state, github_token):
            reported[commit] = state
            print(f"report-status: {commit[:12]} {state}")
        else:
            failed = True
    # Only the heads that still exist are remembered: the file does not grow.
    kept = {commit: reported[commit] for commit in commits if commit in reported}
    remembered.parent.mkdir(parents=True, exist_ok=True)
    remembered.write_text(json.dumps(kept, indent=1), encoding="utf-8")
    return 1 if failed else 0


def main(argv=None) -> int:
    token_file = os.environ.get("CI_GITHUB_TOKEN_FILE", "").strip()
    if not token_file:
        return 0        # nobody asked for the verdicts to be reported
    github_token = _secret(token_file)
    forge = forge_of(os.environ.get("CI_PUSH_URL", ""))
    repository = os.environ.get("CI_REPOSITORY", "").strip("/")
    github = github_repository(os.environ.get("CI_SOURCE_URL", ""))
    mirror = Path(os.environ.get("CI_MIRROR_DIR") or "/var/lib/tomsquad-ci/mirror.git")
    if not (github_token and forge and repository and github):
        print("report-status: set CI_PUSH_URL, CI_REPOSITORY, CI_SOURCE_URL (a"
              " GitHub repository) and a readable CI_GITHUB_TOKEN_FILE",
              file=sys.stderr)
        return 2
    return run(forge=forge, repository=repository,
               read_token=_secret(os.environ.get("FORGEJO_TOKEN_FILE", "")),
               github=github, github_token=github_token, mirror=mirror,
               remembered=mirror.parent / "reported.json")


if __name__ == "__main__":
    sys.exit(main())
