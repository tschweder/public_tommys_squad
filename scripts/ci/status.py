#!/usr/bin/env python3
"""status.py — what the CI said about one commit.

    python3 scripts/ci/status.py <commit>            # prints the state
    python3 scripts/ci/status.py <commit> --wait 900 # waits while it is pending

Forgejo records every job of a workflow run as a status on the commit; this
asks for the combined state and answers with an exit code a script can branch
on: 0 `success`, 1 `failure` or `error`, 3 `pending`, 4 when the commit has no
status at all — which is not success: a commit nobody tested is not green —
and 2 when the forge could not be asked, which is not a red run either.

It needs three values and holds none of them: `FORGEJO_URL`, `CI_REPOSITORY`
(`owner/name`) and a token — `FORGEJO_TOKEN`, or the file `FORGEJO_TOKEN_FILE`
names. The token is sent in a header and never printed.

`CI_KIND=github` asks GitHub instead, where the CI reports each verdict
(`ci/report-status.py`): the same question, for a machine that can reach
GitHub and not the CI's own Forgejo. The address is then GitHub's API unless
`FORGEJO_URL` names another, and a public repository needs no token.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

EXIT = {"success": 0, "failure": 1, "error": 1, "pending": 3}
NO_STATUS = 4
NOT_ASKED = 2


def _stop(message: str):
    """The forge was not asked, or did not answer: neither green nor red."""
    print(f"status: {message}", file=sys.stderr)
    raise SystemExit(NOT_ASKED)

GITHUB_API = "https://api.github.com"


def _token() -> str:
    token = os.environ.get("FORGEJO_TOKEN", "").strip()
    path = os.environ.get("FORGEJO_TOKEN_FILE", "").strip()
    if not token and path:
        with open(path, encoding="utf-8") as handle:
            token = handle.read().strip()
    return token


def combined(payload: dict) -> tuple[str, list[tuple[str, str]]]:
    """``(state, [(context, state), …])`` from Forgejo's combined status.

    A commit with no status has no state: Forgejo answers an empty list and,
    depending on its version, `pending` or an empty string beside it. Either
    way it is "nobody tested this", and that is said as such.
    """
    # One status's own state is `status` in Forgejo's answer and `state` in GitHub's.
    statuses = [(str(item.get("context") or ""),
                 str(item.get("status") or item.get("state") or ""))
                for item in payload.get("statuses") or []]
    if not statuses:
        return "", []
    return str(payload.get("state") or ""), statuses


def _source() -> tuple[str, str, str]:
    """``(the status URL's stem, the repository, the token's scheme)``."""
    kind = os.environ.get("CI_KIND", "").strip() or "forgejo"
    base = os.environ.get("FORGEJO_URL", "").rstrip("/")
    repository = os.environ.get("CI_REPOSITORY", "").strip("/")
    if kind == "github":
        if not repository:
            _stop("set CI_REPOSITORY (owner/name)")
        return f"{base or GITHUB_API}/repos", repository, "Bearer"
    if kind != "forgejo":
        _stop(f"CI_KIND is `forgejo` or `github`, not {kind!r}")
    if not base or not repository:
        _stop("set FORGEJO_URL and CI_REPOSITORY (owner/name)")
    return f"{base}/api/v1/repos", repository, "token"


def read(commit: str) -> tuple[str, list[tuple[str, str]]]:
    stem, repository, scheme = _source()
    request = urllib.request.Request(
        f"{stem}/{repository}/commits/{commit}/status",
        headers={"Accept": "application/json"})
    token = _token()
    if token:
        request.add_header("Authorization", f"{scheme} {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return combined(json.loads(response.read().decode("utf-8")))
    except urllib.error.HTTPError as error:
        _stop(f"the forge answered HTTP {error.code} for"
              f" {repository}@{commit[:12]}")
    except urllib.error.URLError as error:
        _stop(f"the forge is unreachable: {error.reason}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("commit")
    parser.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                        help="keep asking while the state is pending")
    args = parser.parse_args(argv)
    deadline = time.monotonic() + args.wait
    while True:
        state, statuses = read(args.commit)
        if state != "pending" or time.monotonic() >= deadline:
            break
        time.sleep(10)
    for context, value in statuses:
        print(f"{value:8} {context}")
    print(f"ci: {state or 'no status — this commit was not tested'}")
    return EXIT.get(state, NO_STATUS)


if __name__ == "__main__":
    sys.exit(main())
