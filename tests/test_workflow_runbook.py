"""tests/test_workflow_runbook.py — the runbook, the guard, and the switch.

A runbook nobody has to remember, and a guard that
refuses before it creates anything.

These cases are the **fast tier**, in the ordinary suite, and they are here
rather than in ``tests/workflow/`` for one reason: *a deselection
test that is itself deselected proves nothing*. The runbook is a document a
human reads before spending money, and the guard is what stands between a
half-configured deployment and a Forgejo repository nobody asked for — neither
of those may rot in a directory that only runs when the money is already spent.
The one claim that genuinely needs the running stack — that a refusal creates
nothing — is in ``tests/workflow/test_runbook.py``, where a live run can prove
it against the real Forgejo and the real database.
"""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
RUNBOOK = REPO / "docs" / "RUNNING-the-workflow-test.md"
GUARD = REPO / "tests" / "workflow" / "conftest.py"


def runbook_text() -> str:
    assert RUNBOOK.exists(), f"the runbook is missing: {RUNBOOK}"
    return RUNBOOK.read_text(encoding="utf-8")


def help_of(*args: str) -> str:
    """A script's own ``--help``, in a subprocess, as a person would read it."""
    return subprocess.run(
        [sys.executable, *[str(a) for a in args], "--help"],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=300).stdout


def guard_module():
    """``tests/workflow/conftest.py`` by path: it is a conftest, and importing
    it by name would depend on the directory being a package."""
    spec = importlib.util.spec_from_file_location("_workflow_guard_under_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the runbook and the scripts agree, in both directions --------------------


def test_every_command_the_runbook_names_is_one_the_scripts_accept():
    """The other direction: nothing in the runbook is invented.

    A typo'd flag in a runbook is worse than a missing one, because it is
    copied, and it fails only after the person has set up the stack.
    """
    text = runbook_text()
    accepted: set[str] = set()
    accepted.update(re.findall(r"(--[a-z-]+)", help_of(REPO / "scripts" / "run_checks.py")))

    # Only what follows the script's own name on a line is that script's flag.
    # `docker compose run --rm check "python3 scripts/run_checks.py --workflow"`
    # is one command with two vocabularies, and --rm is Docker's.
    invented = set()
    for line in text.splitlines():
        for script in ("run_checks.py",):
            at = line.find(script)
            if at < 0:
                continue
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", line[at + len(script):]):
                if flag not in accepted:
                    invented.add(flag)
    assert not invented, (
        "the runbook names flags no script accepts: " + ", ".join(sorted(invented))
        + f"\nAccepted: {', '.join(sorted(accepted))}")


# --- the runbook holds nothing secret -----------------------------------------


def test_the_runbook_holds_no_credential_cookie_token_or_private_address():
    """By shape, because the runbook is a document a human copies from."""
    text = runbook_text()
    for pattern, what in (
            (r"https?://", "a URL of any kind"),
            (r"(?i)\bbearer\s", "an authorization header"),
            (r"(?i)\b[a-z0-9+/]{40,}={0,2}\b", "something long enough to be a key"),
            (r"eyJ[A-Za-z0-9_-]{10,}", "a JWT")):
        found = re.search(pattern, text)
        assert not found, (
            f"the runbook contains {what}: {found.group(0)[:40]!r}")

    # An assignment may name a key a person has to set; it may not carry a value.
    for name, value in re.findall(r"(?m)^\s*([A-Z][A-Z0-9_]{3,})\s*=\s*(\S+)", text):
        assert not value or value in ("$", '"', "'"), (
            f"the runbook assigns a value to {name}: {value[:20]!r}")


# --- the runbook's keys are the guard's keys ----------------------------------


def test_every_env_key_the_runbook_names_is_one_the_guard_requires():
    """Both directions, because a key in one and not the other is a bug in one
    of them and a person cannot tell which."""
    required = set(guard_module().REQUIRED_KEYS)
    text = runbook_text()
    named = {name for name in required if name in text}
    assert named == required, (
        "the guard requires keys the runbook does not name: "
        + ", ".join(sorted(required - named))
        + "\nA key the guard needs and the runbook omits is a run that refuses for "
          "no stated reason.")

    # ...and a key the runbook tells a person to set that nothing requires would
    # have them invent a value for it.
    claimed = set(re.findall(r"\b([A-Z][A-Z0-9_]{3,})\b", text))
    invented = {name for name in claimed
                if name.endswith(("_PASSWORD", "_KEY", "_TOKEN", "_SECRET"))
                and name not in required}
    assert not invented, (
        "the runbook names credentials the guard does not require: "
        + ", ".join(sorted(invented)))


# --- the guard refuses before it creates anything ------------------------------


def test_the_guard_refuses_a_missing_an_empty_and_a_placeholder_key():
    """Three cases, one shape of answer: the key's name, and nothing else.

    ``config.require`` is the one that decides, so the guard never re-implements
    the test; these cases prove the guard *reports* the decision in a sentence a
    person can act on.
    """
    guard = guard_module()
    cases = {
        "not set": None,
        "empty": "",
        "a placeholder": "change-me",
    }
    for label, value in cases.items():
        refusal = guard.refusal_for("FORGEJO_ADMIN_PASSWORD", value)
        assert "FORGEJO_ADMIN_PASSWORD" in refusal, refusal
        assert ".env" in refusal, f"the refusal does not say where to set it: {refusal!r}"
        assert "TOMSQUAD_WORKFLOW" in refusal, (
            f"the refusal does not say the switch that runs this: {refusal!r}")
        # An empty value is in every string, so only a value with characters in
        # it can be shown to be absent from the sentence.
        if value:
            assert value not in refusal, (
                f"the refusal carries the value it refused: {refusal!r}")
    # ...and the sentence says which of the two it was, because "is unset" sends
    # a person to add a key they already added.
    assert "not set" in guard.refusal_for("K", None)
    assert "placeholder" in guard.refusal_for("K", "change-me")
    assert "nothing has been created" in guard.refusal_for("K", None).lower()


def test_the_guard_refuses_one_key_at_a_time(monkeypatch):
    """The whole guard, against the real resolver, on the real environment.

    ``check_env`` takes no mapping to stand in for the environment: it asks
    ``agentctl.config``, which asks ``os.environ``. So this case moves the
    environment and calls the guard, which is the only way to prove that the
    refusal comes from the system's own resolver and not from a test's own idea
    of what is configured.
    """
    guard = guard_module()
    assert set(guard.check_env()) == set(guard.REQUIRED_KEYS), (
        "this tier has every key the guard requires, so the cases below can "
        "remove one and mean it")

    # A key that is not set at all.
    monkeypatch.delenv("FORGEJO_BOT_USER", raising=True)
    with pytest.raises(guard.WorkflowRefused) as raised:
        guard.check_env()
    message = str(raised.value)
    assert "FORGEJO_BOT_USER" in message
    assert "not set" in message
    assert "FORGEJO_ADMIN_PASSWORD" not in message, (
        "the refusal named a key that was present, which sends a person to fix "
        f"something that is not broken: {message}")

    # A key that is set to a placeholder is a different mistake, and the
    # sentence has to say so: the human has already added the line.
    monkeypatch.setenv("FORGEJO_BOT_USER", "a-real-looking-value")
    monkeypatch.setenv("FORGEJO_ADMIN_PASSWORD", "change-me")
    with pytest.raises(guard.WorkflowRefused) as raised:
        guard.check_env()
    message = str(raised.value)
    assert "FORGEJO_ADMIN_PASSWORD" in message
    assert "placeholder" in message
    assert "change-me" not in message, (
        f"the refusal carries the value it refused: {message}")

    # ...and with every key usable the guard resolves them all, and returns them.
    monkeypatch.setenv("FORGEJO_ADMIN_PASSWORD", "a-real-looking-value")
    assert set(guard.check_env()) == set(guard.REQUIRED_KEYS)


# --- the switch, and the one command that turns it on -------------------------


def test_workflow_without_the_switch_refuses_and_names_the_runbook(capsys):
    """``--workflow`` spends money, so it is the human's switch and nothing else
    turns it on — and it must say where to read about it before it does.

    This calls the real entry point rather than a seam: the refusal has to
    happen *before* any step runs, and a function that assembles a plan would not
    prove that. With the switch off there is nothing to run, so this is safe.
    """
    from scripts import run_checks

    steps = run_checks.steps(["--workflow"])
    assert steps, "--workflow produces no plan at all"

    # With the switch off the plan holds no workflow step; with it on, it holds
    # exactly the command the runbook prints. This is the positive half, and it
    # costs nothing because a plan is not a run.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TOMSQUAD_WORKFLOW", raising=False)
        assert run_checks.workflow_step() not in run_checks.steps(["--workflow"]), (
            "--workflow added the money-spending step without its switch")
        patch.setenv("TOMSQUAD_WORKFLOW", "1")
        assert run_checks.workflow_step() in run_checks.steps(["--workflow"]), (
            "--workflow with its switch on did not add the suite's own command")

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TOMSQUAD_WORKFLOW", raising=False)
        code = run_checks.main(["--workflow"])
    printed = capsys.readouterr().out

    assert code != 0, "--workflow reported success without the switch"
    assert "RUNNING-the-workflow-test.md" in printed, (
        f"the refusal does not name the runbook:\n{printed}")
    assert "TOMSQUAD_WORKFLOW" in printed, (
        f"the refusal does not name the switch that runs it:\n{printed}")


def test_full_alone_does_not_run_the_workflow_and_says_so(capsys):
    """``--full`` is the command a human runs before every merge. It must never
    spend money, and it must say so rather than leaving a reader to wonder."""
    from scripts import run_checks

    workflow = run_checks.workflow_step()
    for argv in (["--full"], []):
        assert workflow not in run_checks.steps(argv), (
            f"{argv or ['<the default card run>']} runs the workflow suite: it "
            f"spends money and creates a Forgejo repository")
    assert "live" in run_checks.FAST_TIER
    assert workflow not in run_checks.steps(["--full", "--browser"]), (
        "the browser pass is not a reason to run the workflow suite")

    # The announcement is the browser pass's own shape (BROWSER_NOTICE):
    # `--full` says what it is not running and how to run it. The step list is
    # stubbed so this case is about the announcement and not about a whole
    # suite; the assertion that `--full` does not run the workflow is the real
    # one above, made against the real step list.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(run_checks, "steps", lambda argv=None: [])
        code = run_checks.main(["--full"])
    printed = capsys.readouterr().out
    assert code == 0, printed
    assert "workflow" in printed.lower(), (
        "--full does not mention the workflow suite it is not running:\n" + printed)
    assert "RUNNING-the-workflow-test.md" in printed, printed


# --- the switch is the only door ------------------------------------------------


def test_the_switch_is_the_only_door():
    """The door is still one door, and the runbook names it."""
    assert os.environ.get("TOMSQUAD_WORKFLOW") != "1", (
        "this tier must be able to run with the switch off, or the case below "
        "proves nothing about a person who has not set it")
    text = runbook_text()
    assert "TOMSQUAD_WORKFLOW=1" in text, (
        "the runbook does not show the switch being set: a person would not know "
        "how to start the suite")
