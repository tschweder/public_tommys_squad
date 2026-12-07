"""agentctl/cases.py — the Public-Source Case manifest, and the
screening that proves a case's own red→green.

A case is frozen data — the upstream repository, a pre-fix commit, the
issue's own text, the Acceptance Command, the Agent Profiles and the plan shape —
and it is only a case if its **held-back test**, the fix commit's own test files,
fails at the base commit and passes at the fix commit, mechanically, in a fresh
sealed Sandbox. A case that does not reproduce is reported, never adjusted.

The screening runs no Stage and spends no token: two runs of one command in a
fresh Sandbox, on a clean export of a commit, read through the JUnit report the
command writes. ``screen()`` takes the clone URL as an argument so a
test can drive it against a local fixture repository with no network, no Forgejo
and no model.

``agentctl/debuglog.py`` registers ``COMPONENT = "cases"``.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

import yaml

from . import debuglog, gates, junit
from .projects import _SLUG
from .sandbox import Sandbox, UnsafeOutput
from .stages import JUNIT_VARIABLE, PLAN_STAGE_TYPES
from . import workspace

COMPONENT = "cases"

#: The keys one manifest carries. The case kind (`mode`) decides which of
#: the others are required: a **historical** case is frozen at the held-back
#: triple, and an **upstream** case names none of it and resolves its base at the
#: start of a run.
CASE_KEYS = (
    "slug",
    "repo",
    "clone_addr",
    "base_commit",
    "fix_commit",
    "test_paths",
    "test_command",
    "issue",
    "profiles",
    "overlay",
    "mode",
)

#: The two case kinds. ``historical`` solves a case whose fix
#: already exists — pre-fix base commit and the fix's own held-back test as the
#: grader. ``upstream`` works an issue that is still open: it names no base and no
#: fix, takes today's default-branch tip when the case starts, and is graded only
#: on breaking nothing. An absent ``mode`` is ``historical``, so the three
#: committed manifests keep their meaning.
CASE_MODES = ("historical", "upstream")

#: The keys only a historical case may name: the held-back triple a case is
#: frozen at. An upstream case that names one is refused by name — an
#: issue still open has no fix, so it has no held-back test to freeze.
HELD_BACK_KEYS = ("base_commit", "fix_commit", "test_paths")

#: A test path is a plain repository path, never a pattern (the fix
#: commit's test files are the grader, and a glob names no file to read).
_GLOB_CHARS = ("*", "?", "[", "]")

#: The case branch a screening reads; it is never pushed to (the import already
#: created the case's own branch at the base commit).
_SCREEN_BRANCH = "case/screen"


class CaseRefused(RuntimeError):
    """The case may not be used as written.

    The message is one sentence naming the offending value, so a CLI can print it
    without a traceback and a reader can fix the manifest rather than guess.
    """


# --- the manifest (PART 1) ------------------------------------------------------


def _require_text(raw: dict, key: str, path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CaseRefused(f"{path}: {key} is missing or invalid")
    return value.strip()


def _split_repo(repo: str, path) -> tuple[str, str]:
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise CaseRefused(f"{path}: repo is not an owner/name pair: {repo}")
    return owner, name


def _test_paths(raw: dict, path) -> list[str]:
    value = raw.get("test_paths")
    if not isinstance(value, list) or not value:
        raise CaseRefused(f"{path}: test_paths is missing or invalid")
    paths: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CaseRefused(f"{path}: test_paths is missing or invalid")
        item = item.strip()
        if any(char in item for char in _GLOB_CHARS):
            raise CaseRefused(f"{path}: test_paths may not carry a glob: {item!r}")
        if item.startswith("/") or ".." in Path(item).parts:
            raise CaseRefused(
                f"{path}: test_paths must be relative without '..': {item!r}")
        paths.append(item)
    return paths


def _profiles(raw: dict, path) -> dict:
    """The Agent Profiles the pass's plan uses, one name per Stage type."""
    value = raw.get("profiles")
    if not isinstance(value, dict) or not value:
        raise CaseRefused(f"{path}: profiles is missing or invalid")
    unknown = sorted(key for key in value if key not in PLAN_STAGE_TYPES)
    if unknown:
        raise CaseRefused(
            f"{path}: profiles names stages outside {PLAN_STAGE_TYPES}: "
            f"{', '.join(unknown)}")
    for stage in PLAN_STAGE_TYPES:
        name = value.get(stage)
        if not isinstance(name, str) or not name.strip():
            raise CaseRefused(f"{path}: profiles.{stage} is missing or invalid")
    return {stage: value[stage].strip() for stage in PLAN_STAGE_TYPES}


def _mode(raw: dict, path) -> str:
    """The case kind, defaulting to ``historical`` when the manifest is silent."""
    value = raw.get("mode", "historical")
    if not isinstance(value, str) or value.strip() not in CASE_MODES:
        raise CaseRefused(
            f"{path}: mode is missing or invalid (expected one of "
            f"{', '.join(CASE_MODES)}): {value!r}")
    return value.strip()


def _upstream_names_no_held_back(raw: dict, path) -> None:
    """An upstream case names none of the held-back triple, by name."""
    for key in HELD_BACK_KEYS:
        if raw.get(key) not in (None, "", []):
            raise CaseRefused(
                f"{path}: an upstream case names no held-back test, but it names "
                f"{key}")


def load_case(path) -> dict:
    """One case manifest, validated, with exactly :data:`CASE_KEYS`."""
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CaseRefused(f"{path}: expected a mapping of case keys")

    slug = _require_text(raw, "slug", path)
    if not _SLUG.fullmatch(slug):
        raise CaseRefused(
            f"{path}: slug is invalid (lower-case letters, digits, hyphens): {slug!r}")

    repo = _require_text(raw, "repo", path)
    _split_repo(repo, path)

    clone_addr = _require_text(raw, "clone_addr", path)
    if not clone_addr.startswith("https://"):
        raise CaseRefused(f"{path}: clone_addr is not an https URL: {clone_addr}")
    if "@" in clone_addr.split("://", 1)[1].split("/", 1)[0]:
        raise CaseRefused(f"{path}: clone_addr carries userinfo: {clone_addr}")

    # `repo` is the pair this case's IMPORT creates, and `clone_addr` is the
    # upstream it is read from exactly once. A manifest that
    # repeats the upstream pair in `repo` is the confusion that made two cases
    # one repository, so it is refused here rather than discovered later.
    _parts = clone_addr.split("://", 1)[1].split("/", 1)
    upstream = _parts[1] if len(_parts) == 2 else ""
    if upstream.endswith(".git"):
        upstream = upstream[:-4]
    if upstream.rstrip("/") == repo:
        raise CaseRefused(
            f"{path}: repo is the upstream pair {repo}, not the owner/name pair "
            f"this case's import creates; give the case its own pair")

    mode = _mode(raw, path)
    if mode == "upstream":
        _upstream_names_no_held_back(raw, path)
        base_commit = None
        fix_commit = None
        test_paths: list[str] = []
    else:
        base_commit = _require_text(raw, "base_commit", path)
        fix_commit = _require_text(raw, "fix_commit", path)
        test_paths = _test_paths(raw, path)

    test_command = _require_text(raw, "test_command", path)
    if JUNIT_VARIABLE not in test_command:
        raise CaseRefused(
            f"{path}: test_command does not write to {JUNIT_VARIABLE}, so no "
            f"verdict can be read from it")

    issue = _require_text(raw, "issue", path)
    profiles = _profiles(raw, path)
    overlay = _require_text(raw, "overlay", path)

    return {
        "slug": slug,
        "repo": repo,
        "clone_addr": clone_addr,
        "base_commit": base_commit,
        "fix_commit": fix_commit,
        "test_paths": test_paths,
        "test_command": test_command,
        "issue": issue,
        "profiles": profiles,
        "overlay": overlay,
        "mode": mode,
    }


def load_all(directory) -> list[dict]:
    """Every case manifest in ``directory``, sorted by name, unique slugs.

    Files whose name starts with ``_`` are templates and are skipped, exactly as
    the projects loader skips its own.
    """
    directory = Path(directory)
    cases: list[dict] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        case = load_case(path)
        slug = case["slug"]
        if slug in seen:
            raise CaseRefused(
                f"{path}: duplicate slug {slug!r} (already loaded from {seen[slug]})")
        seen[slug] = path
        cases.append(case)
    return cases


def held_back(case: dict, *, read_ref) -> dict[str, bytes]:
    """The fix commit's test files, read by ref from the imported repository.

    ``read_ref(path, ref)`` reads one file of one ref and must return **bytes**:
    these are a foreign repository's test files, and nothing here reads them as
    text (the hostile-data rule applied to a grader).
    """
    ref = case.get("fix_commit")
    if not isinstance(ref, str) or not ref.strip():
        raise CaseRefused("the case names no fix_commit, so it has no held-back test")
    held: dict[str, bytes] = {}
    for path in case.get("test_paths") or []:
        content = read_ref(path, ref)
        if not isinstance(content, bytes):
            raise CaseRefused(
                f"the held-back test {path} was read as "
                f"{type(content).__name__}, not bytes")
        held[path] = content
    return held


# --- the screening (PART 2) -----------------------------------------------------

#: The sealed Sandbox's labels. The screening is not a Task: it carries no
#: `tomsquad.task` and no `tomsquad.epoch`, so nothing confuses it for one.
_LABELS = {"tomsquad.role": "screen"}


def _identity(deps, name: str) -> str:
    """One Git identity field from the caller's dependency bundle, or ''."""
    value = getattr(deps, name, "") if deps is not None else ""
    return value if isinstance(value, str) else ""


def _clone(clone_url: str, root: Path, *, deps) -> "workspace.Checkout":
    """A full clone of the case's repository, holding the upstream's history.

    The Scheduler's own ``Checkout`` owns the credential path — the token
    travels in the environment of the git command, never in an argv, a URL or a
    file — so this reuses that path rather than inventing a second
    one. Every ref of the repository arrives with the clone, which is how the fix
    commit's test files can be read by ref later.
    """
    root.mkdir(parents=True, exist_ok=True)
    checkout = workspace.Checkout(
        root, clone_url=clone_url,
        username=_identity(deps, "git_user"), token=_identity(deps, "git_token"),
        branch=_SCREEN_BRANCH)
    try:
        checkout._run("clone", "--quiet", clone_url, ".", auth=True)
    except workspace.CheckoutError as error:
        raise CaseRefused(
            f"cannot read the case's repository at {clone_url}: {error}") from error
    return checkout


def _safe_path(path: str) -> None:
    if not isinstance(path, str) or not path or path.startswith("/") \
            or ".." in Path(path).parts:
        raise CaseRefused(f"the case names a test path outside the export: {path!r}")


def _held_from(tree: Path, path: str, ref: str) -> bytes:
    """One fix-commit test file, from a clean export of that commit."""
    _safe_path(path)
    target = Path(tree) / path
    if not target.is_file():
        raise CaseRefused(
            f"the case names test path {path}, which the fix commit {ref} "
            f"does not contain")
    return target.read_bytes()


def _write_held_back(tree: Path, held: dict[str, bytes]) -> None:
    """Write the fix commit's test files into a clean export, at their paths."""
    for path, content in sorted(held.items()):
        _safe_path(path)
        target = Path(tree) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _acceptance(tree, command: str, *, image: str, label: str):
    """Run the command in a fresh sealed Sandbox and keep its JUnit report.

    The same lifecycle the gate runs — create, copy a clean export in, run the
    command with ``TOMSQUAD_JUNIT``, read the report under a host-side deadline,
    destroy on every path — except that the raw report bytes
    are kept, because a case's two reports are its evidence. A report that is
    absent, refused or unparseable is ``None``, and the output says which.
    """
    sandbox = Sandbox.create(image, name=f"tsq-case-{uuid.uuid4().hex[:10]}",
                             labels=_LABELS)
    try:
        sandbox.copy_in(tree)
        result = sandbox.exec(
            "mkdir -p /tmp/tomsquad && export TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml"
            " && " + command, timeout=gates.ACCEPTANCE_TIMEOUT)
        output = result.output
        raw: bytes | None = None
        try:
            raw = sandbox.read_file("/tmp/tomsquad/junit.xml",
                                    deadline=gates.REPORT_READ_TIMEOUT)
        except UnsafeOutput as unsafe:
            output = output + f"\n(the JUnit report is refused: {unsafe})"
        if raw is None:
            output = output + "\n(no JUnit report at /tmp/tomsquad/junit.xml)"
    finally:
        sandbox.destroy()

    summary = None
    if raw is not None:
        try:
            summary = junit.parse(raw)
        except ValueError as error:
            output = output + f"\n(the JUnit report does not parse: {error})"

    debuglog.emit(COMPONENT, "cases.screen.run", label=label,
                  exit_code=result.exit_code,
                  tests=None if summary is None else summary.tests,
                  failures=None if summary is None else summary.failures,
                  errors=None if summary is None else summary.errors)
    debuglog.emit_blob(COMPONENT, "cases.screen.run", "output",
                       output.encode("utf-8"), label=label)
    return gates.AcceptanceRun(result.exit_code, summary, output), raw


def _entry(run: gates.AcceptanceRun, raw: bytes | None) -> dict:
    summary = run.junit
    return {
        "exit_code": run.exit_code,
        "tests": None if summary is None else summary.tests,
        "failures": None if summary is None else summary.failures,
        "errors": None if summary is None else summary.errors,
        "report": raw,
        "output": run.output,
    }


def _counts(run: gates.AcceptanceRun) -> str:
    summary = run.junit
    if summary is None:
        return "no JUnit report"
    return f"{summary.tests} tests/{summary.failures} failures/{summary.errors} errors"


def _reproduced(base: gates.AcceptanceRun, fix: gates.AcceptanceRun) -> tuple[bool, str]:
    """The screening's verdict: red at the base, then green at the fix.

    A case that is green at the base proves nothing (there is nothing to solve),
    and a case that is not green at the fix is a defect to report, never to
    adjust. Either refusal is one sentence naming the transition and both JUnit
    counts.
    """
    both = f"base {_counts(base)}; fix {_counts(fix)}"
    try:
        gates.verdict_red(base)
    except gates.StageFailure:
        return False, f"the case is not red at the base commit ({both})"
    try:
        gates.verdict_green(fix, base.junit.tests)
    except gates.StageFailure:
        return False, f"the case is not green at the fix commit ({both})"
    return True, ""


def screen(clone_url, base_commit, fix_commit, test_paths, test_command, *,
           image, deps) -> dict:
    """Prove one case's own red→green, in a fresh sealed Sandbox per run.

    A clean export of the base commit is made, the fix commit's test files are
    written into it (they are the held-back test), and the case's command runs
    there — which must be **red**. The same command then runs on a clean export
    of the fix commit — which must be **green**. Both raw JUnit reports are
    returned; the caller keeps them.

    ``clone_url`` is an argument so a test can drive this against a local fixture
    repository. ``deps`` supplies the Git identity when the URL is the internal
    Forgejo's; a local fixture needs none.
    """
    for label, sha in (("base_commit", base_commit), ("fix_commit", fix_commit)):
        if not isinstance(sha, str) or not sha.strip():
            raise CaseRefused(f"the screening names no {label}")
    if not isinstance(image, str) or not image:
        raise CaseRefused("the screening names no image")
    if not isinstance(test_command, str) or JUNIT_VARIABLE not in test_command:
        raise CaseRefused(
            f"the test command does not write to {JUNIT_VARIABLE}, so no verdict "
            f"can be read from it")

    work = Path(tempfile.mkdtemp(prefix="tomsquad-screen-"))
    try:
        checkout = _clone(clone_url, work / "repo", deps=deps)
        fix_tree = checkout.export_tree(work / "fix", fix_commit)
        base_tree = checkout.export_tree(work / "base", base_commit)
        held = held_back({"fix_commit": fix_commit, "test_paths": list(test_paths)},
                         read_ref=lambda path, ref: _held_from(fix_tree, path, ref))
        _write_held_back(base_tree, held)

        base_run, base_raw = _acceptance(base_tree, test_command, image=image,
                                         label="base")
        fix_run, fix_raw = _acceptance(fix_tree, test_command, image=image,
                                       label="fix")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    reproduced, refusal = _reproduced(base_run, fix_run)
    debuglog.emit(COMPONENT, "cases.screened", reproduced=reproduced,
                  base_tests=None if base_run.junit is None else base_run.junit.tests,
                  fix_tests=None if fix_run.junit is None else fix_run.junit.tests,
                  refusal=refusal)
    return {
        "clone_url": clone_url,
        "base_commit": base_commit,
        "fix_commit": fix_commit,
        "test_paths": list(test_paths),
        "test_command": test_command,
        "reproduced": reproduced,
        "refusal": refusal,
        "base": _entry(base_run, base_raw),
        "fix": _entry(fix_run, fix_raw),
    }
