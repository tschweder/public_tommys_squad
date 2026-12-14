#!/usr/bin/env python3
"""run_checks.py — the gate.

Runs the test suite, then every ``scripts/check_*.py`` in sorted order,
inside the application image via the ``check`` service. Two scopes:

    docker compose run --rm check                                         # card
    docker compose run --rm check "python3 scripts/run_checks.py --full"  # full

The **card** scope (the default) runs every
test outside the Docker tier, then the Docker tier of only the test files
the change can break (``scripts/affected.py``), then every checker.
``--base REF`` sets what "the change" is compared against; by default it is
the uncommitted work, or the last commit when there is none. When
``affected.py`` cannot tell — a harness file changed, or git is unavailable —
the card scope runs the full gate instead.

The **full** scope runs every test. The human runs it before merging a
branch; nothing else requires it.

The stack and e2e tiers, when a switch turns them on, run afterwards in a
serial step of their own: they drive the running stack, which every other
test shares.

Tests run in parallel with pytest-xdist when it is installed; each worker
gets its own throwaway database (tests/conftest.py). ``CHECK_WORKERS`` sets
the worker count ("auto" by default, "0" for serial).

A new checker joins the gate by existing as ``scripts/check_*.py``. The run
stops at the first failing step and exits with its code. Standard library
only; resolves the repository root from its own location.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: The live tiers drive the running stack — its Forgejo, its database, its
#: Sandboxes — and so share state with every other test. They run in a serial
#: step of their own after the parallel ones, and only when switched
#: on (TOMSQUAD_STACK=1 / TOMSQUAD_E2E=1); otherwise they would skip.
LIVE_TIERS = "stack or e2e"
LIVE_SWITCHES = ("TOMSQUAD_STACK", "TOMSQUAD_E2E")
#: `live` is excluded from every tier here, and the live step's
#: selector deliberately does not include it either: the workflow suite spends
#: money and creates a Forgejo repository, so it is reachable only by a command
#: that names it (`--workflow`). A suite that costs money is not a tier
#: anybody can switch on by accident. `public` is the same line for
#: the public-source pass, which spends money and imports a repository.
FAST_TIER = f"not (docker or {LIVE_TIERS} or live or public)"
#: The live workflow suite spends money, creates a Forgejo
#: repository and talks to a real model, so it is a **step and not a service**:
#: nothing in the ``tools`` profile starts one, ``docker compose up -d`` never
#: runs it, and no other switch turns it on. ``--workflow`` is the human's, and
#: ``--full`` — the command a human runs before every merge — does **not** imply
#: it, exactly as it does not imply the browser pass.
WORKFLOW_SWITCH = "TOMSQUAD_WORKFLOW"
WORKFLOW_RUNBOOK = "docs/RUNNING-the-workflow-test.md"
WORKFLOW_TIERS = "live"
WORKFLOW_NOTICE = (
    "== the live workflow suite is not part of this gate: it spends money, calls a "
    "real model and creates a Forgejo repository, and only a human asks for it.\n"
    f"== read {WORKFLOW_RUNBOOK} first, then run it with: "
    f"{WORKFLOW_SWITCH}=1 run_checks.py --workflow"
)

#: The public-source pass spends money on a real model and
#: imports a foreign repository into this deployment's own Forgejo. It is a step
#: and not a tier: `--full` — the command a human runs before every merge — never
#: implies it, and no other switch turns it on. Its own flag is `--public`.
PUBLIC_SWITCH = "TOMSQUAD_PUBLIC"
PUBLIC_TIERS = "public"
PUBLIC_NOTICE = (
    "== the public-source pass is not part of this gate: it spends money on a real "
    "model and imports a repository into this deployment's own Forgejo, and only a "
    "human asks for it.\n"
    f"== run it with: {PUBLIC_SWITCH}=1 run_checks.py --public"
)

#: The browser pass, a step and not a service: the ``browser``
#: service is in the ``tools`` profile, so ``docker compose up -d`` never brings
#: Chromium up, and only a step that asks for it runs.
BROWSER_SERVICE = "browser"

#: The pass takes minutes and a browser, so ``--full`` — the command a
#: human runs before every merge — does **not** imply it. The human's ``--browser``
#: is the only switch, and a run of ``--full`` says so in its own output rather
#: than leaving a reader to wonder whether eleven views were clicked.
BROWSER_NOTICE = (
    "== the browser pass is not part of this gate: it takes minutes and a "
    "Chromium download, and only a human asks for it.\n"
    "== run it with: run_checks.py --full --browser  (or just --browser for the "
    "pass alone)"
)


def _parallel() -> list[str]:
    workers = os.environ.get("CHECK_WORKERS", "auto")
    if workers == "0" or importlib.util.find_spec("xdist") is None:
        return []
    # `loadgroup` keeps every test that declares an `xdist_group` on one worker.
    # `bootstrap.enable_roles` writes the cluster-wide `pg_authid`, and the
    # default `load` scheduler scatters one file's tests across workers, so the
    # tests that call it collided with "tuple concurrently updated".
    return ["-n", workers, "--dist", "loadgroup"]


def _pytest(*args: str) -> list[str]:
    return [sys.executable, "-m", "pytest", "-q", *_parallel(), *args]


def live_steps() -> list[list[str]]:
    """The stack and e2e tiers, serially, when a switch asks for them."""
    if not any(os.environ.get(switch) == "1" for switch in LIVE_SWITCHES):
        return []
    return [[sys.executable, "-m", "pytest", "-q", "tests", "-m", LIVE_TIERS]]


def checkers() -> list[list[str]]:
    return [[sys.executable, str(path)] for path in sorted((ROOT / "scripts").glob("check_*.py"))]


def workflow_step() -> list[str]:
    """The command the live workflow suite is run by, as one list, so the step
    is compared and printed as itself rather than assembled twice."""
    return _pytest("tests", "-m", WORKFLOW_TIERS)


def workflow_refusal() -> str:
    """What a person is told when they ask for a suite that costs money without
    saying they mean it. The runbook, and the switch, and nothing else: no step
    list, no usage error, no stack."""
    return (f"== the live workflow suite is not running: {WORKFLOW_SWITCH} is not set, "
            f"and it spends money, calls a real model and creates a Forgejo "
            f"repository.\n"
            f"== read {WORKFLOW_RUNBOOK}, then run it with: "
            f"{WORKFLOW_SWITCH}=1 run_checks.py --workflow")


def workflow_steps(*, enabled: bool) -> list[list[str]]:
    """The live workflow suite as a step of its own, when a human asks for it.

    It runs after the other live tiers and the browser pass and before the
    checkers, because it spends money: the sooner it is refused, the less of the
    gate it costs. With the switch off it contributes no step at all — the
    refusal belongs to :func:`main`, which is what a person runs.
    """
    if not enabled or os.environ.get(WORKFLOW_SWITCH) != "1":
        return []
    return [workflow_step()]


def public_step() -> list[str]:
    """The command the public-source pass is run by, as one list.

    One list so the step is compared and printed as itself rather
    than assembled twice, exactly as the workflow suite's and the browser pass's
    are.
    """
    return _pytest("tests", "-m", PUBLIC_TIERS)


def public_refusal() -> str:
    """One sentence for a person who asked for the pass without its switch."""
    return (f"== the public-source pass is not running: {PUBLIC_SWITCH} is not set, "
            f"and it spends money on a real model and imports a repository into "
            f"this deployment's own Forgejo; run it with: "
            f"{PUBLIC_SWITCH}=1 run_checks.py --public")


def public_steps(*, enabled: bool) -> list[list[str]]:
    """The public-source pass as a step of its own, when a human asks for it.

    It runs after the other live tiers and the browser pass and
    before the checkers, for the reason the workflow suite does: it spends money,
    so the sooner it is refused the less of the gate it costs. With the switch
    off it contributes no step at all — the refusal belongs to :func:`main`,
    which is what a person runs.
    """
    if not enabled or os.environ.get(PUBLIC_SWITCH) != "1":
        return []
    return [public_step()]


def browser_step() -> list[str]:
    """The command the browser pass is run by, as one list, so the step is
    compared and printed as itself rather than assembled twice."""
    return ["docker", "compose", "run", "--rm", BROWSER_SERVICE]


def browser_build_step() -> list[str]:
    """The build the browser pass runs first.

    The ``browser`` service mounts nothing: the panel and the tests it runs are
    the ones baked into ``tomsquad-browser:latest`` when that image was built.
    An image built before a change runs the old panel against the old tests and
    can be green for a checkout it never saw. So the pass builds the image from
    this checkout every time; the layers that did not change (Chromium, the
    dependencies) come from the cache, and only the repository's own files are
    copied again.
    """
    return ["docker", "compose", "--profile", "tools", "build", BROWSER_SERVICE]


def browser_steps(*, enabled: bool) -> list[list[str]]:
    """The browser pass as a step of its own, when it is asked for.

    It runs after the live tiers and before the checkers, because it shares the
    running stack with them.
    """
    return [browser_step()] if enabled else []


def run_browser_step() -> int:
    """Build the browser image from this checkout, run the pass **in the
    service**, and fail when it did not run.

    There is exactly one way this step ends: the service ran on an image built
    from this checkout, or the step failed. A machine with no ``docker
    compose`` is a **failure that names it**, never a green skip, and so is an
    image that did not build: the old one is never run in its place.
    """
    for command in (browser_build_step(), browser_step()):
        print("== " + " ".join(command), flush=True)
        try:
            proc = subprocess.run(command, cwd=ROOT)
        except OSError as error:
            print("== the browser pass cannot run: there is no `docker compose` "
                  f"here ({error}), and a pass that did not run is never green")
            return 1
        if command == browser_build_step() and proc.returncode != 0:
            # Running the image that is there would test another checkout.
            print(f"== the browser image did not build (exit {proc.returncode}): "
                  "the pass does not run an image older than this checkout")
            return proc.returncode
    if proc.returncode != 0:
        print(f"== the browser pass failed (exit {proc.returncode})")
    return proc.returncode


def full_steps(*, browser: bool = False, workflow: bool = False,
               public: bool = False) -> list[list[str]]:
    """The whole suite (the live tiers serially, after), then every checker
    sorted.

    **Not** the browser pass, **not** the workflow suite and **not** the
    public-source pass: none of the three is included, because this is
    the command a human runs before every merge and the first takes minutes while
    the other two spend money. Each arrives only with its own switch.
    """
    return [_pytest("tests", "-m", f"not ({LIVE_TIERS})"), *live_steps(),
            *browser_steps(enabled=browser),
            *workflow_steps(enabled=workflow),
            *public_steps(enabled=public), *checkers()]


def card_steps(base: str | None, *, browser: bool = False,
               workflow: bool = False, public: bool = False) -> list[list[str]]:
    """The fast tier, the Docker tests the change can reach, then every checker."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import affected

    try:
        used, changed = affected.changed_files(base)
    except RuntimeError as error:
        print(f"== card scope unavailable ({error}); running the full gate")
        return full_steps(browser=browser, workflow=workflow, public=public)
    selected = affected.select(changed)
    print(f"== card scope: {len(changed)} file(s) changed against {used}")
    if selected is None:
        print("== a harness file changed; running the full gate")
        return full_steps(browser=browser, workflow=workflow, public=public)
    steps = [_pytest("tests", "-m", FAST_TIER)]
    if selected:
        print("== Docker tier for: " + ", ".join(selected))
        steps.append(_pytest(*selected, "-m", "docker"))
    else:
        print("== no Docker-tier test file is affected")
    return [*steps, *live_steps(), *browser_steps(enabled=browser),
            *workflow_steps(enabled=workflow), *public_steps(enabled=public),
            *checkers()]


def steps(argv: list[str] | None = None) -> list[list[str]]:
    parser = argparse.ArgumentParser(
        description="the gate every change runs",
        epilog=(
            "Three suites are the human's alone and none is part of --full: the "
            "browser pass (--browser), the live workflow suite (--workflow), which "
            "spends money, calls a real model and creates a Forgejo repository, and "
            "the public-source pass (--public), which spends money and imports a "
            f"repository. All three are documented in {WORKFLOW_RUNBOOK}."))
    parser.add_argument("--full", action="store_true",
                        help="every test (the pre-merge gate), not just the change's")
    parser.add_argument("--browser", action="store_true",
                        help="also run the browser pass in the browser service")
    parser.add_argument("--workflow", action="store_true",
                        help=("also run the live workflow suite, which spends money "
                              f"and needs {WORKFLOW_SWITCH}=1; see "
                              f"{WORKFLOW_RUNBOOK}"))
    parser.add_argument("--public", action="store_true",
                        help=("also run the public-source pass, which spends money on "
                              f"a real model and imports a repository, and needs "
                              f"{PUBLIC_SWITCH}=1"))
    parser.add_argument("--base", help="card scope: compare the change against this ref")
    args = parser.parse_args(argv)
    if args.full:
        return full_steps(browser=args.browser, workflow=args.workflow,
                          public=args.public)
    return card_steps(args.base, browser=args.browser, workflow=args.workflow,
                      public=args.public)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    plan = steps(argv)
    # Whether this is the pre-merge gate, read from the flag rather than by
    # comparing step lists: `--full --browser` runs more than `full_steps()`
    # holds by default, and a comparison would call it a card run.
    full = "--full" in argv
    if full and "--browser" not in argv:
        print(BROWSER_NOTICE, flush=True)
    if "--workflow" in argv and os.environ.get(WORKFLOW_SWITCH) != "1":
        # `--workflow` without its switch has nothing to run, and a gate
        # that reports success for a suite it did not run is a lie about money.
        print(workflow_refusal(), flush=True)
        return 1
    if "--public" in argv and os.environ.get(PUBLIC_SWITCH) != "1":
        # The same refusal for the pass, before any step runs.
        print(public_refusal(), flush=True)
        return 1
    if full and "--workflow" not in argv:
        print(WORKFLOW_NOTICE, flush=True)
    if full and "--public" not in argv:
        print(PUBLIC_NOTICE, flush=True)
    for step in plan:
        if step == browser_step():
            code = run_browser_step()
        else:
            print("== " + " ".join(step), flush=True)
            code = subprocess.run(step, cwd=ROOT).returncode
        # Exit code 5 is "nothing collected": a marker-filtered step may
        # legitimately select no test (a file without Docker tests).
        nothing_collected = code == 5 and "-m" in step
        if code != 0 and not nothing_collected:
            return code
    print("checks OK" if full else
          "checks OK (card scope; the full gate runs before merge: run_checks.py --full)")
    return 0


if __name__ == "__main__":
    _code = main()
    try:  # give the Docker disk back (scripts/docker_prune.py); never fails a gate
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import docker_prune
        docker_prune.after_gate()
    except Exception as _error:  # noqa: BLE001
        print(f"docker prune skipped: {_error}", flush=True)
    sys.exit(_code)
