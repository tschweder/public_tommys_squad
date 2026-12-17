"""gates.py — the Stage gates.

The gates are the only reason to trust anything a Worker produced. They run
OUTSIDE the Worker process, on the Scheduler's side, and read only facts the
Scheduler gathered itself:

  - the change list the Scheduler computed in its **own checkout**, against the
    commit the Worker started from — never `git status` in a directory the
    Worker wrote to, so a Worker that committed its own work changes nothing;
  - a tree the Scheduler exported itself from the commit under judgment;
  - the Acceptance Command run in a **fresh Sandbox** on that clean export, read
    through the JUnit report it must write — never an exit code on its own.

The Worker is never asked to certify its own work, and a verdict is computed
from facts, never from anything a model says about its own work.

**After a test Worker — red.** Its changes stay inside its paths; every new test
file parses; the report records at least one test and at least one failure or
error. A test that passes before any implementation exists asserts nothing,
so green is a failure in this Stage. When it passes, its test files
freeze.

**After each implementation Worker.** Its changes stay inside its paths; no
frozen file differs from its recorded hash; no protected runner-configuration
path changed. After the **last** implementation Worker the Task must be
**green**: exit zero, no failures, no errors, and no fewer tests than the red
run recorded. When the project names a file cap, a diff larger than it fails
with the gate ``size`` — the test Stage is not capped.

**After the report Stage.** No tracked file changed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import shlex
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from agentctl import debuglog, junit
from agentctl.sandbox import Limits, Sandbox, UnsafeOutput, _correlation

COMPONENT = "gates"

# The Acceptance Command's budget. The Worker's own timeout is the
# profile's; the Scheduler gives the command a separate, fixed one.
ACCEPTANCE_TIMEOUT = 600

#: The report read's own bound, inside the gate's lifecycle. The
#: command is bounded by the caller's ``timeout``; this bounds the read of what
#: the command left behind, so the whole gate — create, copy in, run, read,
#: destroy — has a bound at every step and its Sandbox is destroyed on every
#: path. A report in the Sandbox's tmpfs is read in milliseconds,
#: so this only ever fires on a path that has stopped answering.
REPORT_READ_TIMEOUT = 30


class StageFailure(RuntimeError):
    """A Worker exited non-zero, or a gate failed — the Task ends here.

    ``facts`` carries the Failure Report fields the Scheduler already holds
    (``gate`` and ``detail``, and whatever else the gate saw). Empty when the
    failure is the Scheduler's own (a profile/stage mismatch), in which case the
    report reads `—`.
    """

    def __init__(self, message: str, facts: dict | None = None):
        super().__init__(message)
        self.facts = facts or {}


# --- gate evidence: the Scheduler's own facts -----------
#
# The pure checks emit nothing: the Scheduler records every verdict it draws
# from them as `scheduler.gate`. Only `check_parse` and `run_acceptance`, which
# own a Sandbox, emit.

PARSE_TIMEOUT = 120
_PARSE_COMMANDS = {
    ".py": "python3 -m py_compile",
    ".js": "node --check",
    ".mjs": "node --check",
    ".cjs": "node --check",
}


def _sized(limits) -> dict:
    """``Sandbox.create``'s ``limits`` argument, only when a caller gave one.

    A gate that was handed no limits creates its Sandbox exactly as it always
    did — with no ``limits`` argument at all, so the contract's own defaults
    apply and nothing here restates them.
    """
    return {} if limits is None else {"limits": limits}


@dataclass(frozen=True)
class AcceptanceRun:
    """The Scheduler's own acceptance run: its exit code, its report, its output."""

    exit_code: int
    junit: "junit.JUnitSummary | None"
    output: str
    # The report as the command wrote it, when there was one this parser
    # accepted — the bytes an Evidence Package keeps and a verifier re-reads.
    report: bytes | None = None


def _failure(gate: str, detail: str, message: str) -> StageFailure:
    """A StageFailure carrying the gate that failed and the detail it saw."""
    return StageFailure(message, {"gate": gate, "detail": detail})


def matches(path: str, pattern: str) -> bool:
    """Whether a path matches a pattern, with two conveniences.

    fnmatchcase on the whole path, so nothing is guessed about a separator; a
    pattern ending in "/" is a directory prefix; and a pattern starting with
    "**/" also matches the path without that prefix, which is how
    `**/conftest.py` protects a root-level `conftest.py`.
    """
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if pattern.startswith("**/"):
        return (fnmatch.fnmatchcase(path, pattern)
                or fnmatch.fnmatchcase(path, pattern[3:]))
    return fnmatch.fnmatchcase(path, pattern)


def check_paths(changes, allowed, *, protected=(), permitted=()) -> None:
    """Every changed path must be allowed, and none may be protected.

    `changes` are `(status, path)` pairs from `Checkout.changes()` — the
    Scheduler's own diff against the commit the Worker started from.

    `permitted` are the Protected Paths the owner's approval of this Task
    names (a `protected` Task's, and nobody else's): a changed path one of
    them matches is not refused for being protected. It must still be allowed.
    """
    allowed = tuple(allowed)
    protected = tuple(protected)
    permitted = tuple(permitted)
    for status, path in changes:
        if not any(matches(path, pattern) for pattern in allowed):
            raise _failure(
                "paths", path,
                f"{status} {path}: outside the paths this Worker may change")
        if any(matches(path, entry) for entry in permitted):
            continue
        if any(matches(path, pattern) for pattern in protected):
            raise _failure(
                "protected", path,
                f"{status} {path}: a protected runner-configuration path")


def check_named(changes, names, *, protected=()) -> None:
    """Every changed path is one of ``names``, by exact path, and none protected.

    The path gate of a Worker given files by name — the docs Worker's units —
    where a name is a path and never a pattern: a ``*`` in it matches nothing
    but itself.
    """
    names = set(names)
    protected = tuple(protected)
    for status, path in changes:
        if path not in names:
            raise _failure(
                "paths", path,
                f"{status} {path}: outside the paths this Worker may change")
        if any(matches(path, pattern) for pattern in protected):
            raise _failure(
                "protected", path,
                f"{status} {path}: a protected runner-configuration path")


def check_frozen(tree, frozen) -> None:
    """Every frozen file exists under `tree` with its recorded hash.

    `frozen` is the queue's insert-only record, `{path: sha256}`.
    """
    root = Path(tree)
    for path, recorded in sorted(dict(frozen).items()):
        file = root / path
        if not file.is_file():
            raise _failure("frozen", path, f"the frozen file {path} is missing")
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        if digest != recorded:
            raise _failure("frozen", path,
                           f"the frozen file {path} changed since it was frozen")


def _parse_command(path: str) -> str | None:
    """The syntax-check command for a path, or None when it has no toolchain."""
    command = _PARSE_COMMANDS.get(Path(path).suffix)
    return f"{command} {shlex.quote(path)}" if command else None


def check_parse(tree, files, *, image, labels, limits: Limits | None = None) -> None:
    """Every file a toolchain knows must parse, in a fresh Sandbox.

    One Sandbox holds the tree; a file it cannot parse fails the gate, naming
    the file and the command's output. Files no toolchain parses are not
    checked — that is not the same as being checked and passing.
    """
    targets = [path for path in files if _parse_command(path)]
    if not targets:
        debuglog.emit(COMPONENT, "gate.parse", files=[], passed=True, **_correlation(labels))
        return
    sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                             labels=labels, **_sized(limits))
    try:
        sandbox.copy_in(tree)
        for path in targets:
            result = sandbox.exec(_parse_command(path), timeout=PARSE_TIMEOUT)
            if result.exit_code != 0:
                debuglog.emit(COMPONENT, "gate.parse", files=targets, passed=False,
                              **_correlation(labels))
                debuglog.emit_blob(COMPONENT, "gate.parse", "output",
                                   result.output.encode("utf-8"), **_correlation(labels))
                raise _failure("parse", path,
                               f"{path} does not parse: {result.output.strip()}")
        debuglog.emit(COMPONENT, "gate.parse", files=targets, passed=True,
                      **_correlation(labels))
    finally:
        sandbox.destroy()


def stand_in_absent(tree, command) -> list:
    """Write, empty, each Python file the Acceptance Command names that ``tree``
    does not hold; return their paths.

    The base run is the Acceptance Command on the base commit, and a Task that
    adds a test file names it there before it exists. pytest given a path
    that is not there collects nothing at all, so every test of the other files
    it names looked new and green before the implementation (Task 116 of
    2026-12-13: an empty base report, and 91 existing tests refused as "passed
    before the implementation exists"). An empty file collects no test, and
    the files that were there are read as they were.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    made = []
    for word in words:
        path = word.split("::", 1)[0]
        if (word.startswith("-") or "$" in word or "=" in word
                or not path.endswith(".py") or path.startswith("/")
                or ".." in Path(path).parts):
            continue
        target = Path(tree) / path
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
        made.append(path)
    return made


def put_over(tree, contents) -> list:
    """Write each of ``contents`` — ``{path: bytes}`` — into ``tree``, over
    whatever stands there; return the paths written.

    How the proof run is prepared: the export of the green commit, with the
    base commit's version of the test files put over it, so the tests that
    were there run unchanged against the new implementation. ``tree`` is the
    Scheduler's own export and the paths are a commit's own; one that leads
    out of the tree, or has no content, is left out.
    """
    root = Path(tree)
    written = []
    for path, data in sorted(dict(contents).items()):
        if data is None or path.startswith("/") or ".." in Path(path).parts:
            continue
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            # What the base commit holds as a file, the green commit holds as
            # a directory: the base commit's file is what the retired tests ran.
            shutil.rmtree(target)
        target.write_bytes(data)
        written.append(path)
    return written


def run_acceptance(tree, command, *, image, labels,
                   timeout: int = ACCEPTANCE_TIMEOUT,
                   limits: Limits | None = None) -> AcceptanceRun:
    """Run the Acceptance Command in a fresh Sandbox on a clean export.

    The report path is `/tmp/tomsquad/junit.xml`, exported as `TOMSQUAD_JUNIT`,
    which is also where the Worker's own run writes it — but only this
    run counts. A report that is absent, refused or unparseable is `None`, and
    the output says which.

    The whole lifecycle is bounded: the command by the
    caller's ``timeout``, the report read that follows it by
    :data:`REPORT_READ_TIMEOUT`, and the Sandbox is destroyed on every path. The
    report path is written by the code under judgment, so a path that never
    answers — a FIFO with no writer, or one swapped in after the command ran —
    ends the gate instead of holding it open for ever.
    """
    started = time.monotonic()
    sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                             labels=labels, **_sized(limits))
    correlation = _correlation(labels)
    try:
        sandbox.copy_in(tree)
        result = sandbox.exec(
            "mkdir -p /tmp/tomsquad && export TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml"
            " && " + command, timeout=timeout)
        output = result.output
        summary, note, raw = _read_report(sandbox, deadline=REPORT_READ_TIMEOUT)
        if note:
            output = output + "\n" + note
    finally:
        sandbox.destroy()
    duration_ms = int((time.monotonic() - started) * 1000)
    debuglog.emit(COMPONENT, "gate.acceptance", exit_code=result.exit_code,
                  tests=None if summary is None else summary.tests,
                  failures=None if summary is None else summary.failures,
                  errors=None if summary is None else summary.errors,
                  duration_ms=duration_ms, **correlation)
    debuglog.emit_blob(COMPONENT, "gate.acceptance", "output",
                       output.encode("utf-8"), **correlation)
    return AcceptanceRun(result.exit_code, summary, output, raw)


def _read_report(sandbox, *, deadline: float = REPORT_READ_TIMEOUT
                 ) -> tuple["junit.JUnitSummary | None", str, bytes | None]:
    """The report as a summary, the line saying why there is none, and its bytes.

    The read is bounded: the path was written by the code under
    judgment, and a path that never answers must not hold the gate past its
    lifecycle. A refusal is a note and never a pass — no summary means the
    verdict paths below already refuse green. The bytes are returned only with
    a summary: a report this parser refused is nobody's evidence.
    """
    try:
        raw = sandbox.read_file("/tmp/tomsquad/junit.xml", deadline=deadline)
    except UnsafeOutput as unsafe:
        return None, f"(the JUnit report is refused: {unsafe})", None
    if raw is None:
        return None, "(no JUnit report at /tmp/tomsquad/junit.xml)", None
    try:
        return junit.parse(raw), "", raw
    except ValueError as error:
        return None, f"(the JUnit report does not parse: {error})", None


# What a run says when it reached for the network and there was none: the
# resolver, the socket and the clients' own words. A Sandbox has no network, so
# any of these in a failing run means the run needs something it cannot have.
_NETWORK = re.compile(
    r"Temporary failure in name resolution|Name or service not known"
    r"|nodename nor servname|No address associated with hostname"
    r"|Network is unreachable|getaddrinfo|Could not resolve host"
    r"|Failed to establish a new connection|Connection refused"
    r"|NewConnectionError|EAI_AGAIN|ENOTFOUND|ENETUNREACH|ECONNREFUSED")


def network_need(run: AcceptanceRun) -> str | None:
    """The first line of a run's output or report that says it needed the network."""
    report = (run.report or b"").decode("utf-8", errors="replace")
    for text in (run.output or "", report):
        for line in text.splitlines():
            if _NETWORK.search(line):
                return line.strip()
    return None


def check_offline(run: AcceptanceRun) -> None:
    """The gate ``offline``: a run that failed for want of the network proves nothing.

    A red run whose tests fail because they cannot reach a host is not a
    proof that the implementation is missing, and a green run that fails so is
    not the implementation's fault: both are refused with the line that says so.
    """
    line = network_need(run)
    if line is not None:
        raise _failure("offline", line,
                       f"the run needs the network, and the Sandbox has none: {line}")


def verdict_red(run: AcceptanceRun) -> bool:
    """The red verdict: at least one test, and at least one failure or error.

    The exit code is not consulted: a suite that exits non-zero without a
    report proves nothing, and a test that passes before any implementation
    exists is a test that asserts nothing. Returns True, or raises.
    """
    summary = run.junit
    if summary is None:
        raise _failure("red", "no JUnit report",
                       "the test run produced no JUnit report to read")
    if summary.tests < 1:
        raise _failure("red", f"tests {summary.tests}",
                       "the test run has no tests")
    if summary.failures + summary.errors < 1:
        raise _failure("red", "no failures and no errors",
                       "every test passed before the implementation exists")
    return True


def verdict_green(run: AcceptanceRun, red_tests: int, *, red_skipped: int = 0,
                  max_new_skips: int | None = None) -> bool:
    """The green verdict: a clean run of at least as many tests as red had.

    Exit zero, no failures, no errors, at least one test, and no fewer tests
    than the red run — so a retry cannot quietly shrink the suite. Returns
    True, or raises.

    ``max_new_skips`` is the project's own bound (the setting
    ``gates.green.max_new_skips``) and it only ever **adds** a condition: with
    it, a run that skipped more than the red run did plus the bound is refused
    — "no more skipped tests than the red run", at zero.
    Without it the skipped count is not read, exactly as before.
    """
    if run.exit_code != 0:
        raise _failure("green", f"exit code {run.exit_code}",
                       f"the Acceptance Command exited {run.exit_code}")
    summary = run.junit
    if summary is None:
        raise _failure("green", "no JUnit report",
                       "the run produced no JUnit report to read")
    if summary.failures or summary.errors:
        raise _failure("green", f"{summary.failures} failures, {summary.errors} errors",
                       "the run has failing tests")
    if summary.tests < 1:
        raise _failure("green", "tests 0", "the run has no tests")
    if summary.tests < red_tests:
        raise _failure("green", f"tests {summary.tests} < red {red_tests}",
                       f"the run has fewer tests ({summary.tests}) than the "
                       f"red run did ({red_tests})")
    if max_new_skips is not None and summary.skipped > red_skipped + max_new_skips:
        raise _failure("green",
                       f"skipped {summary.skipped} > red {red_skipped} + {max_new_skips}",
                       f"the run skipped {summary.skipped} tests, more than the red"
                       f" run's {red_skipped} plus the {max_new_skips} this project"
                       f" allows")
    return True


#: How much of a project gate's output its refusal keeps. The whole output goes
#: to the debug sink as a blob; this is what the Failure Report quotes.
CHECK_OUTPUT_TAIL = 2000


def run_check(tree, check, *, image, labels, limits: Limits | None = None) -> None:
    """Run one of a project's own gates in a fresh Sandbox, or refuse.

    ``check`` is one entry of the project's ``gates.checks``: a name, a command
    and a timeout. It is run the way the Acceptance Command is — a new Sandbox
    from the project's Worker image, no network, a clean export of the commit
    under judgment, destroyed on every path — and the verdict is the exit code
    of the Scheduler's own run and nothing a model said. Exit zero passes;
    anything else, a timeout included, refuses with the gate ``check:<name>``
    and the end of the command's output as its evidence.
    """
    name, timeout = check["name"], check["timeout"]
    gate = f"check:{name}"
    correlation = _correlation(labels)
    started = time.monotonic()
    sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                             labels=labels, **_sized(limits))
    try:
        sandbox.copy_in(tree)
        result = sandbox.exec(check["command"], timeout=timeout)
    finally:
        sandbox.destroy()
    passed = result.exit_code == 0 and not result.timed_out
    debuglog.emit(COMPONENT, "gate.check", check=name, exit_code=result.exit_code,
                  timed_out=result.timed_out, passed=passed,
                  duration_ms=int((time.monotonic() - started) * 1000), **correlation)
    debuglog.emit_blob(COMPONENT, "gate.check", "output",
                       result.output.encode("utf-8"), **correlation)
    if passed:
        return
    why = (f"timed out after {timeout}s" if result.timed_out
           else f"exited {result.exit_code}")
    # The refusal names the command: a gate that only says "exited 1" tells
    # neither the next attempt nor the human what the project asked for.
    tail = result.output.strip()[-CHECK_OUTPUT_TAIL:] or "(the command printed nothing)"
    raise StageFailure(
        f"the project's gate {name} {why}",
        {"gate": gate, "detail": f"{why} — {check['command']}",
         "output": f"$ {check['command']}\n{tail}"})


def check_untouched(changes, pattern: str) -> None:
    """A refactor changes no test file: none of `changes` matches `pattern`."""
    touched = [path for _status, path in changes if re.search(pattern, path)]
    if touched:
        raise _failure(
            "tests", f"{', '.join(touched[:5])} — a refactor changes no test file",
            f"{touched[0]}: a test file, and a refactor changes none")


def run_listing(tree, command, *, image, labels, timeout: int = 300,
                limits: Limits | None = None) -> str | None:
    """What a project's own command prints for one tree, or ``None``.

    The command of ``gates.interface.command``, run like any gate: a fresh
    Sandbox from the Worker image, no network, a clean export, destroyed on
    every path. Its output is data to compare, never a verdict; a command that
    failed or timed out answers ``None``.
    """
    sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                             labels=labels, **_sized(limits))
    try:
        sandbox.copy_in(tree)
        result = sandbox.exec(command, timeout=timeout)
    finally:
        sandbox.destroy()
    debuglog.emit(COMPONENT, "gate.listing", exit_code=result.exit_code,
                  timed_out=result.timed_out, **_correlation(labels))
    if result.exit_code != 0 or result.timed_out:
        return None
    return result.output


def check_report(changes) -> None:
    """The report Stage may add files; it may never change a tracked one."""
    for status, path in changes:
        if status in ("M", "D"):
            raise _failure("report", path,
                           f"the report Stage changed a tracked file: {status} {path}")


# --- the project's own file cap -------------------------
#
# A project file may name `max_changed_files`. It is deliberately not
# a rule for every project: absent or null is no limit, and every project that
# sets none is in that state. The check reads the same change list
# every other gate reads — the Scheduler's own diff against the commit the
# attempt started from — and it is pure like the others: it owns no Sandbox, no
# database and no model.

#: How many of the refused attempt's paths the gate's own record keeps. Enough to
#: read the shape of the diff, never the whole thing: the count and the limit are
#: the decision, and the ten files are what the human opens the draft to see.
SIZE_PATHS = 10


def check_size(changes, limit) -> None:
    """An implementation attempt may change at most ``limit`` files.

    ``limit`` is the project's own ``max_changed_files`` — an int >= 1, or
    ``None`` for no limit, in which case this returns at once and the attempt is
    judged without it. Over the limit the attempt fails with
    the gate ``size``: the count and the limit in one sentence, and the first
    :data:`SIZE_PATHS` changed paths for the record. The refusal is an ordinary
    failed attempt — no lifecycle state is added — and the draft pull
    request carrying its Failure Report *is* the question the human answers with
    requeue or cancel.
    """
    if limit is None:
        return
    changes = list(changes)
    changed = len(changes)
    if changed <= limit:
        return
    detail = (f"the attempt changed {changed} files and the project allows at "
              f"most {limit}")
    raise StageFailure(detail, {
        "gate": "size",
        "detail": detail,
        "limit": int(limit),
        "changed": changed,
        "paths": list(changes[:SIZE_PATHS]),
    })
