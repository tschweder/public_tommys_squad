#!/usr/bin/env python3
"""check_no_secrets.py — no credential is committed.

    python3 scripts/check_no_secrets.py                # every tracked file
    python3 scripts/check_no_secrets.py --diff <base>  # the lines <base>..HEAD adds

Two rules, and both are about the *shape* of a thing, never a list of this
deployment's values (the checker holds none):

- **A file that only ever holds deployment values is never tracked**: `.env`
  and its copies, `providers.env`, a profile's Endpoint Settings, an
  `ACCESS-*.txt`, a private key file.
- **No line carries a credential's shape**: a provider key (`sk-…`,
  `sk-ant-…`), a forge or cloud token, a private key block, a URL with a
  password in it, or a long literal assigned to a name that says password,
  token, secret or key.

A finding names the file, the line and the rule — **never the text**: the
output of a checker is read in a CI log. A line that must carry such a shape on
purpose (a test's fixture, a redaction rule's example) says so itself with the
marker `secret-scan: allow` and is skipped.

Standard library only; exits 1 on a finding.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ALLOW = "secret-scan: allow"

#: Paths that hold deployment values and nothing else.
FORBIDDEN_FILES = (
    ".env", ".env.*", "*/.env", "*/.env.*", "providers.env", "*/providers.env",
    "profiles/endpoints/*", "ACCESS-*.txt", "*/ACCESS-*.txt",
    "*.pem", "*.key", "id_rsa", "id_ed25519", "*/id_rsa", "*/id_ed25519",
)
#: …except the examples, which exist to be committed.
ALLOWED_FILES = (".env.example", "providers.env.example",
                 "profiles/endpoints/_example.yaml")

#: A value that is a placeholder, a variable or a template, not a credential.
_PLACEHOLDER = re.compile(
    r"^(?:\$|\{|<|%|\*+$|x+$|\.\.\.|changeme|change-me|example|placeholder|"
    r"redacted|none|null|true|false|test|dummy|fake)", re.IGNORECASE)

RULES = (
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{24,}")),
    ("provider-key", re.compile(r"\bsk-(?:proj-|or-v1-)?[A-Za-z0-9]{32,}")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{30,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("url-with-password",
     re.compile(r"\b[a-z][a-z0-9+.\-]*://[^/\s:@'\"{}$<>]+:([^/\s@'\"{}$<>]{6,})@")),
)

#: `NAME = "literal"` where the name says what the literal is.
_ASSIGNED = re.compile(
    r"(?i)\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|APIKEY|PRIVATE_KEY)"
    r"[A-Z0-9_]*\s*[:=]\s*[\"']?([A-Za-z0-9+/_\-.=]{20,})[\"']?\s*(?:#.*)?$")


def forbidden(path: str) -> bool:
    if path in ALLOWED_FILES:
        return False
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in FORBIDDEN_FILES)


def line_rules(text: str) -> list[str]:
    """The rules one line breaks, by name."""
    if ALLOW in text:
        return []
    found = []
    for name, pattern in RULES:
        match = pattern.search(text)
        if match is None:
            continue
        if name == "url-with-password" and _PLACEHOLDER.match(match.group(1)):
            continue
        found.append(name)
    assigned = _ASSIGNED.search(text.strip())
    if assigned and not _PLACEHOLDER.match(assigned.group(1)) \
            and _varied(assigned.group(1)):
        found.append("assigned-secret")
    return found


def _varied(value: str) -> bool:
    """A literal with digits and letters mixed: a generated value, not a word,
    a path or an identifier that happens to be long."""
    return (any(char.isdigit() for char in value)
            and any(char.isalpha() for char in value)
            and "/" not in value and "." not in value
            and not value.replace("_", "").replace("-", "").isalpha())


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True,
                          text=True, check=True, errors="replace").stdout


def tracked() -> list[tuple[str, int, str]]:
    """``(path, line number, text)`` for every line of every tracked file."""
    lines = []
    for path in _git("ls-files", "-z").split("\0"):
        if not path:
            continue
        try:
            text = (ROOT / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue            # a binary file, or a pointer whose target is elsewhere
        lines.extend((path, number, line)
                     for number, line in enumerate(text.splitlines(), 1))
    return lines


def added(base: str) -> list[tuple[str, int, str]]:
    """``(path, line number, text)`` for every line ``base..HEAD`` adds."""
    lines = []
    path, number = "", 0
    for line in _git("diff", "--unified=0", "--no-color", f"{base}...HEAD").splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            number = int(match.group(1)) if match else 0
        elif line.startswith("+") and path:
            lines.append((path, number, line[1:]))
            number += 1
    return lines


def findings(lines, paths) -> list[str]:
    problems = [f"{path}: a file that holds deployment values is tracked"
                for path in sorted(set(paths)) if forbidden(path)]
    for path, number, text in lines:
        for rule in line_rules(text):
            problems.append(f"{path}:{number}: {rule}")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--diff", metavar="BASE",
                        help="scan only the lines BASE...HEAD adds")
    args = parser.parse_args(argv)
    try:
        if args.diff:
            lines = added(args.diff)
            paths = [path for path in
                     _git("diff", "--name-only", "--diff-filter=AMR",
                          f"{args.diff}...HEAD").splitlines() if path]
            scope = f"the lines {args.diff}...HEAD adds"
        else:
            lines = tracked()
            paths = [path for path in _git("ls-files").splitlines() if path]
            scope = "every tracked file"
    except subprocess.CalledProcessError as error:
        print(f"check_no_secrets: git failed: {error.stderr.strip()[:300]}")
        return 2
    problems = findings(lines, paths)
    for problem in problems:
        print(f"FAIL  {problem}")
    if problems:
        print(f"\n{len(problems)} finding(s) in {scope} — check_no_secrets FAILED"
              f"\n(a line that carries the shape on purpose says `{ALLOW}`)")
        return 1
    print(f"check_no_secrets OK ({scope})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
