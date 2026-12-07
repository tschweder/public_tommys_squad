#!/usr/bin/env python3
"""screen_case.py — screen one Public-Source Case's own red→green.

Before a case costs anything it must prove itself: the fix commit's held-back
test has to fail at the base commit and pass at the fix commit, mechanically, in
a fresh sealed Sandbox, with no model and no token. This is the thin
CLI over ``agentctl.cases.screen``.

    python3 scripts/screen_case.py --case <slug>
    python3 scripts/screen_case.py --clone-url <url> --base-commit <sha> \\
        --fix-commit <sha> [--test-paths <path>]... [--test-command <cmd>]

``--case`` reads ``config/cases/<slug>.yaml``, clones the case's
repository from the deployment's own Forgejo and screens it. The second form
drives a local fixture repository with the clone URL and the two commits as
arguments, so a test can prove the screening with no network and no Forgejo.

Both JUnit reports are written beside the case, or into ``--screening-dir``:
``base.xml`` and ``fix.xml`` are the evidence of the transition, kept even when
the case is refused. A case that does not reproduce exits non-zero with one
sentence naming the transition and both JUnit counts — it is reported, never
adjusted. Nothing is created but the reports, and nothing is deleted.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from agentctl import cases, config
from agentctl.cases import CaseRefused
from agentctl.sandbox import BASE_IMAGE, SandboxError, image_for
from agentctl.workspace import CheckoutError

ROOT = Path(__file__).resolve().parent.parent
#: One file per case: its manifest.
CASES_DIR = ROOT / "config" / "cases"

#: The command the fixture form runs when it is not given one. It writes the
#: JUnit report where the gate reads it.
DEFAULT_COMMAND = ("python3 -m pytest -q -p no:cacheprovider "
                   "--junitxml=$TOMSQUAD_JUNIT tests")


def _counts(entry: dict) -> str:
    if entry["tests"] is None:
        return "no JUnit report"
    return (f"{entry['tests']} tests/{entry['failures']} failures/"
            f"{entry['errors']} errors")


def _case_image(case: dict) -> str:
    """The image the case's overlay names; the manifest only names it."""
    return image_for({"slug": case["slug"], "worker_image": case["overlay"]})


def _deps(settings) -> SimpleNamespace:
    """The Git identity the case clone needs, from ``.env``."""
    token = Path(settings.bot_token_path).read_text(encoding="utf-8").strip()
    return SimpleNamespace(git_user=settings.bot_user, git_token=token)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--case", help="a case's slug, as its manifest file names it")
    parser.add_argument("--clone-url", help="a repository to screen (the fixture form)")
    parser.add_argument("--base-commit", help="the pre-fix commit (the fixture form)")
    parser.add_argument("--fix-commit", help="the fix commit (the fixture form)")
    parser.add_argument("--test-paths", action="append", default=[],
                        help="a test file the fix commit added or changed (repeatable)")
    parser.add_argument("--test-command", help="the Acceptance Command, overriding the case's")
    parser.add_argument("--image", help="the Sandbox image to use")
    parser.add_argument("--screening-dir", help="where base.xml and fix.xml are written")
    args = parser.parse_args(argv)

    try:
        if args.case:
            case = cases.load_case(CASES_DIR / f"{args.case}.yaml")
            settings = config.forgejo()
            clone_url = f"{settings.internal_url.rstrip('/')}/{case['repo']}.git"
            deps = _deps(settings)
            image = args.image or _case_image(case)
            # The case's own commits, from the manifest. A case is frozen,
            # so they are never taken from the CLI: the earlier shape
            # read `args.base_commit`/`args.fix_commit` — absent on this form — and
            # refused every case with "the screening names no base_commit".
            base_commit = case["base_commit"]
            fix_commit = case["fix_commit"]
            test_paths = args.test_paths or case["test_paths"]
            test_command = args.test_command or case["test_command"]
            screening = (Path(args.screening_dir) if args.screening_dir
                         else CASES_DIR / case["slug"] / "screening")
            label = case["slug"]
        else:
            if not (args.clone_url and args.base_commit and args.fix_commit):
                parser.error("either --case, or --clone-url with --base-commit "
                             "and --fix-commit")
            clone_url = args.clone_url
            deps = None
            image = args.image or BASE_IMAGE
            base_commit = args.base_commit
            fix_commit = args.fix_commit
            test_paths = args.test_paths
            test_command = args.test_command or DEFAULT_COMMAND
            screening = (Path(args.screening_dir) if args.screening_dir
                         else Path(tempfile.mkdtemp(prefix="tomsquad-screening-")))
            label = Path(clone_url).name or "fixture"

        result = cases.screen(clone_url, base_commit, fix_commit,
                              test_paths, test_command, image=image, deps=deps)
    except (CaseRefused, config.ConfigError, OSError, SandboxError,
            CheckoutError) as error:
        print(f"screen_case: {error}", flush=True)
        return 1

    screening.mkdir(parents=True, exist_ok=True)
    for name in ("base", "fix"):
        report = result[name]["report"]
        if report:
            (screening / f"{name}.xml").write_bytes(report)

    if not result["reproduced"]:
        print(f"screen_case: {result['refusal']}", flush=True)
        return 1
    print(f"screen_case: {label}: base {_counts(result['base'])} (red), "
          f"fix {_counts(result['fix'])} (green); reports in {screening}",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
