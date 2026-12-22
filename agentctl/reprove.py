"""agentctl/reprove.py — the merge queue: a proof, renewed on today's default branch.

A Task's Evidence Package proves its branch on one base commit. When another
pull request is merged first, the default branch is no longer that commit, and
what would actually be merged — this branch *on top of the new default branch* —
is something nobody ran. The merge queue runs it.

The human asks (``queue.request_proof``, the panel's **Prove on main**); the
builder's ``Prover`` takes the requests one at a time, oldest first, so no two
proofs race for the same default branch. For one request it:

1. reads the Task's last green Evidence Package — the proof being renewed;
2. clones the repository and replays the Task's commits, in order, onto the
   default branch's head (a cherry-pick of the proven range: the same commits,
   new parents);
3. runs every gate again on the replayed commits, **with no model**: the path
   and protected gates on each position's new diff, the frozen hashes, the base
   run, the red run on the test commit with its matrix and criteria trace, the
   green run on the implementation commit, its repetitions, the green
   matrix and the proof run of the tests the Task retired;
4. seals a new Evidence Package — ``…-e<epoch>-p<n>`` — whose ``previous``
   names the root of the one it renews.

If everything holds, the replayed branch is pushed (compare-and-set against the
head that was proven before), the pull request's body gains the new root, and
the Task stays ``reviewing`` with its new base and head. If a commit does not
apply, or a gate refuses, nothing is pushed: the Task moves to
``needs_rebase`` with the reason, the pull request says why, and the package of
the failed proof is kept. The human then requeues the Task — a new execution
from today's default branch — or cancels it.

The queue never merges. It shows the human that the pull request is proven on
the default branch as it is now; a proof is again only as current as that
branch, and the panel shows which commit each proof is for.

The two measurements (coverage, mutation) and the holdout suite are not made
again: they are hints about the change, and the change is the same.

Tests a Mutation Worker appended are part of the branch, and their gate is run
again like every other: the path gate on the replayed commit, the frozen
hashes — the implementation commit holds the files as the test Stage froze
them, the head as they were extended; the gate `append` is not run as such,
the hashes holding what it held — the Acceptance Command on the commit they
were appended in, as often as the green run is repeated, where everything that
was green is still green and each appended test passes, one control run per
file with the file only rewritten from its syntax tree, and the Acceptance
Command against each surviving mutant the proven package records, generated
again from the replayed implementation: each appended test must still fail
against one of them, having passed the control run of its file. The mutants are the
proven package's — the measurement that found them is not made again — and
which of them the tests kill on today's default branch is what the new package
says.

The docs Worker's commits and the Scheduler's changelog fragment are part of
the branch too, and are carried by the replay as they were written: nothing is
written again, because no model runs here. The docs Worker's position is held
to its path gate on the replayed diff — only the unit files it was given, none
removed. A unit it brought up to date carries a stamp of the files it covers
on the old base; where today's default branch moved those files, the stamp no
longer matches on the replayed head, and the new package names the unit
(``docs.moved``) and an advisory event says so. That refuses nothing: once the
pull request is merged, the record read from the default branch's head says
the unit is stale, and the owner's Refresh asks for a docs Task.

The Model Worker's commit is carried the same way, and its gate is made again
on the replayed commits: its position's diff holds the model's file and nothing
else; both versions of the model pass the pre-screen and parse again through
the sealed service; the second holds every element, path glob and declared
relationship of the first — today's default branch's model — unchanged, an
Implied Relationship of the first not held; and every file the
Task added on top of today's default branch is covered. A refusal is a refusal
of the proof like any other gate's; a service that cannot be reached judges
nothing, and the proof ends in an error with the Task as it was.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import (architecture, criteria, debuglog, evidence, gates, interface, junit,
               matrix, pdocs, projects, proofs, queue, redstub, stages)
from .forgejo import ApiError
from .sandbox import (Limits, SandboxError, create_argv, image_for, image_identity,
                      pinned_image)
from .workspace import _COMMIT_IDENTITY, Checkout, CheckoutError, PushRejected

COMPONENT = "scheduler"

PROVER_INTERVAL_S = 5.0

PROVEN, CURRENT, NEEDS_REBASE, ERROR = "proven", "current", "needs_rebase", "error"


class Refused(Exception):
    """The branch is not proven on the default branch: a gate, and why."""

    def __init__(self, gate: str, detail: str):
        super().__init__(f"{gate}: {detail}")
        self.gate, self.detail = gate, detail


class Prover:
    """The builder's merge-queue loop: one proof request at a time."""

    interval_s = PROVER_INTERVAL_S

    def __init__(self, conn_factory, deps):
        self.conn_factory = conn_factory
        self.deps = deps

    def run_once(self) -> int:
        """Take and answer the oldest waiting request; how many were answered."""
        conn = self.conn_factory()
        try:
            request = queue.next_proof(conn)
            if request is None:
                return 0
            try:
                answer = prove(conn, request, self.deps)
            except Exception as error:  # noqa: BLE001 — a request is always answered
                answer = {"result": ERROR, "detail": f"{type(error).__name__}: {error}"}
            queue.finish_proof(conn, request["id"], **answer)
            debuglog.emit(COMPONENT, "proof.finished", task=request["task_id"],
                          request=request["id"], result=answer["result"],
                          detail=answer.get("detail"))
            return 1
        finally:
            conn.close()

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 — a crashed pass is a missed pass
                debuglog.emit(COMPONENT, "loop.crashed", loop="prover",
                              error=f"{type(error).__name__}: {error}")
            if stop.wait(self.interval_s):
                return


def _project(conn, project_id) -> dict:
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, worker_image, protected_paths"
        " FROM projects WHERE id = %s", (project_id,)).fetchone()
    conn.commit()
    names = ("id", "slug", "owner", "repo", "default_branch", "worker_image",
             "protected_paths")
    return dict(zip(names, row))


def _name_status(checkout, start, head) -> list:
    return [list(pair) for pair in Checkout._name_status(checkout._run(
        "diff", "--no-renames", "--name-status", "-z", start, head).stdout)]


def _replay(checkout, old: dict, default_branch: str) -> dict:
    """The proven commits, replayed onto the default branch's head.

    ``{old sha: new sha}``, the old base mapped to that head. A commit that
    does not apply is refused with the files it conflicts in, and the checkout
    is left as it was.
    """
    main = checkout.head()
    checkout._run("fetch", "origin", f"refs/heads/{old['branch']}", auth=True)
    picked = checkout._run(*_COMMIT_IDENTITY, "cherry-pick", "--allow-empty",
                           "--keep-redundant-commits",
                           f"{old['base']}..{old['head']}", check=False)
    if picked.returncode != 0:
        files = checkout._git("diff", "--name-only", "--diff-filter=U").split()
        checkout._run("cherry-pick", "--abort", check=False)
        raise Refused("rebase", f"the branch does not apply to {default_branch}"
                                f" at {main[:12]}: conflict in "
                                + (", ".join(files) or "its commits"))
    before = checkout._git("rev-list", "--reverse",
                           f"{old['base']}..{old['head']}").split()
    after = checkout._git("rev-list", "--reverse", f"{main}..HEAD").split()
    if len(before) != len(after):
        raise Refused("rebase", f"{len(before)} commits were proven and"
                                f" {len(after)} were replayed")
    return {old["base"]: main, **dict(zip(before, after))}


class _Gates:
    """The gates of one proof, each verdict an event of the execution."""

    def __init__(self, correlation: dict):
        self.correlation = correlation

    def check(self, name: str, judge, *, detail: str = "") -> None:
        try:
            judge()
        except gates.StageFailure as failure:
            said = failure.facts.get("detail") or str(failure)
            debuglog.emit(COMPONENT, "scheduler.gate", **self.correlation,
                          position="proof", gate=name, passed=False, detail=said)
            raise Refused(name, said) from None
        debuglog.emit(COMPONENT, "scheduler.gate", **self.correlation,
                      position="proof", gate=name, passed=True, detail=detail)

    def problems(self, name: str, problems: list, mode: str, *, detail: str = "") -> None:
        """A switchable proof: refused when required, an event when advisory."""
        said = "; ".join(problems[:3])
        if mode == "required":
            def judge():
                if problems:
                    raise gates.StageFailure(said, {"gate": name, "detail": said})
            self.check(name, judge, detail=detail)
        elif mode != "off":
            debuglog.emit(COMPONENT, "scheduler.advisory", **self.correlation,
                          position="proof", gate=name, passed=not problems,
                          detail=said or detail, problems=list(problems))


def _run_gates(recorder, checkout, previous: dict, mapping: dict, resolved, *,
               image: str, labels: dict, correlation: dict) -> dict:
    """Every gate again on the replayed commits; the manifest's ``tests``."""
    judged = _Gates(correlation)
    config = previous["gates"]["config"]
    old = previous["commits"]
    acceptance = config["acceptance"]
    limits = Limits(**resolved.sandbox())
    gate = {"image": image, "labels": labels,
            "timeout": resolved.get("limits.acceptance_timeout"), "limits": limits}
    reports: dict = {}

    def keep(name, run, commit):
        if run.report is not None:
            recorder.file(f"junit/{name}.xml", run.report, commit=commit)
            summary = run.junit
            reports[name] = {
                "file": f"junit/{name}.xml", "sha256": evidence.sha256(run.report),
                "commit": commit, "exit_code": run.exit_code,
                "summary": {"tests": summary.tests, "failures": summary.failures,
                            "errors": summary.errors, "skipped": summary.skipped}}

    def details(run):
        return junit.details(run.report) if run.report else {}

    def at(commit, command=acceptance, prepare=None):
        with tempfile.TemporaryDirectory(prefix="tsq-proof-") as tree:
            checkout.export_tree(tree, commit)
            if prepare is not None:
                prepare(tree)
            return gates.run_acceptance(tree, command, **gate)

    # The paths and the protected paths, on each position's own new diff. A
    # protected path is let through by the approval's word, as it was.
    permitted = (((previous.get("spec") or {}).get("approved") or {})
                 .get("protected_paths") or ())
    positions = []
    for position in previous.get("positions") or []:
        start, head = mapping[position["start"]], mapping[position["head"]]
        changes = _name_status(checkout, start, head)
        protected = (config.get("protected") if position["stage"] == "implementation"
                     else config.get("docs_protected")) or ()
        if position["stage"] in ("test", "implementation", "crosscheck", "strengthen"):
            judged.check("paths", lambda: gates.check_paths(
                [tuple(pair) for pair in changes], position.get("paths") or (),
                protected=protected,
                permitted=permitted if position["stage"] == "implementation" else ()),
                detail=f"{position['stage']} {position['position']}")
        positions.append({**position, "start": start, "head": head, "changes": changes})

    # A refactor, and a protected Task without tests of its own, has no test
    # commit: there is no red run to make again, and the suite is what is read.
    test = mapping[old["test"]] if old.get("test") else None
    implementation = mapping[old["implementation"]]
    head = checkout.head()
    frozen = config.get("frozen") or {}
    # The docs Worker's units, carried as they were written: their gate again,
    # and the stamps today's default branch moved.
    docs = _docs_again(judged, checkout, previous, positions, head)
    # The Model Worker's commit, carried as it was written: its gate again, on
    # the model as today's default branch holds it.
    model = _model_again(judged, checkout, previous, positions, base=mapping[old["base"]])

    # What a Mutation Worker appended, in the package being renewed: its
    # commit comes after the implementation commit, which holds the files it
    # extended as they were frozen before.
    appended = ((previous.get("tests") or {}).get("strengthen") or {}
                if old.get("strengthen") else {})

    def still_frozen(commit, held):
        moved = [path for path, digest in sorted(held.items())
                 if checkout.file_hash(path, commit) != digest]
        if moved:
            raise gates.StageFailure(
                "frozen files changed", {"gate": "frozen", "detail": ", ".join(moved)})
    for commit, held in ((implementation,
                          {**frozen, **(appended.get("frozen_before") or {})}),
                         (head, frozen)):
        judged.check("frozen", lambda commit=commit, held=held: still_frozen(commit, held),
                     detail=f"{len(frozen)} files at {commit[:12]}")

    mode = resolved.get("gates.matrix.mode")
    if mode == "off" and previous.get("spec_type") == "change":
        # Which tests a Task of type `change` retired is read from the matrix:
        # for it, `off` is read as `advisory`, as the Scheduler read it.
        mode = "advisory"
    pattern = resolved.get("gates.matrix.assertion") or matrix.ASSERTION
    # A test file the Task adds stands in, empty, where the Acceptance Command
    # names it on the base commit — as the Scheduler's base run had it.
    absent: list = []
    base_run = at(mapping[old["base"]],
                  prepare=lambda tree: absent.extend(gates.stand_in_absent(tree, acceptance)))
    keep("base", base_run, mapping[old["base"]])

    def texts(start, head):
        files = sorted(path for _status, path in _name_status(checkout, start, head)
                       if path.endswith(".py"))
        return ({path: _text_at(checkout, start, path) for path in files},
                {path: _text_at(checkout, head, path) for path in files})

    def test_changes(start, head):
        return matrix.test_changes(*texts(start, head))
    # The rule the Task was proven by is the rule it is proven by again. A
    # package whose matrix says `per_case` is read case by case: no list, and
    # an existing test retired only by a Task of type `change`. A package
    # sealed before that was read per function and by its Specification's
    # list of tests it might remove: a Task proven then is not refused now for
    # what the rule of its day let it do, and its renewed package says the
    # same rule. A package that holds no matrix — the matrix was off — is
    # told apart by what every package sealed since holds beside it: the
    # retired tests, be they none.
    earlier = previous.get("tests") or {}
    earlier_matrix = earlier.get("matrix")
    per_case = (bool(earlier_matrix.get("per_case")) if earlier_matrix
                else "retired" in earlier)
    told = {"changed": [], "renamed": {}, "per_case": per_case}
    if per_case:
        told["retires"] = previous.get("spec_type") == "change"
        told["task_type"] = previous.get("spec_type")
    else:
        told["removable"] = matrix.removable(previous.get("spec_body") or "")
    # The rule for a test that failed on the base commit, by the same token: a
    # package that names the tests its Task repaired (`tests.repaired`, be
    # they none) is read by the rule that counts such a test, kept and passing
    # after the implementation, as repaired and never retires it on the proof
    # run alone; one that names none was proven when every existing test had to
    # be green first, and is read by that rule. The renewed package says the
    # rule it was read by.
    repairs = per_case and "repaired" in earlier
    told["repairs"] = repairs
    retired = proof_run = None
    # Whether the Task was held to the proof run when it was built: it is of
    # type `change`, or the package this one renews holds a proof run. A Task
    # built while the matrix read nothing was told of no such run. At a replay
    # under another setting the matrix is read and says what it finds, but the
    # renewed package says of retired tests what the package it renews said:
    # it records none it never held to a proof, and makes no proof run.
    held_to_proof = (bool(earlier.get("proof_run"))
                     or previous.get("spec_type") == "change")
    paths: list = []
    base, red, stubbed, stub_paths, traced = details(base_run), None, None, None, None
    cross = None
    red_tests = red_skipped = 0
    suite = (previous.get("tests") or {}).get("suite")
    if suite:
        # The suite must be green on today's default branch before anything
        # is said about the branch on top of it.
        judged.problems("suite", matrix.suite_before_problems(
            _suite_base(suite, base, at, keep, mapping[old["base"]])), "required",
            detail="the suite is green on the default branch")
    if test is not None:
        red_run = at(test)
        keep("red", red_run, test)
        judged.check("red", lambda: gates.verdict_red(red_run))
        red_tests, red_skipped = red_run.junit.tests, red_run.junit.skipped
        red = details(red_run)
        compared = test_changes(mapping[old["base"]], test)
        told.update(changed=compared["changed"], renamed=compared["renamed"])
        if per_case:
            told.update(cases=compared["cases"], why=compared["why"])
        rows = matrix.build(base, red, None, pattern=pattern, **told)
        paths = [path for position in positions if position["stage"] == "implementation"
                 for path in position.get("paths") or ()]
        if (mode != "off" and paths and resolved.get("gates.matrix.stub") == "python"
                and any(row["kind"] == matrix.NEW and row["red"] == matrix.CRASHED
                        for row in rows)):
            stub_run = at(test, redstub.command(acceptance, paths), redstub.write)
            keep("stubbed", stub_run, test)
            stubbed, stub_paths = details(stub_run), paths
            rows = matrix.build(base, red, None, stubbed=stubbed, pattern=pattern,
                                **told)
        judged.problems("matrix", matrix.red_problems(rows), mode)
        if per_case and mode != "off" and (
                held_to_proof or (earlier.get("retired") or {}).get("tests")):
            # The tests the Task retired, as they read on today's base commit.
            retired = matrix.retired_record(
                rows, *texts(mapping[old["base"]], test),
                base=mapping[old["base"]], commit=test)
        elif per_case and mode == "off":
            # The matrix is off at this replay: no rows are read, and without
            # the stubbed run they could not say what the red run said then.
            # The renewed package must not say less about what was retired
            # than the one it renews, so the tests are that package's, and
            # their texts are read again from the replayed commits.
            retired = matrix.retired_again(
                (earlier.get("retired") or {}).get("tests"),
                *texts(mapping[old["base"]], test),
                base=mapping[old["base"]], commit=test)

        if old.get("crosscheck") and old.get("crosschecked"):
            # The cross-check, made again: its tests red on the commit they
            # were appended in, and everything the implementation before it
            # had made green still green there.
            before_run = at(mapping[old["crosschecked"]])
            cross_run = at(mapping[old["crosscheck"]])
            keep("cross", cross_run, mapping[old["crosscheck"]])
            cross = details(cross_run)
            added = matrix.cross_added(red, stubbed, cross, base)
            judged.problems("crosscheck", matrix.cross_problems(
                details(before_run), cross, added, pattern=pattern), "required",
                detail=f"{len(added)} cross-check tests, each red on the"
                       f" implementation as it is")

        known = criteria.of_body((previous.get("spec_body") or ""))
        if known and resolved.get("gates.criteria.mode") != "off":
            wanted = resolved.get("gates.criteria.pattern")
            traced = {**criteria.trace(known, matrix.collected(red, stubbed),
                                       pattern=wanted, existing=base or ()),
                      "pattern": wanted,
                      "mode": resolved.get("gates.criteria.mode"),
                      # The reports it was read from, as `verify` reads them.
                      "reports": {"red": reports.get("red"),
                                  "stubbed": reports.get("stubbed"),
                                  "base": reports.get("base")}}
            judged.problems("criteria", criteria.problems(traced), traced["mode"])

    green_run = at(implementation)
    keep("green", green_run, implementation)
    judged.check("green", lambda: gates.verdict_green(
        green_run, red_tests, red_skipped=red_skipped,
        max_new_skips=resolved.get("gates.green.max_new_skips")))
    repeats = None
    wanted = resolved.get("gates.green.repeat")
    if wanted > 1:
        runs, kept = [junit.cases(green_run.report)], []
        for number in range(2, wanted + 1):
            again = at(implementation)
            keep(f"green-{number}", again, implementation)
            runs.append(junit.cases(again.report) if again.report else {})
            if f"green-{number}" in reports:
                kept.append(reports[f"green-{number}"])
        judged.problems("flaky", matrix.flaky(runs), "required",
                        detail=f"{wanted} runs end the same")
        repeats = {"runs": wanted, "reports": kept}
    strengthened = mutants_red = now = None
    if appended.get("added"):
        # The tests appended against surviving mutants, judged again on the
        # replayed commits by the three rules of their gate.
        commit = mapping[old["strengthen"]]
        now_run = at(commit)
        keep("strengthen", now_run, commit)
        now, before = details(now_run), details(green_run)
        added = matrix.appended(before, now)
        judged.problems("strengthen", matrix.appended_problems(before, now, added),
                        "required", detail=f"{len(added)} tests appended, each passing"
                                           f" on the implementation as it is")
        judged.check("green", lambda: gates.verdict_green(
            now_run, red_tests, red_skipped=red_skipped,
            max_new_skips=resolved.get("gates.green.max_new_skips")))
        # Made again as often as the implementation's green run: an appended
        # test that does not end the same every time is refused.
        strengthen_repeats = None
        if wanted > 1:
            again_runs, again_kept = [junit.cases(now_run.report)
                                      if now_run.report else {}], []
            for number in range(2, wanted + 1):
                again = at(commit)
                keep(f"strengthen-{number}", again, commit)
                again_runs.append(junit.cases(again.report) if again.report else {})
                if f"strengthen-{number}" in reports:
                    again_kept.append(reports[f"strengthen-{number}"])
            judged.problems("flaky", matrix.flaky(again_runs), "required",
                            detail=f"{wanted} runs of the appended tests end the same")
            strengthen_repeats = {"runs": wanted, "reports": again_kept}
        # Every surviving mutant the proven package records, in the order the
        # measurement listed them, generated again from the replayed commits.
        recorded = sorted([*(appended.get("killed") or ()), *(appended.get("left") or ())],
                          key=lambda entry: entry.get("number") or 0)
        first = next(position for position in positions
                     if position["stage"] == "implementation")
        allowed = [path for position in positions if position["stage"] == "implementation"
                   for path in position.get("paths") or ()]
        lines = {path: numbers for path, numbers in proofs.changed_lines(
            checkout._run("diff", "-U0", "--no-renames", first["start"], implementation,
                          check=False).stdout).items()
            if any(gates.matches(path, pattern_) for pattern_ in allowed)}
        with tempfile.TemporaryDirectory(prefix="tsq-proof-") as tree:
            checkout.export_tree(tree, commit)
            candidates = proofs.candidates(tree, lines)
            chosen = [proofs.find_mutant(candidates, entry) for entry in recorded]
            made = proofs.against(
                tree, acceptance, chosen, image=image, labels=labels, limits=limits,
                timeout=resolved.get("proof.mutation.timeout"),
                budget=resolved.get("proof.mutation.budget"))
        runs = [details(SimpleRun(entry)) if entry and entry["report"] else None
                for entry in made["runs"]]
        # The control runs, one per file: a test counts against a mutant only
        # where it passed the control run of the mutant's file.
        controls, kept_controls = {}, []
        for number, entry in enumerate(made["controls"], start=1):
            made_run = entry["run"]
            controls[entry["file"]] = (details(SimpleRun(made_run))
                                       if made_run and made_run["report"] else None)
            if made_run and made_run["report"]:
                keep(f"control-{number}", SimpleRun(made_run), commit)
            kept_controls.append({"file": entry["file"],
                                  "report": reports.get(f"control-{number}")})
        allowed = matrix.counted(added, [mutant["file"] if mutant else None
                                         for mutant in chosen], controls)
        mutants_red = matrix.mutant_red(added, runs, pattern=pattern, counted=allowed)
        stopped = made["stopped"]
        judged.problems(
            "mutants",
            [problem + (f" ({stopped})" if stopped else "") for problem in
             matrix.unnoticed_problems(added, mutants_red, mutants=len(recorded),
                                       controls=controls)],
            "required", detail=f"{len(added)} appended tests, each failing against a"
                               f" surviving mutant")
        killed, left = [], []
        for entry, mutant, run, made_run, tests in zip(recorded, chosen, runs,
                                                       made["runs"], allowed):
            survivor = {**{key: entry.get(key) for key in proofs.SURVIVOR_KEYS},
                        # Where the statement stands on the replayed commit.
                        **({"line": mutant["line"]} if mutant is not None else {}),
                        "number": entry.get("number")}
            noticed = matrix.noticing(run, added, pattern=pattern, counted=tests)
            if not noticed:
                left.append(survivor)
                continue
            name = f"mutant-{entry.get('number')}"
            keep(name, SimpleRun(made_run), commit)
            killed.append({**survivor, "tests": noticed, "report": reports.get(name)})
        measured = appended.get("before") or {}
        strengthened = {
            "attempt": None, "problem": "", "added": sorted(added),
            "files": list(appended.get("files") or ()), "against": implementation,
            "commit": commit, "assertion": pattern,
            "frozen_before": appended.get("frozen_before") or {},
            "report": reports.get("strengthen"),
            # The measurement is not made again: the score before, and the
            # mutants, are the ones of the package this one renews.
            "measured": "in the package this one renews",
            "before": measured, "after": proofs.score_after(measured, len(killed)),
            "killed": killed, "left": left, "stopped": stopped,
            "repeats": strengthen_repeats, "controls": kept_controls}
    held = repaired = None
    if mode != "off" and red is not None:
        # What changed after the red run is read up to the last commit that
        # touched a test file: the one the tests were appended in, where there
        # is one.
        altered = test_changes(
            test, mapping[old["strengthen"]] if strengthened else implementation)["changed"]
        earlier_red = matrix.with_cross(red, stubbed, cross, base) if cross else red
        rows = matrix.build(base, matrix.with_appended(earlier_red, mutants_red)
                            if strengthened else earlier_red,
                            now if strengthened else details(green_run), stubbed=stubbed,
                            pattern=pattern, altered=altered, **told)
        judged.problems("matrix", matrix.green_problems(rows), mode)
        repaired = matrix.repaired(rows)
        held = {"rows": list(rows), "summary": matrix.summary(rows),
                "assertion": pattern, "crash_is_red": True, "mode": mode,
                "stub_paths": stub_paths,
                "base": reports.get("base"), "stubbed": reports.get("stubbed"),
                "cross": reports.get("cross"),
                "strengthen": ({"report": strengthened["report"],
                                "mutants": [entry["report"]
                                            for entry in strengthened["killed"]],
                                "files": [entry["file"]
                                          for entry in strengthened["killed"]],
                                "controls": strengthened["controls"]}
                               if strengthened else None),
                "changed": told["changed"], "altered": altered,
                "absent_on_base": absent,
                # The rule the rows were read by, as the Scheduler's own
                # package names it: case by case, or — for a Task proven
                # before that — per function and by the Specification's list.
                **({"per_case": True, "retires": told["retires"],
                    "cases": told.get("cases") or {}} if per_case
                   else {"removable": told["removable"]})}
    if retired and retired.get("tests") and held_to_proof:
        # The proof run, made again: the tests the Task retired, as they are on
        # today's base commit, run unchanged against the replayed
        # implementation. Each must fail there, as when the Task was built.
        start = mapping[old["base"]]
        files = matrix.proof_files(
            base, {path for _mode, _sha, path in checkout._tree(start)},
            [path for _status, path in _name_status(checkout, start, test)])
        contents = {path: checkout._run("cat-file", "blob", f"{start}:{path}",
                                        check=False).stdout for path in files}

        def put_over(tree):
            gates.put_over(tree, contents)
        plain_run = at(implementation, prepare=put_over)
        keep("proof-run", plain_run, implementation)
        plain, again, proof_paths = details(plain_run), None, None
        entries = matrix.proof_entries(retired, plain, base=base, pattern=pattern)
        if (matrix.proof_uncollected(entries) and paths
                and resolved.get("gates.matrix.stub") == "python"):
            def stubbed_over(tree):
                put_over(tree)
                redstub.write(tree)
            stub_run = at(implementation, redstub.command(acceptance, paths),
                          stubbed_over)
            keep("proof-run-stubbed", stub_run, implementation)
            again, proof_paths = details(stub_run), paths
            entries = matrix.proof_entries(retired, plain, again, base=base,
                                           pattern=pattern)
        problems = matrix.proof_problems(entries, plain, again, retired=retired,
                                         repairs=repairs)
        proof_run = {"attempt": None, "commit": implementation, "base": start,
                 "files": files, "assertion": pattern,
                 "report": reports.get("proof-run"),
                 "stubbed": reports.get("proof-run-stubbed"),
                 "stub_paths": proof_paths,
                 "base_report": reports.get("base"), "tests": entries,
                 "problems": problems,
                 "told": matrix.proof_problems(entries, plain, again, retired=retired,
                                               quote=False, repairs=repairs),
                 # The rule it was read by, as the package it renews was.
                 **({"repairs": True} if repairs else {})}
        judged.problems(matrix.PROOF_GATE, problems, "required",
                        detail=f"{len(entries)} retired tests, each fails unchanged"
                               f" on the new implementation")
    earlier = previous.get("tests") or {}
    proved = {"suite": None, "interface": None, "refactor": None, "protected": None}
    if suite:
        same = suite.get("acceptance")
        before = _suite_base(suite, base, at, keep, mapping[old["base"]])
        if same:
            after = details(green_run)
        else:
            after_run = at(implementation, suite["command"])
            keep("suite", after_run, implementation)
            after = details(after_run)
        problems = matrix.suite_problems(before, after)
        proved["suite"] = {"command": suite.get("command"), "acceptance": same,
                           "absent_on_base": absent if same else [],
                           "before": matrix.suite_summary(before),
                           "after": matrix.suite_summary(after), "problems": problems,
                           "base_report": reports.get("base" if same else "suite-base"),
                           "after_report": reports.get("green" if same else "suite")}
        judged.problems("suite", problems, "required",
                        detail=f"{len(before)} tests before, {len(after)} after")
    read = earlier.get("interface")
    if read and not read.get("command"):
        # The interface, read again between the two replayed commits.
        start = mapping[old["base"]]
        files = sorted(path for _status, path in _name_status(checkout, start,
                                                              implementation)
                       if path.endswith(".py"))
        found = interface.compare(
            {path: _text_at(checkout, start, path) for path in files},
            {path: _text_at(checkout, implementation, path) for path in files})
        proved["interface"] = {**found, "files": files, "mode": read.get("mode"),
                               "command": None, "base": start, "head": implementation}
        judged.problems("interface", interface.problems(found),
                        read.get("mode") or "required")
    if earlier.get("protected") is not None:
        changed = sorted(path for _status, path in _name_status(
            checkout, mapping[old["base"]], implementation)
            if any(gates.matches(path, pattern)
                   for pattern in config.get("protected") or ()))
        proved["protected"] = {"approved": list(permitted), "changed": changed}
    return {"positions": positions, **docs, **model,
            "tests": {"red": reports.get("red"), "green": reports.get("green"),
                      "matrix": held,
                      # The tests the Task retired — a key only a package read
                      # case by case holds, like the Scheduler's own.
                      # with the proof run that holds them.
                      **({"retired": retired, "proof_run": proof_run} if per_case else {}),
                      # The tests the Task repaired, read again from the
                      # replayed rows — a key only a package read by the rule
                      # that counts them holds, like the one it renews.
                      **({"repaired": repaired} if repairs else {}),
                      "repeats": repeats, "criteria": traced,
                      "coverage": None, "mutation": None, "holdout": None,
                      # What the cross-check added is what it added: the
                      # commits are the same ones, replayed.
                      "crosscheck": (previous.get("tests") or {}).get("crosscheck"),
                      # The tests appended against surviving mutants, judged
                      # again above; a Mutation Worker that appended nothing
                      # is kept as the proven package says it.
                      "strengthen": (strengthened if strengthened is not None
                                     else (previous.get("tests") or {}).get("strengthen")),
                      **proved},
            "commits": {"base": mapping[old["base"]], "branch": old["branch"],
                        "head": head, "test": test, "implementation": implementation,
                        **{role: mapping[old[role]]
                           for role in ("crosscheck", "crosschecked", "strengthen",
                                        "model", "docs")
                           if old.get(role)}}}


#: The docs Worker's Stage type, as the Scheduler records its position.
DOCS_REFRESH = "docs-refresh"


def _docs_again(judged, checkout, previous: dict, positions: list, head: str) -> dict:
    """The docs Worker's commits, replayed: judged again and never written again.

    Its units reach the new branch as the cherry-pick carries them — no model
    runs here, so nothing is rewritten. Its position's new diff must still hold
    only the unit files it was given, none removed. A stamp is a fact about the
    files a unit covers, and today's default branch may have moved them: each
    unit it brought up to date or wrote whose stamp no longer matches on the
    replayed head is named, as advisory — the unit is marked nothing here, and
    once merged the record read from the default branch says it is stale. The
    renewed package keeps what the proven one said under ``docs``, with that
    list as ``moved``.
    """
    held = previous.get("docs")
    for position in positions:
        if position["stage"] != DOCS_REFRESH:
            continue
        changes = [tuple(pair) for pair in position["changes"]]

        def gate(changes=changes, paths=position.get("paths") or ()):
            gates.check_named(changes, paths)
            removed = [f"{status} {path}" for status, path in changes
                       if status not in ("A", "M")]
            if removed:
                raise gates.StageFailure(", ".join(removed), {
                    "gate": "docs", "detail": f"{', '.join(removed)}: the docs"
                                              f" Worker removes no unit"})
        judged.check("paths", gate, detail=f"{position['stage']} {position['position']}")
    if not held:
        return {}
    done = [*(held.get("refreshed") or ()), *(held.get("written") or ())]
    moved = []
    if done:
        with tempfile.TemporaryDirectory(prefix="tsq-proof-docs-") as tree:
            checkout.export_tree(tree, head)
            for path in done:
                covers = (held.get("covers") or {}).get(path) or ()
                try:
                    text = (Path(tree) / path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    moved.append(path)
                    continue
                unit = pdocs.load_unit(text)
                if unit is None or unit.stamp != pdocs.stamp(tree, covers or unit.covers):
                    moved.append(path)
    if moved:
        debuglog.emit(COMPONENT, "scheduler.advisory", **judged.correlation,
                      position="proof", gate="docs", passed=False,
                      detail="the default branch moved files these units cover: "
                             + ", ".join(moved), problems=moved)
    return {"docs": {**held, "moved": moved}}


#: The Model Worker's Stage type, as the Scheduler records its position.
MODEL_KIND = "architecture"


def _model_again(judged, checkout, previous: dict, positions: list, *, base=None,
                 added=None) -> dict:
    """The Model Worker's commit, replayed: its gate made again, never written
    again.

    Its change reaches the new branch as the cherry-pick carries it — no model
    runs here. Its position's new diff must still hold the model's file and
    nothing else, rewritten and never removed; both versions of the model on
    the replayed commits must pass the pre-screen and parse through the sealed
    service; the second must hold every element, path glob and declared
    relationship of the first unchanged, an Implied Relationship of the first
    not held — the first is today's default branch's model, so an owner's
    commit that changed it is judged against — and every file the Task
    added on top of today's default branch (``added``, read from the replay
    when not given) must be covered. A service that cannot be reached is no
    refusal: the proof ends in an error and the Task stays as it was. The
    renewed package keeps what the proven one said under ``model``, with the
    texts' hashes, the graphs, what was added and planned against built as the
    replay has them.
    """
    held = previous.get("model")
    if not held:
        return {}
    path = held.get("path") or ""
    renewed = dict(held)
    for position in positions:
        if position["stage"] != MODEL_KIND:
            continue
        changes = [tuple(pair) for pair in position["changes"]]

        def paths(changes=changes):
            gates.check_named(changes, [path])
            removed = [f"{status} {changed}" for status, changed in changes
                       if status != "M"]
            if removed:
                raise gates.StageFailure(", ".join(removed), {
                    "gate": "model", "detail": f"{', '.join(removed)}: the Model Worker"
                                               f" never removes the model"})
        judged.check("paths", paths, detail=f"{position['stage']} {position['position']}")
        if not changes:
            continue
        files = added if added is not None else sorted(
            changed for status, changed in _name_status(checkout, base, position["start"])
            if status == "A" and changed != path)
        texts, graphs = {}, {}
        for side in ("start", "head"):
            with tempfile.TemporaryDirectory(prefix="tsq-proof-model-") as tree:
                checkout.export_tree(tree, position[side])
                try:
                    texts[side] = (Path(tree) / path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    texts[side] = ""

        def parse():
            for side in ("start", "head"):
                try:
                    graphs[side] = architecture.parse(texts[side], architecture.Client())
                except (architecture.ArchitectureRefused,
                        architecture.ArchitectureInvalid) as error:
                    said = f"the model at the replayed {side} does not parse: {error}"
                    raise gates.StageFailure(said, {"gate": "model-parse",
                                                    "detail": said}) from None
        judged.check("model-parse", parse, detail=path)

        def additive():
            lost = architecture.missing(graphs["start"], graphs["head"])
            if lost:
                said = "the change does not only add: " + "; ".join(lost)
                raise gates.StageFailure(said, {"gate": "model-additive", "detail": said})
        judged.check("model-additive", additive, detail=path)

        def covers():
            still = architecture.uncovered(graphs["head"], files)
            if still:
                said = "no element covers " + ", ".join(still)
                raise gates.StageFailure(said, {"gate": "model-covers", "detail": said})
        judged.check("model-covers", covers, detail=f"{len(files)} added files")
        renewed.update(
            added_files=files,
            base={"sha256": _sha256_text(texts["start"]),
                  "graph": graphs["start"].to_json()},
            head={"sha256": _sha256_text(texts["head"]), "graph": graphs["head"].to_json()},
            added=architecture.added(graphs["start"], graphs["head"]),
            # Planned against built, from the Specification's statement and
            # the two models as the replay has them.
            planned=architecture.planned_against_built(
                stages.intended_of(previous.get("spec_body")), graphs["start"],
                graphs["head"]))
    return {"model": renewed}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SimpleRun:
    """One run against a mutant (``proofs.against``) in the shape an
    acceptance run has: its report, the report's summary and its exit code."""

    def __init__(self, made: dict):
        self.report = made["report"]
        self.exit_code = made["exit_code"]
        self.junit = junit.parse(made["report"]) if made["report"] else None


def _text_at(checkout, commit: str, path: str):
    proc = checkout._run("cat-file", "blob", f"{commit}:{path}", check=False)
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def _suite_base(suite: dict, base: dict, at, keep, commit: str) -> dict:
    """The suite on the new base commit: the base run itself when the suite
    is the Acceptance Command, else one run of the suite's own command."""
    if suite.get("acceptance"):
        return base
    if "details" not in suite:
        run = at(commit, suite["command"])
        keep("suite-base", run, commit)
        suite["details"] = junit.details(run.report) if run.report else {}
    return suite["details"]


def prove(conn, request: dict, deps) -> dict:
    """Answer one proof request; the fields ``queue.finish_proof`` records."""
    task = queue.task(conn, request["task_id"])
    if task is None or task["state"] not in queue.PROOF_STATES or not task["pr_number"]:
        return {"result": ERROR, "detail": "the Task has no open pull request to prove"}
    task_id, epoch = task["id"], task["claim_epoch"]
    project = _project(conn, task["project_id"])
    correlation = {"project": project["id"], "task": task_id, "epoch": epoch}
    packages = evidence.packages(project=project["id"], task=task_id)
    green = [item for item in packages if item["sealed"] and item["outcome"] == "green"]
    if not green:
        return {"result": ERROR, "detail": "the Task has no green Evidence Package to renew"}
    last = green[-1]
    previous_dir = evidence.package_dir(project["id"], task_id, last["epoch"], last["proof"])
    previous = evidence.read_manifest(previous_dir)
    old = previous["commits"]
    number = max(item["proof"] for item in packages if item["epoch"] == last["epoch"]) + 1

    root = Path(deps.root) / f"p{project['id']}" / f"proof-{request['id']}"
    shutil.rmtree(root, ignore_errors=True)
    clone_url = f"{str(deps.forge_url).rstrip('/')}/{project['owner']}/{project['repo']}.git"
    try:
        checkout = Checkout.create(root, clone_url=clone_url, username=deps.git_user,
                                   token=deps.git_token,
                                   default_branch=project["default_branch"],
                                   branch=old["branch"], correlation=correlation)
        main = checkout.head()
        if checkout._remote_head != old["head"]:
            return {"result": ERROR, "base_sha": main,
                    "detail": f"the branch is at {checkout._remote_head[:12] or 'nothing'},"
                              f" not at the proven head {old['head'][:12]}"}
        if main == old["base"]:
            return {"result": CURRENT, "base_sha": main, "head_sha": old["head"],
                    "root": last["root"], "package": previous_dir.name,
                    "detail": f"already proven on {project['default_branch']}"
                              f" at {main[:12]}"}
        return _prove(conn, deps, task, project, checkout, previous, last, number,
                      main, correlation)
    except (CheckoutError, SandboxError, ApiError) as error:
        return {"result": ERROR, "detail": f"{type(error).__name__}: {error}"}
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _prove(conn, deps, task, project, checkout, previous, last, number, main,
           correlation) -> dict:
    task_id, epoch = task["id"], task["claim_epoch"]
    old = previous["commits"]
    previous_dir = evidence.package_dir(project["id"], task_id, last["epoch"], last["proof"])
    recorder = evidence.begin(project=project["id"], task=task_id,
                              epoch=last["epoch"], proof=number)
    resolved = projects.settings_for(project["slug"])[0]
    pin = resolved.get("sandbox.image_digest")
    identity = image_identity(pin or image_for({"slug": project["slug"],
                                                "worker_image": project["worker_image"]}))
    image = pinned_image(pin) if pin else identity.get("id") or identity["ref"]
    labels = {"tomsquad.role": "gate", "tomsquad.db": conn.info.dbname,
              "tomsquad.task": str(task_id), "tomsquad.epoch": str(epoch)}
    spec = (previous.get("spec") or {})
    try:
        spec_text = (previous_dir / evidence.FILES / spec["file"]).read_text(encoding="utf-8")
        recorder.file("spec.json", spec_text)
        stored = json.loads(spec_text)
        previous = {**previous, "spec_body": stored.get("body"),
                    "spec_type": stored.get("type")}
    except (OSError, KeyError, ValueError):
        pass
    manifest = {
        "package": {**(previous.get("package") or {}), "proof": number},
        "sealed_at": None, "spec": spec or None,
        "environment": {"image": identity, "sandbox": create_argv(
            "<image>", "<name>", {}, Limits(**resolved.sandbox()))},
        "previous": {"root": last["root"], "package": previous_dir.name,
                     "commits": {key: old.get(key) for key in
                                 ("base", "test", "implementation", "head")}},
        "onto": {"branch": project["default_branch"], "commit": main},
        "gates": {"config": {**previous["gates"]["config"],
                             "acceptance_timeout": resolved.get("limits.acceptance_timeout"),
                             "limits": resolved.sandbox(),
                             "max_new_skips": resolved.get("gates.green.max_new_skips")}},
        "attempts": [], "models": [], "instructions": []}
    refusal = None
    try:
        mapping = _replay(checkout, old, project["default_branch"])
        manifest.update(_run_gates(recorder, checkout, previous, mapping, resolved,
                                   image=image, labels=labels, correlation=correlation))
    except Refused as refused:
        refusal = refused
        debuglog.emit(COMPONENT, "proof.refused", **correlation, gate=refused.gate,
                      detail=refused.detail)
    manifest.setdefault("commits", {"base": main, "branch": old["branch"], "head": None,
                                    "test": None, "implementation": None})
    manifest.setdefault("positions", [])
    manifest.setdefault("tests", {"red": None, "green": None, "matrix": None,
                                  "retired": None, "proof_run": None,
                                  "repeats": None, "criteria": None, "coverage": None,
                                  "mutation": None, "strengthen": None,
                                  "holdout": None, "suite": None,
                                  "interface": None, "refactor": None,
                                  "protected": None})
    manifest["outcome"] = "green" if refusal is None else NEEDS_REBASE
    if refusal is not None:
        manifest["refusal"] = {"gate": refusal.gate, "detail": refusal.detail}
    manifest["sealed_at"] = time.time()
    seal = None
    if recorder.available:
        if refusal is None:
            recorder.bundle(lambda target: checkout._run(
                "bundle", "create", str(target), f"{main}..HEAD"))
        manifest["gates"]["verdicts"] = evidence.derived(recorder.directory)["verdicts"]
        seal = recorder.seal(manifest)
        debuglog.emit(COMPONENT, "evidence.sealed", **correlation,
                      outcome=manifest["outcome"], root=seal.root, entries=seal.entries,
                      lost=seal.lost, signed=seal.signed, package=str(seal.directory))
    answer = {"base_sha": main, "root": seal.root if seal else None,
              "package": seal.directory.name if seal else None}
    where = f"`{project['default_branch']}` at `{main[:12]}`"
    link = evidence.panel_link(task_id)
    if refusal is not None:
        reason = f"{refusal.gate}: {refusal.detail}"
        _say(deps, project, task, f"\n\nNot proven on {where} — proof {number}:\n\n"
             f"- {reason}\n"
             + (f"- the failed proof's package: root `{seal.root}`\n" if seal else "")
             + "- requeue the Task to build it again from that commit, or cancel it\n")
        queue.proof_verdict(conn, task_id, NEEDS_REBASE, reason=f"needs rebase — {reason}")
        return {**answer, "result": NEEDS_REBASE, "detail": reason}
    try:
        checkout.push()
    except PushRejected as rejected:
        return {**answer, "result": ERROR,
                "detail": f"the branch moved while it was proven: {rejected}"}
    head = checkout.head()
    section = evidence.pull_section(seal, link=link, reason=recorder.reason).replace(
        "Evidence package:", f"Proven on {where} — proof {number}, renewing root"
                             f" `{last['root']}`:", 1)
    _say(deps, project, task, section)
    queue.proof_verdict(conn, task_id, "reviewing", base_sha=main, head_sha=head)
    return {**answer, "result": PROVEN, "head_sha": head,
            "detail": f"proven on {project['default_branch']} at {main[:12]}"}


def _say(deps, project, task, section: str) -> None:
    """Add what a proof showed to the Task's pull request body.

    A forge that cannot be reached costs the proof nothing: the package and the
    queue hold the answer, and the event says the body was not updated.
    """
    try:
        pull = deps.forge.get_pull(project["owner"], project["repo"], task["pr_number"])
        deps.forge.edit_pull(project["owner"], project["repo"], task["pr_number"],
                             title=pull.get("title"),
                             body=(pull.get("body") or "") + section)
    except (ApiError, KeyError) as error:
        debuglog.emit(COMPONENT, "proof.pull_not_updated", task=task["id"],
                      error=f"{type(error).__name__}: {error}")
