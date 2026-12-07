"""tests/public/test_public_source_guard.py — the pass's tier, its switch and its guard.

The public-source pass spends money on a real model and
imports a repository into this deployment's own Forgejo, so it gets what
every tier like that already gets here: a switch of its own, a marker no
other gate's expression can select, a directory that is not even collected without the
switch, a ``--public`` flag that ``--full`` never implies, and a guard that refuses a
missing or placeholder ``.env`` key **before** anything is created.

Four things are proved here:

1. The tier, the marker and the switch exist together, and the skip message is the
   sentence a person reads before paying.
2. ``tests/public/`` is not collected without ``TOMSQUAD_PUBLIC=1``.
3. ``--full`` never adds the pass's step; ``--public`` adds it only with the switch on,
   and refuses by name when it is off.
4. The guard — ``tests/public/conftest.py`` — refuses a missing and a placeholder key
   by name, never carrying the value, and needs no switch to answer.

The guard's one claim that needs a live deployment — that a refusal creates nothing —
belongs to the run itself. Nothing here reaches a network, a model or a Forgejo.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
PUBLIC_DIR = REPO / "tests" / "public"
GUARD = PUBLIC_DIR / "conftest.py"
ROOT_CONFTEST = REPO / "tests" / "conftest.py"


def root_conftest():
    """``tests/conftest.py`` by path.

    It is pytest's own conftest, so it is not importable as ``tests.conftest``
    (``tests/`` is not a package); loading it by path is how the switch the
    collection hook uses is read back.
    """
    spec = importlib.util.spec_from_file_location(
        "_tomsquad_root_conftest_public", ROOT_CONFTEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def guard_module():
    """``tests/public/conftest.py`` by path, asserted to exist first.

    The existence check is the point: this case is the proof that the
    guard was built, so a missing file must read as the missing deliverable and
    not as an import accident.
    """
    assert GUARD.is_file(), (
        "tests/public/conftest.py is missing: the guard that names a missing or "
        "placeholder .env key before anything is created does not exist")
    spec = importlib.util.spec_from_file_location(
        "_public_source_guard_under_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def public_step():
    """``run_checks.public_step()``, asserted to exist first, for the same reason."""
    from scripts import run_checks

    assert hasattr(run_checks, "public_step"), (
        "scripts/run_checks.py defines no public_step(): --public has no command "
        "to run")
    return run_checks.public_step()


def _collect(*args, env=None):
    """pytest's own collection, in a subprocess, with the switch off or on."""
    environment = dict(os.environ)
    environment.pop("TOMSQUAD_PUBLIC", None)
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "--no-header", "-p", "no:cacheprovider", *args],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=environment, timeout=600)


# --- the tier, the marker and the switch ---------------------------------------


def test_the_tier_names_its_switch_and_says_what_it_costs():
    """The skip message is the only thing a person reads before paying."""
    module = root_conftest()
    assert "public" in module.TIERS, (
        "tests/conftest.py's TIERS has no `public` entry: the pass has no switch")
    switch, reason = module.TIERS["public"]
    assert switch == "TOMSQUAD_PUBLIC", switch
    assert "TOMSQUAD_PUBLIC=1" in reason, (
        f"the skip message does not say how to run the pass: {reason!r}")
    lowered = reason.lower()
    assert "money" in lowered or "spend" in lowered, (
        f"the skip message does not say the pass spends money: {reason!r}")
    assert "repository" in lowered, (
        f"the skip message does not say the pass imports a repository: {reason!r}")


def test_the_marker_lives_beside_the_other_tiers():
    """The switch and the marker live beside the existing four, not in one file."""
    from _support import requires_public

    assert requires_public.name == "public"


def test_the_fast_tier_cannot_select_a_public_test():
    """A suite that costs money is not reachable by the default card scope.

    ``live`` is excluded from ``FAST_TIER`` for the same reason; this is
    the same line drawn for the pass.
    """
    from scripts import run_checks

    assert "public" in run_checks.FAST_TIER, (
        f"the fast tier is {run_checks.FAST_TIER!r}, which would select a "
        f"public-source test: the gate would spend money on every run")


# --- the directory is behind the switch ---------------------------------------


def test_the_directory_is_collected_only_under_its_switch():
    """The second door: the directory is not even collected without the switch.

    The marker already skips every test in it, and the gate's marker expression
    already excludes it; this is the layer that survives a change to either of
    those, because a suite that costs money must not be reachable by an argument.
    """
    off = _collect(str(PUBLIC_DIR))
    assert off.returncode in (0, 5), off.stdout + off.stderr
    collected = [line for line in off.stdout.splitlines()
                 if line.startswith("tests/public/")]
    assert not collected, (
        "tests/public/ was collected without its switch: " + ", ".join(collected[:5]))

    on = _collect(str(PUBLIC_DIR), env={"TOMSQUAD_PUBLIC": "1"})
    assert on.returncode == 0, on.stdout + on.stderr
    collected = [line for line in on.stdout.splitlines()
                 if line.startswith("tests/public/")]
    assert collected, (
        "tests/public/ collects nothing even with its switch on: the directory "
        "would be unreachable, which is not the same as guarded\n"
        + on.stdout[-2000:] + on.stderr[-2000:])


# --- the flag, and what --full must never do -----------------------------------


def test_full_does_not_imply_the_pass():
    """``--full`` is the command a human runs before every merge. It must never
    spend money, and it must be the switch — not the flag — that turns the pass on."""
    from scripts import run_checks

    step = public_step()
    assert step[-2:] == ["-m", "public"], step
    for argv in (["--full"], []):
        assert step not in run_checks.steps(argv), (
            f"{argv or ['<the default card run>']} runs the public-source pass: "
            f"it spends money on a real model and imports a repository")
    assert step not in run_checks.steps(["--full", "--browser"]), (
        "the browser pass is not a reason to run the public-source pass")

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TOMSQUAD_PUBLIC", raising=False)
        assert step not in run_checks.steps(["--public"]), (
            "--public added the pass's step without its switch")
        patch.setenv("TOMSQUAD_PUBLIC", "1")
        assert step in run_checks.steps(["--public"]), (
            "--public with its switch on did not add the pass's own command")


def test_public_without_the_switch_refuses_and_names_the_switch(capsys):
    """Asked for without the switch, ``--public`` refuses in one sentence and
    runs nothing. The refusal is called at the real entry point, before any step."""
    from scripts import run_checks

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TOMSQUAD_PUBLIC", raising=False)
        code = run_checks.main(["--public"])
    printed = capsys.readouterr().out

    assert code != 0, "--public reported success without its switch"
    assert "TOMSQUAD_PUBLIC" in printed, (
        f"the refusal does not name the switch that runs it:\n{printed}")


# --- the guard -----------------------------------------------------------------


def test_the_guard_refuses_by_name_and_never_carries_the_value():
    """Both refusals, in one sentence each: the key's name, where to set it, and
    nothing of the value.

    ``config.require`` is what decides a value is unusable, so the guard never
    re-implements the test; these cases prove the guard *reports* the decision in
    words a person can act on.
    """
    guard = guard_module()
    for label, value in (("not set", None), ("a placeholder", "change-me")):
        refusal = guard.refusal_for("FORGEJO_ADMIN_PASSWORD", value)
        assert "FORGEJO_ADMIN_PASSWORD" in refusal, refusal
        assert ".env" in refusal, (
            f"the refusal does not say where to set it: {refusal!r}")
        assert "TOMSQUAD_PUBLIC" in refusal, (
            f"the refusal does not say the switch that runs the pass: {refusal!r}")
        assert "nothing has been created" in refusal.lower(), (
            f"the refusal does not say the guard ran before anything was made: "
            f"{refusal!r}")
        if value:
            assert value not in refusal, (
                f"the refusal carries the value it refused: {refusal!r}")

    # ...and the sentence says which of the two it was, because "is unset" sends
    # a person to add a line they already added.
    assert "not set" in guard.refusal_for("K", None)
    assert "placeholder" in guard.refusal_for("K", "change-me")


def test_the_guard_resolves_the_real_environment_through_config(monkeypatch):
    """The whole guard, against the real resolver, on the real environment.

    ``check_env`` takes no mapping to stand in for the environment: it asks
    ``agentctl.config``, which asks ``os.environ``. So this case moves the
    environment and calls the guard, which is the only way to prove the refusal
    comes from the system's own resolver and not from a test's own idea of what
    is configured.
    """
    guard = guard_module()
    assert set(guard.check_env()) == set(guard.REQUIRED_KEYS), (
        "this tier has every key the guard requires, so the cases below can "
        "remove one and mean it")

    monkeypatch.delenv("FORGEJO_BOT_USER", raising=True)
    with pytest.raises(guard.PublicSourceRefused) as raised:
        guard.check_env()
    message = str(raised.value)
    assert "FORGEJO_BOT_USER" in message
    assert "not set" in message
    assert "FORGEJO_ADMIN_PASSWORD" not in message, (
        "the refusal named a key that was present, which sends a person to fix "
        f"something that is not broken: {message}")

    monkeypatch.setenv("FORGEJO_BOT_USER", "a-real-looking-value")
    monkeypatch.setenv("FORGEJO_ADMIN_PASSWORD", "change-me")
    with pytest.raises(guard.PublicSourceRefused) as raised:
        guard.check_env()
    message = str(raised.value)
    assert "FORGEJO_ADMIN_PASSWORD" in message
    assert "placeholder" in message
    assert "change-me" not in message, (
        f"the refusal carries the value it refused: {message}")

    # ...and with every key usable it resolves them all and returns them.
    monkeypatch.setenv("FORGEJO_ADMIN_PASSWORD", "a-real-looking-value")
    assert set(guard.check_env()) == set(guard.REQUIRED_KEYS)


def test_the_guard_needs_no_switch():
    """The guard is what tells a person what to set, so it must answer on a
    machine that has not opted in — and it creates nothing while answering."""
    from agentctl import config

    guard = guard_module()
    assert "TOMSQUAD_PUBLIC" not in guard.REQUIRED_KEYS, (
        "the guard requires the switch it is meant to be runnable without")
    # It resolves through the system's own resolver, and it invents no default:
    # every key is one `config.require` decides, or it is refused by name above.
    assert callable(config.require)
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("TOMSQUAD_PUBLIC", raising=False)
        assert set(guard.check_env()) == set(guard.REQUIRED_KEYS)
