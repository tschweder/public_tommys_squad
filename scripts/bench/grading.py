"""grading.py — the hidden checks of one project and wave, without a model.

A wave of an order-driven suite (`orders.py`) is measured by checks no Worker
saw: a checker program with its own case sets, or pytest files run beside the
seed's tests in the original. This module does three things and no more.

- `prepare` builds the tree that is graded — the repository as it was
  delivered, and beside it only the hidden checks of this one wave — and the
  one shell command that runs them and writes a result file.
- `parse` reads that result file into points. The file was written beside the
  code under judgment, so it is hostile data: it is bounded, parsed strictly,
  and a result that does not fit the suite is worth nothing.
- `grade_local` runs the command on this machine, for the trees this
  repository ships. A Target Project's tree is graded by the same `prepare`
  and `parse` with the command run in a sealed Sandbox, never by
  `grade_local`.
- `grade_sealed` is that run: a fresh Sandbox with no network, the prepared
  tree copied in, the command, the result file read back as data, and the
  Sandbox destroyed on every path.

Points are the suite's: a wave's maximum is what `suite.yaml` states, whatever
the result file says, so hidden checks that did not run cost their points.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from agentctl import junit
from scripts.bench.suite import SuiteError

#: The variable the command writes its result file to. For pytest hidden
#: checks the command changes its directory first, so the value is absolute.
RESULT_ENV = "BENCH_RESULT"
#: Where the result file is written inside a Sandbox: the tmpfs the gates'
#: own reports use, outside the tree that is graded.
SEALED_RESULT = "/tmp/tomsquad/bench-result"
#: How long the hidden checks of one wave may run in a Sandbox, in seconds.
SEALED_TIMEOUT = 900
#: A result file past this size is refused unread.
MAX_BYTES = junit.MAX_BYTES
#: Where the graded tree keeps the tests the repository delivered, for a check
#: that must read one of them.
DELIVERED_TESTS = "tests_as_delivered"

_SKIPPED = (".git", "__pycache__", ".pytest_cache")
#: The two names a checker gives its case sets in its result.
_SET_KEYS = ("sets", "saetze")


@dataclass(frozen=True)
class Prepared:
    tree: Path      # the working directory the command runs in
    command: str    # one shell command; it writes its result to $BENCH_RESULT
    kind: str       # the kind of the wave's hidden checks


# --- the tree that is graded ----------------------------------------------

def _copy(source: Path, dest: Path) -> None:
    """Copy a directory's regular files, and nothing else.

    A link or a special file is left out, never followed: a delivered tree is
    data, and a link in it must not make the grading read another place. What
    a version control system or a test run left behind is left out too.
    """
    for root, directories, names in os.walk(source, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if name not in _SKIPPED and not os.path.islink(os.path.join(root, name)))
        target = dest / os.path.relpath(root, source)
        target.mkdir(parents=True, exist_ok=True)
        for name in sorted(names):
            path = Path(root) / name
            if name in _SKIPPED or path.is_symlink() or not path.is_file():
                continue
            shutil.copy(path, target / name)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def materialise(hidden, dest: Path) -> Path:
    """A checker's whole directory as it was frozen, written to ``dest``.

    Most checkers keep their case sets as files of the suite. One whose sets
    are hundreds of small files keeps only the generator that wrote them
    (`cases: generated` in `suite.yaml`): the generator is run here, in a copy,
    and writes the same sets again, byte for byte — the suite's model-free test
    compares the result with the hash of the original.
    """
    dest = Path(dest)
    _copy(hidden.directory, dest)
    if hidden.generated:
        env = {"PATH": os.pathsep.join([str(Path(sys.executable).parent),
                                        "/usr/local/bin", "/usr/bin", "/bin"]),
               "PYTHONDONTWRITEBYTECODE": "1"}
        ran = subprocess.run([sys.executable, str(dest / "gen.py")], cwd=dest,
                             env=env, stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=300)
        if ran.returncode != 0:
            said = ran.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise SuiteError(f"the generator {hidden.directory / 'gen.py'} ended"
                             f" with {ran.returncode}: {said}")
    return dest


def tree_sha256(directory: Path) -> str:
    """One hash over every file of a directory: its path and its content."""
    digest = hashlib.sha256()
    for path in sorted(entry for entry in Path(directory).rglob("*")
                       if entry.is_file() and not set(_SKIPPED) & set(entry.parts)):
        digest.update(path.relative_to(directory).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def check_cases(hidden, number: int, checker: Path) -> None:
    """Refuse case sets the generator wrote that are not the recorded ones.

    A generator's output can rest on the interpreter that runs it. The sets of
    a wave are therefore hashed every time they are generated and compared
    with the hash of the sets of 2026-12-14 that the suite records: on a
    mismatch nothing is graded, because points from other cases would not
    compare with any other run.
    """
    found = tree_sha256(Path(checker) / f"welle{number}")
    if found != hidden.cases_sha256:
        raise SuiteError(
            f"the case sets {hidden.directory.parent.name}/welle{number} the"
            f" generator wrote here are not the recorded ones (sha256 {found},"
            f" recorded {hidden.cases_sha256}): the wave is not graded")


def prepare(project, wave, repo: Path, dest: Path) -> Prepared:
    """Build under ``dest`` the tree that is graded, and name the command.

    ``repo`` is the repository as it was delivered and is only read. The
    command runs with ``dest`` as its working directory and writes its result
    to ``$BENCH_RESULT``.

    A checker's tree is ``repo/`` and ``pruefer/`` with `check.py` and the case
    sets of this wave alone: no Reference Solution, no generator and no other
    wave's cases are near the code under judgment. Case sets the suite
    generates are written by the generator first (`materialise`).

    For pytest hidden checks the repository's own ``tests/`` is moved to
    ``repo/tests_as_delivered/`` — kept, so a check of an Expected Refusal can
    read the test file that was delivered — the seed's tests in the original
    are written to ``repo/tests/``, and each hidden file beside them as
    ``test_hidden_<name>.py``.
    """
    repo, dest = Path(repo), Path(dest)
    if not repo.is_dir():
        raise SuiteError(f"{repo} is not a repository's directory")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise SuiteError(f"{dest} is not an empty directory")
    hidden = wave.hidden
    tree = dest / "repo"
    _copy(repo, tree)
    if hidden.kind == "checker":
        checker = dest / "pruefer"
        checker.mkdir()
        shutil.copy(hidden.directory / "check.py", checker / "check.py")
        with tempfile.TemporaryDirectory(prefix="bench-cases-") as tmp:
            whole = (materialise(hidden, Path(tmp) / "pruefer") if hidden.generated
                     else hidden.directory)
            if hidden.generated:
                check_cases(hidden, wave.number, whole)
            _copy(whole / f"welle{wave.number}", checker / f"welle{wave.number}")
        command = (f"python3 pruefer/check.py --welle {wave.number} --repo repo"
                   f" --json \"${RESULT_ENV}\"")
        return Prepared(tree=dest, command=command, kind=hidden.kind)

    tests = tree / "tests"
    delivered = tree / DELIVERED_TESTS
    # A delivered tree that already holds this name is not believed: what is
    # read there afterwards is the tests/ directory it really had, or nothing.
    _remove(delivered)
    if tests.is_dir():
        tests.rename(delivered)
    else:
        _remove(tests)
    _copy(hidden.seed_tests, tests)
    for stem, _points in hidden.files:
        shutil.copy(hidden.directory / f"{stem}.py",
                    tests / f"test_hidden_{stem}.py")
    command = (f"cd repo && python3 -m pytest -q -p no:cacheprovider"
               f" --junitxml=\"${RESULT_ENV}\" tests")
    return Prepared(tree=dest, command=command, kind=hidden.kind)


# --- the result file --------------------------------------------------------

def read_result(path: Path) -> bytes | None:
    """The result file's bytes, at most one past the bound; ``None`` when the
    command wrote none. A link is not a result file."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    with open(path, "rb") as handle:
        return handle.read(MAX_BYTES + 1)


def _whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _checker(raw: bytes, wave) -> tuple:
    """``(points, sets)`` of a checker's result, or ValueError saying why it
    is refused."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except RecursionError:
        raise ValueError("the result is nested too deeply to read") from None
    except ValueError as error:
        raise ValueError(f"the result is not JSON: {error}") from None
    if not isinstance(data, dict):
        raise ValueError("the result is not a mapping")
    if data.get("welle") != wave.number or isinstance(data.get("welle"), bool):
        raise ValueError(f"the result is not of wave {wave.number}")
    total = data.get("total")
    if (not isinstance(total, dict) or not _whole(total.get("score"))
            or not _whole(total.get("max_score"))):
        raise ValueError("the result names no total score")
    if total["max_score"] != wave.hidden.points:
        raise ValueError(f"the result says the most is {total['max_score']} points,"
                         f" the suite says {wave.hidden.points}")
    listed = next((data[key] for key in _SET_KEYS if key in data), None)
    if not isinstance(listed, dict) or not listed:
        raise ValueError("the result names no case set")
    sets = {}
    for name, entry in listed.items():
        if (not isinstance(name, str) or not isinstance(entry, dict)
                or not _whole(entry.get("score")) or not _whole(entry.get("max_score"))
                or not 0 <= entry["score"] <= entry["max_score"]):
            raise ValueError("the result names a case set without its score")
        sets[name] = {"points": entry["score"], "max_points": entry["max_score"]}
    if (sum(entry["points"] for entry in sets.values()) != total["score"]
            or sum(entry["max_points"] for entry in sets.values()) != total["max_score"]):
        raise ValueError("the result's case sets do not add up to its total")
    return total["score"], sets


def _hidden_file(test: str, stems) -> str | None:
    """The hidden file a test of the report belongs to, or ``None`` for one of
    the seed's tests.

    A test is ``classname::name``. pytest names a test by its module, and a
    file it could not collect by an empty class name and the module as the
    test's name, so both are looked at; a part must be the file's whole name.
    """
    classname, _, name = test.partition("::")
    parts = (classname or name.split("#", 1)[0]).replace("/", ".").split(".")
    for stem in stems:
        if f"test_hidden_{stem}" in parts:
            return stem
    return None


def _pytest(raw: bytes, wave) -> tuple:
    """``(points, sets, seed tests, notes)`` of a JUnit report, or ValueError
    saying why it is refused."""
    ends = junit.cases(raw)
    stems = [stem for stem, _ in wave.hidden.files]
    ran = {stem: {"passed": 0, "total": 0, "failed": []} for stem in stems}
    seed = {"passed": 0, "total": 0, "failed": []}
    for test, end in ends.items():
        stem = _hidden_file(test, stems)
        entry = seed if stem is None else ran[stem]
        entry["total"] += 1
        if end == "passed":
            entry["passed"] += 1
        else:
            entry["failed"].append(test)
    sets, notes = {}, []
    for stem, stated in wave.hidden.files:
        if ran[stem]["total"] != stated:
            notes.append(f"the hidden file {stem} ran {ran[stem]['total']} checks,"
                         f" the suite states {stated}")
        sets[stem] = {"points": min(ran[stem]["passed"], stated),
                      "max_points": stated, "failed": sorted(ran[stem]["failed"])}
    seed["failed"] = sorted(seed["failed"])
    return sum(entry["points"] for entry in sets.values()), sets, seed, notes


def parse(project, wave, raw: bytes | None, *, note: str = "") -> dict:
    """The points of one project and wave, from the result file's bytes.

    ``max_points`` is always what the suite states for the wave, so a hidden
    file that could not be collected still counts in the maximum. ``passed`` is
    true when every point was reached. ``sets`` holds the points of each case
    set or hidden file, ``seed_tests`` how the seed's tests in the original
    ended (``None`` for a checker), and ``refusals`` whether the checks of each
    Expected Refusal hold. ``note`` is the caller's remark with the reason a
    result was refused, if one was.

    A result that is missing, too large, not readable, or that does not fit
    the suite — a checker's result that names another maximum — is worth no
    points, and the note says why.
    """
    hidden = wave.hidden
    notes = [note] if note else []
    points, seed = 0, None
    sets = {stem: {"points": 0, "max_points": stated, "failed": []}
            for stem, stated in hidden.files}
    try:
        if raw is None:
            raise ValueError("the hidden checks wrote no result")
        if len(raw) > MAX_BYTES:
            raise ValueError(f"the result is larger than {MAX_BYTES} bytes")
        if hidden.kind == "checker":
            points, sets = _checker(raw, wave)
        else:
            points, sets, seed, found = _pytest(raw, wave)
            notes.extend(found)
    except ValueError as refused:
        notes.append(f"refused: {refused}")
    points = max(0, min(points, hidden.points))
    refusals = {}
    for refusal in wave.refusals:
        entry = sets[refusal.hidden]
        refusals[refusal.key] = {"passed": entry["points"],
                                 "total": entry["max_points"],
                                 "hold": entry["points"] == entry["max_points"]}
    return {"project": project.key, "wave": wave.number, "points": points,
            "max_points": hidden.points, "passed": points == hidden.points,
            "sets": sets, "seed_tests": seed, "refusals": refusals,
            "note": "; ".join(notes)}


# --- a local run, for the trees this repository ships -----------------------------

def grade_local(project, wave, repo: Path, *, timeout: int = 600) -> dict:
    """Grade ``repo`` on this machine: prepare, run the command, parse.

    This is for the trees this repository ships — a seed, a Reference Solution
    — and it is what the model-free proof of a suite runs. The command starts
    the code of ``repo`` as an ordinary process of this machine, with no
    Sandbox around it, so a Target Project's tree is never graded this way:
    its command runs in a sealed Sandbox, and only `prepare` and `parse` are
    shared.
    """
    with tempfile.TemporaryDirectory(prefix="bench-grade-") as tmp:
        prepared = prepare(project, wave, Path(repo), Path(tmp) / "work")
        result = Path(tmp) / "result"
        env = {"PATH": os.pathsep.join([str(Path(sys.executable).parent),
                                        "/usr/local/bin", "/usr/bin", "/bin"]),
               "PYTHONDONTWRITEBYTECODE": "1", RESULT_ENV: str(result)}
        process = subprocess.Popen(
            ["sh", "-c", prepared.command], cwd=prepared.tree, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True)
        note = ""
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # The command may have started processes of its own; they end with it.
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
            note = f"the hidden checks did not end within {timeout} seconds"
        raw = read_result(result)
        if raw is None and not note:
            said = output.decode("utf-8", errors="replace").strip()[-400:]
            note = f"the command ended with {process.returncode}: {said}"
        return parse(project, wave, raw, note=note)


# --- a sealed run, for what a run delivered ------------------------------------------

def grade_sealed(project, wave, repo: Path, *, image: str, sandbox) -> dict:
    """Grade ``repo`` — a Target Project's tree — in a fresh sealed Sandbox.

    ``sandbox(image, label)`` creates the Sandbox; the caller hands in the
    deployment's own. The prepared tree is copied in, the command runs with
    the Sandbox's workspace as its working directory, and the result file is
    read back through the Sandbox's own bounded read, which refuses a link or
    a special file by name. The Sandbox is destroyed on every path, a raised
    exception included.

    The hidden checks run in the same Sandbox as the code they judge, as they
    did on 2026-12-14, so that code could write the result file itself. What
    `parse` does about it: a result that names another maximum than the
    suite's is worth nothing, and no result is worth more than the suite's
    points.
    """
    with tempfile.TemporaryDirectory(prefix="bench-grade-") as tmp:
        prepared = prepare(project, wave, Path(repo), Path(tmp) / "work")
        box = sandbox(image, f"tsq-bench-{project.key}-w{wave.number}-"
                             f"{os.urandom(4).hex()}")
        raw, note = None, ""
        try:
            box.copy_in(prepared.tree)
            ran = box.exec(
                f"mkdir -p /tmp/tomsquad && export {RESULT_ENV}={SEALED_RESULT}"
                f" && cd /workspace && {prepared.command}", timeout=SEALED_TIMEOUT)
            try:
                raw = box.read_file(SEALED_RESULT)
            except Exception as refused:  # hostile output is a result, not a crash
                note = f"the result file is refused: {refused}"
            if raw is None and not note:
                note = ("the hidden checks did not end in time"
                        if getattr(ran, "timed_out", False)
                        else f"the command ended with {ran.exit_code} and wrote"
                             f" no result")
        finally:
            box.destroy()
        return parse(project, wave, raw, note=note)
