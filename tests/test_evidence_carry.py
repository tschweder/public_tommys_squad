"""tests/test_evidence_carry.py — the package a real Task Execution leaves.

``carry()`` runs here exactly as in ``tests/test_carry.py``: the Workers' model
is a scripted endpoint and the forge is in memory, and everything else is real —
the Sandbox, the gates, git, PostgreSQL. What is asserted is the Evidence
Package that execution sealed, and what ``verify`` says about it with nothing
but that directory, a git repository and Docker: no model, no queue, no panel.

Then the package is forged, one way at a time — an entry of its log, a commit,
a JUnit report — and ``verify`` must refute it and say which point fell.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, sandbox as sb, verify  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    ACCEPTANCE,
    FakeForgejo,
    IMPL_PATH,
    IMPL_SOURCE,
    OWNER,
    REPO_NAME,
    TEST_PATH,
    TEST_SOURCE,
    _deps,
    _green,
    _lose_the_lease,
    _project,
    _task,
    forge_root,
    model_server,
)

pytestmark = requires_docker


def _run(conn, forge_root, tmp_path, model_server, files=None, *, before=None):
    """One Task Execution; its outcome, its package's directory and the forge."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(files if files is not None else _green(), before=before)
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    outcome = carry.carry(conn, claim, project,
                          _deps(forge_root, tmp_path, url, forge))
    return outcome, evidence.package_dir(project_id, task_id, claim.epoch), forge


def _remote(forge_root) -> Path:
    return forge_root / OWNER / f"{REPO_NAME}.git"


def _by_name(points) -> dict:
    return {point.name: point for point in points}


def _writable(package) -> None:
    for path in Path(package).rglob("*"):
        if path.is_file():
            os.chmod(path, 0o644)


# --- what a green execution leaves ---------------------------------------------


def test_a_green_task_leaves_a_sealed_package_its_pull_request_names(
        conn, forge_root, tmp_path, image, model_server, events):
    outcome, package, forge = _run(conn, forge_root, tmp_path, model_server)

    assert outcome == "reviewing"
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "green"
    assert manifest["schema"] == evidence.SCHEMA
    # The pull request repeats the root: the anchor outside the package.
    body = forge.created[0]["body"]
    assert "Evidence package:" in body
    assert manifest["chain"]["root"] in body
    # The short form: what was proven on which commits, in which image.
    section = body.split("Evidence package:")[1]
    commits = manifest["commits"]
    assert (f"base `{commits['base'][:12]}` → tests `{commits['test'][:12]}`"
            " (red: 1 of 1 failing) → implementation"
            f" `{commits['implementation'][:12]}` (green: 1 of 1 passing)") in section
    assert f"image `{manifest['environment']['image']['id'][:19]}" in section
    assert "scripts/verify.sh" in section
    # …and so does the event stream, beside it.
    (sealed,) = [fields for _component, kind, fields in events
                 if kind == "evidence.sealed"]
    assert sealed["root"] == manifest["chain"]["root"]
    assert sealed["outcome"] == "green"
    # The seal's own event is after the seal, so it is no entry of the package.
    assert "evidence.sealed" not in [entry["kind"] for entry in
                                     evidence.entries(package)]


def test_the_manifest_names_what_the_task_started_from_and_ended_in(
        conn, forge_root, tmp_path, image, model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    remote = _remote(forge_root)

    commits = manifest["commits"]
    main = _git("rev-parse", "refs/heads/main", cwd=remote).stdout.strip()
    branch = _git("rev-parse", f"refs/heads/{commits['branch']}", cwd=remote).stdout.strip()
    assert commits["base"] == main
    assert commits["head"] == branch
    assert commits["test"] and commits["implementation"]
    assert len({commits["base"], commits["test"], commits["implementation"]}) == 3

    # The specification is stored whole, and hashed in its canonical form.
    spec = json.loads((package / evidence.FILES / manifest["spec"]["file"]).read_text())
    assert spec["acceptance"] == ACCEPTANCE
    assert spec["body"] == "a goal"
    assert [stage["type"] for stage in spec["stages"]] == [
        "test", "implementation", "report"]
    assert spec["stages"][1]["workers"][0]["paths"] == [IMPL_PATH]
    assert manifest["spec"]["sha256"] == evidence.sha256(evidence.canonical(spec))
    # The approval it ran under: the version, who gave it, and the same hash.
    assert manifest["spec"]["version"] == 1
    approved = manifest["spec"]["approved"]
    assert approved["sha256"] == manifest["spec"]["sha256"]
    assert approved["by"] == "panel" and approved["at"]
    versions = json.loads((package / evidence.FILES / manifest["spec"]["versions"])
                          .read_text())
    assert [entry["version"] for entry in versions] == [1]

    # The two runs, as the gates read them.
    red, green = manifest["tests"]["red"], manifest["tests"]["green"]
    assert red["summary"] == {"tests": 1, "failures": 1, "errors": 0, "skipped": 0}
    assert green["summary"] == {"tests": 1, "failures": 0, "errors": 0, "skipped": 0}
    assert red["commit"] == commits["test"]
    assert green["commit"] == commits["implementation"]
    assert b"<testcase" in (package / evidence.FILES / red["file"]).read_bytes()

    # The positions whose commits reached the branch, with their own diffs.
    assert [(position["stage"], position["changes"]) for position in
            manifest["positions"]] == [("test", [["A", TEST_PATH]]),
                                       ("implementation", [["A", IMPL_PATH]])]
    assert manifest["gates"]["config"]["acceptance"] == ACCEPTANCE
    assert list(manifest["gates"]["config"]["frozen"]) == [TEST_PATH]
    assert [(gate["gate"], gate["passed"]) for gate in manifest["gates"]["verdicts"]
            ][:4] == [("paths", True), ("frozen", True), ("parse", True), ("red", True)]


def test_the_manifest_names_the_image_by_id_and_the_model_by_its_parameters(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    created = []
    create = sb.Sandbox.create.__func__

    def recording(cls, image, **kwargs):
        created.append(image)
        return create(cls, image, **kwargs)

    monkeypatch.setattr(sb.Sandbox, "create", classmethod(recording))
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)

    held = manifest["environment"]["image"]
    assert held["ref"] == image
    assert held["id"].startswith("sha256:")
    assert held["id"] == subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True, text=True).stdout.strip()
    assert "--network" in manifest["environment"]["sandbox"]
    # Every Sandbox of the execution — three Workers' and the gates' — was
    # created from that id, never from the tag: a tag can move under a Task.
    assert len(created) >= 5
    assert set(created) == {held["id"]}

    assert manifest["models"] == [
        {"profile": profile, "provider": None, "model": "fake-model",
         "endpoint_version": None,
         "parameters": {"api": "openai-chat", "model": "fake-model",
                        "tool_choice": "auto"}}
        for profile in ("testwriter", "implementer-small", "reporter")]
    pinned = manifest["instructions"]
    assert len(pinned) == 3
    assert all(len(item["prompt_sha256"]) == 64 and len(item["briefing_sha256"]) == 64
               for item in pinned)


def test_the_log_holds_every_request_reply_and_tool_result_in_order(
        conn, forge_root, tmp_path, image, model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    log = evidence.entries(package)

    kinds = [entry["kind"] for entry in log]
    for needed in ("attempt.briefing", "model.request", "model.response", "tool.call",
                   "tool.result", "gate.acceptance", "scheduler.gate",
                   "evidence.file", "evidence.bundle", "evidence.manifest"):
        assert needed in kinds, needed
    assert kinds[-1] == "evidence.manifest"
    assert [entry["seq"] for entry in log] == list(range(1, len(log) + 1))

    # The first request is the system prompt and the briefing, whole.
    request = next(entry for entry in log
                   if entry["kind"] == "model.request" and entry["blob"])
    messages = json.loads(evidence.read_blob(package, request["blob"]))
    assert [message["role"] for message in messages] == ["system", "user"]
    assert ACCEPTANCE in messages[1]["content"]
    briefing = next(entry for entry in log if entry["kind"] == "attempt.briefing")
    assert evidence.read_blob(package, briefing["blob"]).decode() == messages[1]["content"]
    # The file the Worker wrote is in a tool call's arguments, and the gate's
    # own output in the acceptance run's blob.
    call = next(entry for entry in log if entry["kind"] == "tool.call" and entry["blob"])
    assert TEST_PATH in evidence.read_blob(package, call["blob"]).decode()
    outputs = [evidence.read_blob(package, entry["blob"]).decode() for entry in log
               if entry["kind"] == "gate.acceptance" and entry["blob"]]
    # red first; then the base run, the stubbed one, green and its two repetitions.
    assert "1 failed" in outputs[0] and "1 passed" in outputs[-1]
    assert len(outputs) == 6


# --- verify: confirmed ----------------------------------------------------------


def test_verify_confirms_a_real_package_with_nothing_but_docker_and_git(
        conn, forge_root, tmp_path, image, model_server):
    """The package of a stub-model run, checked the way a third party would."""
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    # The verifier gets a copy: the deployment's own directories are not its.
    taken = tmp_path / "taken"
    shutil.copytree(package, taken)
    conn.close()   # no queue from here on

    points = verify.verify(taken, repo=_remote(forge_root),
                           root=manifest["chain"]["root"])

    named = _by_name(points)
    refuted = [point for point in points if point.verdict != verify.CONFIRMED
               and point.name != "signature"]
    assert not refuted, refuted
    for needed in ("chain", "blobs", "files", "manifest", "complete", "anchor",
                   "verdicts", "spec", "red report", "green report", "commits",
                   "diff test 1.1", "diff implementation 2.1",
                   "paths test 1.1", "paths implementation 2.1",
                   "frozen at implementation", "frozen at head",
                   "red run", "green run"):
        assert named[needed].verdict == verify.CONFIRMED, needed
    assert "the head is in the given repository" in named["commits"].detail
    # Unsigned is said; a package that claims no signature is confirmed without.
    assert named["signature"].verdict == verify.NOT_CHECKED
    assert verify.overall(points) == verify.CONFIRMED
    # Without the root from the pull request it is not: nothing would then tie
    # this directory to the Task it says it is.
    assert verify.overall(verify.verify(taken, repo=_remote(forge_root),
                                        rerun=False)) == verify.NOT_CHECKED


def test_verify_reads_the_commits_from_the_bundle_when_the_branch_is_gone(
        conn, forge_root, tmp_path, image, model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    _git("update-ref", "-d", f"refs/heads/{manifest['commits']['branch']}",
         cwd=_remote(forge_root))

    named = _by_name(verify.verify(package, repo=_remote(forge_root), rerun=False))

    assert named["commits"].verdict == verify.CONFIRMED
    assert "only in the package's bundle" in named["commits"].detail
    assert named["diff implementation 2.1"].verdict == verify.CONFIRMED
    assert named["red run"].verdict == verify.NOT_CHECKED


def test_the_command_prints_each_point_and_exits_by_the_result(
        conn, forge_root, tmp_path, image, model_server, capsys):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)

    code = verify.main([str(package), "--repo", str(_remote(forge_root)), "--no-rerun"])

    printed = capsys.readouterr().out
    assert code == 2
    assert "CONFIRMED    chain" in printed
    assert "NOT CHECKED  red run" in printed
    assert "NOT CONFIRMED" in printed


# --- verify: refuted ------------------------------------------------------------


def test_a_changed_log_entry_is_refuted(conn, forge_root, tmp_path, image,
                                        model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    _writable(package)
    log = evidence.entries(package)
    verdict = next(entry for entry in log if entry["kind"] == "scheduler.gate"
                   and entry["fields"]["gate"] == "red")
    verdict["fields"]["detail"] = "5 tests, 5 failed, 0 errors"
    (package / evidence.LOG).write_text(
        "".join(json.dumps(entry) + "\n" for entry in log))

    points = verify.verify(package, repo=_remote(forge_root))

    named = _by_name(points)
    assert named["chain"].verdict == verify.REFUTED
    assert f"entry {verdict['seq']}" in named["chain"].detail
    assert verify.overall(points) == verify.REFUTED
    # A record that is not whole is not consulted about commits or gates.
    assert "commits" not in named


def _reseal(package, manifest) -> None:
    """Forge a package completely: a new manifest, and a chain that fits it.

    This is what someone with write access to the directory can do — every
    internal check then holds, and only what is outside the package (git, the
    Sandbox, the root the pull request names) can refute it.
    """
    _writable(package)
    log = evidence.entries(package)
    for entry in log:
        if entry["kind"] == "evidence.file":
            data = (package / evidence.FILES / entry["fields"]["path"]).read_bytes()
            entry["fields"]["sha256"] = evidence.sha256(data)
            manifest["files"][entry["fields"]["path"]] = entry["fields"]["sha256"]
    log[-1]["fields"]["sha256"] = evidence.manifest_hash(manifest)
    previous = evidence.GENESIS
    for entry in log:
        entry["prev"] = previous
        entry["hash"] = previous = evidence.entry_hash(entry)
    manifest["chain"]["root"] = previous
    (package / evidence.LOG).write_text(
        "".join(json.dumps(entry) + "\n" for entry in log))
    (package / evidence.MANIFEST).write_text(json.dumps(manifest))


def test_a_wrong_commit_is_refuted_even_in_a_package_that_is_whole(
        conn, forge_root, tmp_path, image, model_server):
    """The implementation commit swapped for the test commit: 'green' is then
    claimed of a tree that has no implementation."""
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    honest_root = manifest["chain"]["root"]
    manifest["commits"]["implementation"] = manifest["commits"]["test"]
    manifest["positions"][1]["head"] = manifest["commits"]["test"]
    _reseal(package, manifest)

    points = verify.verify(package, repo=_remote(forge_root), root=honest_root)

    named = _by_name(points)
    assert named["chain"].verdict == verify.CONFIRMED      # forged consistently
    assert named["anchor"].verdict == verify.REFUTED       # but not the sealed root
    assert named["diff implementation 2.1"].verdict == verify.REFUTED
    assert named["green run"].verdict == verify.REFUTED
    assert "run again" in named["green run"].detail
    assert verify.overall(points) == verify.REFUTED


def test_a_commit_that_does_not_exist_is_refuted(conn, forge_root, tmp_path, image,
                                                 model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    manifest["commits"]["implementation"] = "0123456789abcdef0123456789abcdef01234567"
    _reseal(package, manifest)

    named = _by_name(verify.verify(package, repo=_remote(forge_root)))

    assert named["commits"].verdict == verify.REFUTED
    assert "implementation 0123456789ab" in named["commits"].detail


def test_a_wrong_junit_report_is_refuted(conn, forge_root, tmp_path, image,
                                         model_server):
    """A red report swapped for one with another test in it: the chain is made
    to fit, and the run on the test commit still says what really happened."""
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    _writable(package)
    forged = (b'<testsuite><testcase classname="tests.test_add" name="test_other">'
              b'<failure/></testcase></testsuite>')
    (package / evidence.FILES / manifest["tests"]["red"]["file"]).write_bytes(forged)
    manifest["tests"]["red"]["sha256"] = evidence.sha256(forged)
    _reseal(package, manifest)

    points = verify.verify(package, repo=_remote(forge_root))

    named = _by_name(points)
    assert named["files"].verdict == verify.CONFIRMED
    assert named["red run"].verdict == verify.REFUTED
    assert "tests.test_add::test_add" in named["red run"].detail
    assert named["green run"].verdict == verify.CONFIRMED


def test_a_junit_report_changed_without_the_chain_is_refuted_at_once(
        conn, forge_root, tmp_path, image, model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    _writable(package)
    (package / evidence.FILES / manifest["tests"]["green"]["file"]).write_bytes(
        b"<testsuite/>")

    named = _by_name(verify.verify(package, repo=_remote(forge_root)))

    assert named["files"].verdict == verify.REFUTED
    assert manifest["tests"]["green"]["file"] in named["files"].detail


def test_a_summary_that_is_not_the_report_s_is_refuted(conn, forge_root, tmp_path,
                                                       image, model_server):
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    manifest["tests"]["green"]["summary"]["tests"] = 40
    _reseal(package, manifest)

    named = _by_name(verify.verify(package, repo=_remote(forge_root), rerun=False))

    assert named["green report"].verdict == verify.REFUTED


def test_a_path_outside_the_worker_s_own_is_refuted_from_git(
        conn, forge_root, tmp_path, image, model_server):
    """The manifest is forged to allow less than the Worker changed."""
    _, package, _ = _run(conn, forge_root, tmp_path, model_server)
    manifest = evidence.read_manifest(package)
    manifest["positions"][1]["paths"] = ["elsewhere/"]
    _reseal(package, manifest)

    named = _by_name(verify.verify(package, repo=_remote(forge_root), rerun=False))

    assert named["paths implementation 2.1"].verdict == verify.REFUTED
    assert IMPL_PATH in named["paths implementation 2.1"].detail


# --- executions that did not end green ------------------------------------------


def test_a_refused_task_leaves_a_package_too(conn, forge_root, tmp_path, image,
                                             model_server):
    """The test Worker writes outside its paths, twice: a draft, and a package
    that holds each refused change whole."""
    files = {"test": [("elsewhere.py", "x = 1\n")]}
    outcome, package, forge = _run(conn, forge_root, tmp_path, model_server, files)

    assert outcome == "failed"
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "refused"
    assert manifest["chain"]["root"] in forge.created[0]["body"]
    assert [(attempt["outcome"], attempt["gate"]) for attempt in manifest["attempts"]
            ] == [("fail", "paths"), ("fail", "paths")]
    assert manifest["positions"] == []
    assert manifest["tests"] == {"red": None, "green": None, "matrix": None,
                                 # The existing tests that failed on the base
                                 # commit and pass after the implementation.
                                 "repaired": None,
                                 # The existing tests a test attempt retired.
                                 "retired": None,
                                 # The proof run of the tests it retired.
                                 "proof_run": None,
                                 "repeats": None, "criteria": None,
                                 "coverage": None, "mutation": None,
                                 # The Mutation Worker's tests, where it ran.
                                 "strengthen": None,
                                 "holdout": None, "crosscheck": None,
                                 # The whole suite against the base commit.
                                 "regression": None,
                                 # What a refactor or a protected Task proves.
                                 "suite": None, "interface": None,
                                 "refactor": None, "protected": None}
    diffs = [evidence.read_blob(package, entry["blob"]).decode()
             for entry in evidence.entries(package)
             if entry["kind"] == "scheduler.refused_diff"]
    assert len(diffs) == 2 and all("elsewhere.py" in diff for diff in diffs)

    points = verify.verify(package, repo=_remote(forge_root))
    assert not [point for point in points if point.verdict == verify.REFUTED]
    assert _by_name(points)["commits"].verdict == verify.CONFIRMED


def test_an_abandoned_task_leaves_a_package_too(conn, fresh_db, forge_root, tmp_path,
                                                image, model_server):
    """The lease is lost mid-run: no pull request, and still a sealed record
    of everything up to the boundary that stopped it."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    lost = carry.LostLease()

    def lose(_request):
        lost.lose(task_id, 1)

    _, url = model_server(_green(), before=lose)
    forge = FakeForgejo()
    deps = dataclasses.replace(_deps(forge_root, tmp_path, url, forge),
                               lost_lease=lost)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "abandoned"

    assert forge.created == []
    package = evidence.package_dir(project_id, task_id, claim.epoch)
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "abandoned"
    assert "model.request" in [entry["kind"] for entry in evidence.entries(package)]
    assert not [point for point in verify.chain_points(package)
                if point.verdict == verify.REFUTED]


def test_a_task_whose_package_cannot_be_written_still_ends_and_says_so(
        conn, forge_root, tmp_path, image, model_server, monkeypatch, events):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(blocked))

    outcome, _, forge = _run(conn, forge_root, tmp_path, model_server)

    assert outcome == "reviewing"
    body = forge.created[0]["body"]
    assert "Evidence package:" in body and "- none — " in body
    assert [kind for _component, kind, _fields in events
            ].count("evidence.unavailable") == 1


def test_verify_confirms_the_approval_and_refutes_a_specification_nobody_approved(
        conn, forge_root, tmp_path, image, model_server):
    outcome, package, forge = _run(conn, forge_root, tmp_path, model_server)
    assert outcome == "reviewing"
    points = _by_name(verify.verify(package, rerun=False))
    assert points["approval"].verdict == verify.CONFIRMED
    assert "version 1" in points["approval"].detail
    assert "specification version 1" in forge.created[0]["body"]

    # The same package, saying nobody approved it.
    _writable(package)
    manifest = evidence.read_manifest(package)
    manifest["spec"]["approved"] = None
    _reseal(package, manifest)
    points = _by_name(verify.verify(package, rerun=False))
    assert points["approval"].verdict == verify.REFUTED

    # An approval of another text is no approval of this one.
    manifest["spec"]["approved"] = {"sha256": "0" * 64, "by": "panel", "at": "x",
                                    "protected_paths": []}
    _reseal(package, manifest)
    points = _by_name(verify.verify(package, rerun=False))
    assert points["approval"].verdict == verify.REFUTED
