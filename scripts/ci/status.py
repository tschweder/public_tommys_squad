#!/usr/bin/env python3
"""status.py — what the CI said about one commit.

    python3 scripts/ci/status.py <commit>            # prints the state
    python3 scripts/ci/status.py <commit> --wait 900 # waits while it is pending

Forgejo records every job of a workflow run as a status on the commit; this
asks for the combined state and answers with an exit code a script can branch
on: 0 `success`, 1 `failure` or `error`, 3 `pending`, 4 when the commit has no
status at all — which is not success: a commit nobody tested is not green.

It needs three values and holds none of them: `FORGEJO_URL`, `CI_REPOSITORY`
(`owner/name`) and a token — `FORGEJO_TOKEN`, or the file `FORGEJO_TOKEN_FILE`
names. The token is sent in a header and never printed.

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
    statuses = [(str(item.get("context") or ""), str(item.get("status") or ""))
                for item in payload.get("statuses") or []]
    if not statuses:
        return "", []
    return str(payload.get("state") or ""), statuses


def read(commit: str) -> tuple[str, list[tuple[str, str]]]:
    base = os.environ.get("FORGEJO_URL", "").rstrip("/")
    repository = os.environ.get("CI_REPOSITORY", "").strip("/")
    if not base or not repository:
        raise SystemExit("status: set FORGEJO_URL and CI_REPOSITORY (owner/name)")
    request = urllib.request.Request(
        f"{base}/api/v1/repos/{repository}/commits/{commit}/status",
        headers={"Accept": "application/json"})
    token = _token()
    if token:
        request.add_header("Authorization", f"token {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return combined(json.loads(response.read().decode("utf-8")))
    except urllib.error.HTTPError as error:
        raise SystemExit(f"status: Forgejo answered HTTP {error.code} for"
                         f" {repository}@{commit[:12]}") from None
    except urllib.error.URLError as error:
        raise SystemExit(f"status: Forgejo is unreachable: {error.reason}") from None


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
