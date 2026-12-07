#!/usr/bin/env python3
"""import_case.py — import one Public-Source Case's repository, once.

A foreign repository has to be
*in* the deployment's own Forgejo before it can be a Target Project, because the
Scheduler builds its clone URL from that Forgejo alone and the bot token can push
nowhere else. The import is a **plain, writable** copy — ``POST /repos/migrate``
with ``mirror: false`` — holding the upstream's whole history, with the case's
branch created at the case's pre-fix commit. A pull mirror is not an option: on
the pinned Forgejo it cannot carry a pull request and refuses every write. The
copy is ours; upstream is read once and never written to.

    python3 scripts/import_case.py --case <slug> [--dry-run]

It reads ``config/cases/<slug>.yaml``, resolves the case repository's
organisation, imports the repository if it is absent, creates the case branch at
the manifest's ``base_commit``, and prints what it did — the repository, the
branch, the commit and whether each step was created or already present. Run it
twice: the second run changes nothing.

It refuses, with one sentence and no traceback, when the manifest's ``clone_addr``
is not an ``https://`` URL, when the repository exists with a remote that is not
that ``clone_addr`` (it did not create it), and when the base commit is not
reachable in the imported repository. It never deletes, never forces a branch and
never writes to the foreign host: the only address it talks to is the deployment's
own Forgejo, resolved through ``agentctl.config``, and the clone
address travels as a body field of the internal client's own migration request.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from agentctl import config
from agentctl.forgejo import ApiError, ForgejoClient

ROOT = Path(__file__).resolve().parent.parent
#: One file per case: its manifest.
CASES_DIR = ROOT / "config" / "cases"
#: The branch a case is pinned on. It is created once and never moves.
BRANCH_PREFIX = "case"

#: The three keys this operator step needs out of the case manifest.
MANIFEST_KEYS = ("repo", "clone_addr", "base_commit")


class Refused(RuntimeError):
    """The command will not run. The message is one sentence naming the value."""


def branch_name(slug: str) -> str:
    """The case branch's own name, from its slug."""
    return f"{BRANCH_PREFIX}/{slug}"


def _read_manifest(path: Path) -> dict:
    """The manifest's own keys, by name, with the slug from the file name.

    ``agentctl.cases`` owns the manifest's full validation; this reads only what the import
    needs, so the two cannot disagree about a key's meaning, only about how much
    of it is checked here.
    """
    if not path.is_file():
        raise Refused(f"no case manifest at {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise Refused(f"the case manifest {path} is not a mapping of case keys")
    manifest = {"slug": path.stem}
    for key in MANIFEST_KEYS:
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise Refused(f"the case manifest {path} names no {key}")
        manifest[key] = value.strip()
    return manifest


def _split_repo(repo: str) -> tuple[str, str]:
    """``"owner/name"`` -> ``("owner", "name")``; anything else is refused."""
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise Refused(f"repo is not an owner/name pair: {repo}")
    return owner, name


def run(manifest: dict, *, client: ForgejoClient, dry_run: bool = False) -> list[str]:
    """Import the repository if it is absent, then create the case branch once.

    Returns the lines the command prints, so a caller can assert what it did.
    A refusal raises :class:`Refused`, whose message is the one sentence.
    """
    owner, name = _split_repo(manifest["repo"])
    clone_addr = manifest["clone_addr"]
    if not clone_addr.startswith("https://"):
        raise Refused(f"clone_addr is not an https URL: {clone_addr}")
    base = manifest["base_commit"]
    branch = branch_name(manifest["slug"])

    lines: list[str] = []
    record = client.repo(owner, name)
    if record is None:
        if dry_run:
            lines.append(f"import_case: repository {owner}/{name} — "
                         f"would import from {clone_addr}")
            lines.append(f"import_case: branch {branch} at {base} — would create")
            return lines
        client.ensure_org(owner)
        client.import_repo(owner, name, clone_addr)
        lines.append(f"import_case: repository {owner}/{name} — imported from {clone_addr}")
    else:
        remote = str(record.get("original_url") or "")
        if remote != clone_addr:
            raise Refused(
                f"repository {owner}/{name} exists with remote {remote or '(none)'}, "
                f"not {clone_addr}")
        lines.append(f"import_case: repository {owner}/{name} — already present")
        if dry_run:
            lines.append(f"import_case: branch {branch} at {base} — would create")
            return lines

    try:
        created = client.create_branch(owner, name, branch, base)
    except ApiError as error:
        raise Refused(f"base commit {base} is not reachable in {owner}/{name}") from error
    lines.append(f"import_case: branch {branch} at {base} — "
                 f"{'created' if created else 'already present'}")
    return lines


def main(argv: list[str] | None = None) -> int:
    """The operator's command: all of the work, or one sentence and no traceback."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--case", required=True, help="the case's slug, as its manifest file names it")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what it would do, and write nothing")
    args = parser.parse_args(argv)

    try:
        manifest = _read_manifest(CASES_DIR / f"{args.case}.yaml")
        settings = config.forgejo()
        token = Path(settings.bot_token_path).read_text(encoding="utf-8").strip()
        client = ForgejoClient(settings.internal_url, token=token)
        lines = run(manifest, client=client, dry_run=args.dry_run)
    except (Refused, ApiError, config.ConfigError, OSError) as error:
        print(f"import_case: {error}", flush=True)
        return 1
    for line in lines:
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
