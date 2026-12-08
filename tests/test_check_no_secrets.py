"""tests/test_check_no_secrets.py — no credential is committed.

``scripts/check_no_secrets.py`` joins the gate as every ``check_*.py`` does and
is the CI's "no secret in the change" step (``--diff``). It knows shapes, not
values: a file that only ever holds deployment values, and a line that carries
a credential's form. What it prints is a file, a line number and a rule —
never the line.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "check_no_secrets", ROOT / "scripts" / "check_no_secrets.py")
checker = importlib.util.module_from_spec(spec)
sys.modules["check_no_secrets"] = checker
spec.loader.exec_module(checker)

# Built here, never written out whole: this file is scanned by the checker too.
ANTHROPIC = "sk-" + "ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
OPENAI = "sk-" + "proj-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
GITHUB = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
GENERATED = "9f3c7a21d4e5b6a7c8d9e0f1a2b3c4d5"


@pytest.mark.parametrize("line, rule", [
    (f'key = "{ANTHROPIC}"', "anthropic-key"),
    (f"OPENAI_API_KEY={OPENAI}", "provider-key"),
    (f"token: {GITHUB}", "github-token"),
    ("AKIA" + "ABCDEFGHIJKLMNOP", "aws-access-key"),
    ("-----BEGIN OPENSSH " + "PRIVATE KEY-----", "private-key-block"),
    ("git clone https://bot:" + "hunter2hunter2" + "@git.example.org/x.git",
     "url-with-password"),
    (f"PANEL_PASSWORD={GENERATED}", "assigned-secret"),
    (f'  BOARD_MCP_TOKEN: "{GENERATED}"', "assigned-secret"),
])
def test_a_line_with_a_credentials_shape_is_found_by_its_rule(line, rule):
    assert rule in checker.line_rules(line)


@pytest.mark.parametrize("line", [
    "PANEL_PASSWORD=",                                   # the template's own
    "PANEL_PASSWORD=${PANEL_PASSWORD:?set PANEL_PASSWORD in .env}",
    'password = os.environ["PANEL_PASSWORD"]',
    "token = secrets.token_hex(16)",
    "postgresql://{user}:{password}@postgres:5432/{db}",
    "clone_url = f\"http://{user}:{token}@forgejo:3000/x.git\"",
    "FORGEJO_BOT_USER=tomsquad-bot",
    "api_key_env: ANTHROPIC_API_KEY",
    "The key is read from WORKER_API_KEY and never logged.",
    "sha256:fc4ef98b7da925d62b08c71a90eb995a527fae30e2c04b39e3041f253c135539",
    "SECRET_KEYS = (\"PASSWORD\", \"TOKEN\", \"SECRET\")",
    "max_tokens_per_task = 200000",
])
def test_a_name_a_variable_or_a_template_is_not_a_credential(line):
    assert checker.line_rules(line) == []


def test_a_line_that_says_so_is_skipped():
    line = f'TOKEN = "{GENERATED}"  # {checker.ALLOW} — a fixture'

    assert checker.line_rules(line) == []


@pytest.mark.parametrize("path, refused", [
    (".env", True), (".env.bak-2026", True), ("deploy/.env", True),
    ("providers.env", True), ("profiles/endpoints/testwriter.yaml", True),
    ("ACCESS-basic-auth.txt", True), ("ops/server.pem", True),
    (".env.example", False), ("providers.env.example", False),
    ("profiles/endpoints/_example.yaml", False), ("docs/CI.md", False),
    ("config/prices.yaml", False)])
def test_a_file_that_only_holds_deployment_values_is_never_tracked(path, refused):
    assert checker.forbidden(path) is refused


def test_a_finding_names_the_place_and_the_rule_and_never_the_text():
    problems = checker.findings(
        [("ops/notes.md", 12, f"the key is {ANTHROPIC}")], ["ops/notes.md", ".env"])

    assert problems == [".env: a file that holds deployment values is tracked",
                        "ops/notes.md:12: anthropic-key"]
    assert ANTHROPIC not in " ".join(problems)


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c",
                    "user.email=t@example.invalid", *args], check=True,
                   capture_output=True)


def test_the_diff_scan_reads_only_what_the_change_adds(tmp_path, monkeypatch):
    """A credential that was already there is the whole-tree scan's to find;
    the change is answerable for the lines it adds — and is told which."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "old.txt").write_text(f"legacy {ANTHROPIC}\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "old.txt").write_text(f"legacy {ANTHROPIC}\nfine\n", encoding="utf-8")
    (tmp_path / "new.txt").write_text(f"one\nsee {GITHUB}\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "change")
    monkeypatch.setattr(checker, "ROOT", tmp_path)

    lines = checker.added("HEAD~1")

    assert ("new.txt", 2, f"see {GITHUB}") in lines
    assert all(path != "old.txt" or "legacy" not in text for path, _n, text in lines)
    assert checker.findings(lines, ["new.txt", "old.txt"]) == [
        "new.txt:2: github-token"]


def test_the_repository_itself_is_clean():
    """The gate's own run of it: every tracked file."""
    ran = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_no_secrets.py")],
                         capture_output=True, text=True)

    assert ran.returncode == 0, ran.stdout[-2000:]
