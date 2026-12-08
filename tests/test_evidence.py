"""tests/test_evidence.py — the Evidence Package: its chain, its seal, its tap.

A package is the record of one Task Execution that a third party checks without
this deployment: every entry in the order it was made, each naming the hash of
the one before it, and a manifest whose own hash is the chain's last entry. These
tests build packages by hand — no model, no Sandbox, no queue — and then change
one thing at a time: an entry, the order, a blob, a file, the manifest, the
signature. Each change must be *refuted by name*, because a verifier that only
says "something is off" proves as little as one that says nothing.

The packages a real Task Execution writes, and the gates ``verify`` runs again,
are in ``tests/test_evidence_carry.py`` (the Docker tier).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, evidence, verify  # noqa: E402

MANIFEST = {"outcome": "green", "commits": {"base": "a" * 40}}


def _package(tmp_path, *, entries=3, seal=True):
    """A small package: some entries, one blob, one file, and the seal."""
    recorder = evidence.Recorder(tmp_path / "package")
    for number in range(entries):
        recorder.entry("test.step", {"number": number})
    recorder.entry("test.output", {"tool": "run"}, content="3 passed\n", name="result")
    recorder.file("junit/red.xml", b"<testsuite/>", run="red")
    sealed = recorder.seal(dict(MANIFEST)) if seal else None
    return recorder, sealed


def _lines(directory) -> list:
    return [json.loads(line) for line in
            (Path(directory) / evidence.LOG).read_text().splitlines()]


def _rewrite(directory, entries) -> None:
    path = Path(directory) / evidence.LOG
    os.chmod(path, 0o644)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))


def _verdicts(points) -> dict:
    return {point.name: point.verdict for point in points}


def _refuted(points) -> list:
    return [point for point in points if point.verdict == verify.REFUTED]


# --- the chain ----------------------------------------------------------------


def test_every_entry_names_the_hash_of_the_one_before_it(tmp_path):
    recorder, sealed = _package(tmp_path)
    entries = _lines(recorder.directory)

    assert [entry["seq"] for entry in entries] == list(range(1, len(entries) + 1))
    assert entries[0]["prev"] == evidence.GENESIS
    for before, after in zip(entries, entries[1:]):
        assert after["prev"] == before["hash"]
    for entry in entries:
        assert entry["hash"] == evidence.entry_hash(entry)
    # The root is the last entry's hash, and the manifest carries it.
    manifest = evidence.read_manifest(recorder.directory)
    assert manifest["chain"] == {"algorithm": "sha256", "entries": len(entries),
                                 "root": entries[-1]["hash"]}
    assert sealed.root == entries[-1]["hash"]


def test_the_manifest_is_under_the_root(tmp_path):
    """The chain's last entry is the hash of the manifest's own facts, so the
    root covers them: a manifest cannot be swapped under an honest chain."""
    recorder, _ = _package(tmp_path)
    manifest = evidence.read_manifest(recorder.directory)
    last = _lines(recorder.directory)[-1]

    assert last["kind"] == "evidence.manifest"
    assert last["fields"]["sha256"] == evidence.manifest_hash(manifest)
    assert manifest["schema"] == evidence.SCHEMA
    assert manifest["outcome"] == "green"


def test_an_untouched_package_is_confirmed(tmp_path):
    recorder, sealed = _package(tmp_path)

    points = verify.chain_points(recorder.directory, root=sealed.root)

    assert not _refuted(points)
    assert _verdicts(points)["chain"] == verify.CONFIRMED
    assert _verdicts(points)["manifest"] == verify.CONFIRMED
    assert _verdicts(points)["files"] == verify.CONFIRMED


def test_a_changed_entry_is_refuted_and_named(tmp_path):
    recorder, _ = _package(tmp_path)
    entries = _lines(recorder.directory)
    entries[1]["fields"]["number"] = 99
    _rewrite(recorder.directory, entries)

    chain = next(point for point in verify.chain_points(recorder.directory)
                 if point.name == "chain")

    assert chain.verdict == verify.REFUTED
    assert "entry 2" in chain.detail


def test_a_changed_entry_with_its_hash_recomputed_breaks_the_next_link(tmp_path):
    """A forger who fixes the entry's own hash has moved the problem one entry
    on — and one who fixes every later hash has changed the root."""
    recorder, sealed = _package(tmp_path)
    entries = _lines(recorder.directory)
    entries[1]["fields"]["number"] = 99
    entries[1]["hash"] = evidence.entry_hash(entries[1])
    _rewrite(recorder.directory, entries)
    chain = next(point for point in verify.chain_points(recorder.directory)
                 if point.name == "chain")
    assert chain.verdict == verify.REFUTED
    assert "entry 3" in chain.detail

    for before, after in zip(entries, entries[1:]):
        after["prev"] = before["hash"]
        after["hash"] = evidence.entry_hash(after)
    _rewrite(recorder.directory, entries)
    points = verify.chain_points(recorder.directory, root=sealed.root)
    assert _verdicts(points)["chain"] == verify.CONFIRMED   # self-consistent again
    assert _verdicts(points)["manifest"] == verify.REFUTED  # but not the sealed root
    assert _verdicts(points)["anchor"] == verify.REFUTED


def test_a_removed_entry_is_refuted(tmp_path):
    recorder, _ = _package(tmp_path)
    entries = _lines(recorder.directory)
    del entries[2]
    _rewrite(recorder.directory, entries)

    assert _verdicts(verify.chain_points(recorder.directory))["chain"] == verify.REFUTED


def test_a_changed_blob_is_refuted(tmp_path):
    recorder, _ = _package(tmp_path)
    blob = next(entry["blob"] for entry in _lines(recorder.directory) if entry["blob"])
    path = Path(recorder.directory) / evidence.BLOBS / blob["sha256"]
    os.chmod(path, 0o644)
    path.write_text("4 passed\n")

    blobs = next(point for point in verify.chain_points(recorder.directory)
                 if point.name == "blobs")

    assert blobs.verdict == verify.REFUTED
    assert blob["sha256"][:12] in blobs.detail


def test_a_replaced_file_is_refuted(tmp_path):
    recorder, _ = _package(tmp_path)
    path = Path(recorder.directory) / evidence.FILES / "junit" / "red.xml"
    os.chmod(path, 0o644)
    path.write_bytes(b"<testsuite><testcase name='x'/></testsuite>")

    files = next(point for point in verify.chain_points(recorder.directory)
                 if point.name == "files")

    assert files.verdict == verify.REFUTED
    assert "junit/red.xml" in files.detail


def test_a_changed_manifest_is_refuted(tmp_path):
    recorder, _ = _package(tmp_path)
    path = Path(recorder.directory) / evidence.MANIFEST
    manifest = json.loads(path.read_text())
    manifest["outcome"] = "green, honestly"
    os.chmod(path, 0o644)
    path.write_text(json.dumps(manifest))

    points = verify.chain_points(recorder.directory)

    assert _verdicts(points)["manifest"] == verify.REFUTED


def test_a_root_from_elsewhere_must_match(tmp_path):
    """The root the pull request names is the anchor a package is held to."""
    recorder, sealed = _package(tmp_path)

    assert _verdicts(verify.chain_points(
        recorder.directory, root=sealed.root))["anchor"] == verify.CONFIRMED
    assert _verdicts(verify.chain_points(
        recorder.directory, root="f" * 64))["anchor"] == verify.REFUTED
    # Without one the point says so instead of passing silently.
    assert _verdicts(verify.chain_points(
        recorder.directory))["anchor"] == verify.NOT_CHECKED


def test_an_unsealed_package_is_refuted(tmp_path):
    recorder, _ = _package(tmp_path, seal=False)

    points = verify.chain_points(recorder.directory)

    assert _verdicts(points)["manifest"] == verify.REFUTED


# --- the seal -----------------------------------------------------------------


def test_a_sealed_package_takes_no_further_entry(tmp_path):
    recorder, _ = _package(tmp_path)
    before = (Path(recorder.directory) / evidence.LOG).read_bytes()

    with pytest.raises(evidence.Sealed):
        recorder.entry("late", {})
    with pytest.raises(evidence.Sealed):
        recorder.seal(dict(MANIFEST))

    assert (Path(recorder.directory) / evidence.LOG).read_bytes() == before
    for path in Path(recorder.directory).rglob("*"):
        if path.is_file():
            assert not path.stat().st_mode & 0o222, path


def test_a_package_is_never_opened_over_an_existing_one(tmp_path):
    _package(tmp_path)

    with pytest.raises(evidence.EvidenceError):
        evidence.Recorder(tmp_path / "package")


# --- the tap: an execution's own events ----------------------------------------


def test_the_events_of_an_execution_reach_its_package_and_no_other(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    mine = evidence.begin(project=1, task=7, epoch=2)
    other = evidence.begin(project=1, task=8, epoch=1)

    debuglog.emit("scheduler", "scheduler.gate", project=1, task=7, epoch=2,
                  attempt=5, gate="red", passed=True, detail="1 tests")
    debuglog.emit_blob("agent", "tool.result", "result", "3 passed\n",
                       project=1, task=7, epoch=2, attempt=5)
    debuglog.emit("scheduler", "scheduler.gate", project=1, task=8, epoch=1,
                  gate="paths", passed=False, detail="x")
    debuglog.emit("builder", "builder.heartbeat")
    mine.seal({})
    other.seal({})

    kinds = [(entry["kind"], entry["attempt"]) for entry in _lines(mine.directory)]
    assert kinds == [("scheduler.gate", 5), ("tool.result", 5),
                     ("evidence.manifest", None)]
    gate = _lines(mine.directory)[0]
    assert gate["fields"] == {"gate": "red", "passed": True, "detail": "1 tests"}
    result = _lines(mine.directory)[1]
    assert evidence.read_blob(mine.directory, result["blob"]) == b"3 passed\n"
    assert [entry["fields"].get("gate") for entry in _lines(other.directory)
            ] == ["paths", None]


def test_nothing_reaches_a_package_once_it_is_sealed(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=1, task=7, epoch=2)
    recorder.seal({})

    debuglog.emit("scheduler", "scheduler.reviewing", project=1, task=7, epoch=2)

    assert [entry["kind"] for entry in _lines(recorder.directory)] == [
        "evidence.manifest"]
    assert debuglog._failures() == 0


def test_a_blob_of_bytes_is_recorded_like_one_of_text(tmp_path, monkeypatch):
    """The gates hand their output over as bytes."""
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=1, task=7, epoch=2)

    debuglog.emit_blob("gates", "gate.acceptance", "output", "1 failed\n".encode(),
                       task=7, epoch=2)
    recorder.seal({})

    entry = _lines(recorder.directory)[0]
    assert evidence.read_blob(recorder.directory, entry["blob"]) == b"1 failed\n"


def test_a_secret_never_reaches_a_package(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=1, task=7, epoch=2)

    debuglog.emit_blob("agent", "tool.result", "result",
                       "Authorization: Bearer abc123def456\n", task=7, epoch=2)
    recorder.seal({})

    entry = _lines(recorder.directory)[0]
    assert b"abc123def456" not in evidence.read_blob(recorder.directory, entry["blob"])


def test_a_request_s_messages_are_stored_once_each(tmp_path, monkeypatch):
    """Every request repeats the conversation before it. Stored whole, sixty
    turns are sixty copies of the first message; stored by message, the second
    request adds only what the first did not have — and reads back whole."""
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=1, task=7, epoch=2)
    first = [{"role": "system", "content": "s" * 5000},
             {"role": "user", "content": "the briefing"}]
    second = first + [{"role": "assistant", "content": "ok"}]

    for messages in (first, second):
        debuglog.emit_blob("agent", "model.request", "messages",
                           json.dumps(messages), task=7, epoch=2)
    recorder.seal({})

    one, two = _lines(recorder.directory)[:2]
    assert json.loads(evidence.read_blob(recorder.directory, one["blob"])) == first
    assert json.loads(evidence.read_blob(recorder.directory, two["blob"])) == second
    stored = sum(path.stat().st_size for path in
                 (Path(recorder.directory) / evidence.BLOBS).iterdir())
    assert stored < 7000
    assert not _refuted(verify.chain_points(recorder.directory))


def test_what_a_package_could_not_record_is_counted_in_its_manifest(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=1, task=7, epoch=2)
    monkeypatch.setattr(recorder, "entry",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")))
    debuglog.emit("scheduler", "scheduler.gate", task=7, epoch=2, gate="red")
    monkeypatch.undo()
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))

    recorder.seal({})

    assert evidence.read_manifest(recorder.directory)["lost"] == 1
    complete = next(point for point in verify.chain_points(recorder.directory)
                    if point.name == "complete")
    assert complete.verdict == verify.REFUTED


def test_a_package_that_cannot_be_opened_is_named_and_stops_nothing(
        tmp_path, monkeypatch):
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(blocked))

    recorder = evidence.begin(project=1, task=7, epoch=2)

    assert not recorder.available
    assert recorder.reason
    recorder.entry("anything", {})
    recorder.file("junit/red.xml", b"")
    assert recorder.seal({}) is None


# --- a package its builder never sealed -----------------------------------------


def test_a_package_a_stopped_builder_left_open_is_sealed_as_crashed(
        tmp_path, monkeypatch):
    """A builder that is killed seals nothing. The next one closes what it
    finds, so the record of the execution that died is whole up to its last
    entry and says how it ended."""
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=4, task=9, epoch=2)
    recorder.entry("model.request", {"turn": 1}, content="[]", name="messages")
    recorder.file("spec.json", "{}")
    debuglog.untap(9, 2)          # the process is gone
    done = evidence.begin(project=4, task=10, epoch=1)
    done.seal({"outcome": "green"})

    sealed = evidence.seal_orphans()

    assert [seal.directory for seal in sealed] == [recorder.directory]
    manifest = evidence.read_manifest(recorder.directory)
    assert manifest["outcome"] == "crashed"
    assert manifest["package"] == {"project_id": 4, "task": 9, "epoch": 2}
    assert manifest["files"] == {"spec.json": evidence.sha256(b"{}")}
    assert not _refuted(verify.chain_points(recorder.directory))
    assert evidence.seal_orphans() == []     # and only once


def test_an_entry_torn_by_the_crash_is_dropped_and_counted(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    recorder = evidence.begin(project=4, task=9, epoch=2)
    recorder.entry("scheduler.gate", {"gate": "red"})
    debuglog.untap(9, 2)
    with open(recorder.directory / evidence.LOG, "a") as log:
        log.write('{"seq": 2, "kind": "tool.resu')     # the write that never ended

    evidence.seal_orphans()

    assert [entry["kind"] for entry in _lines(recorder.directory)] == [
        "scheduler.gate", "evidence.manifest"]
    assert evidence.read_manifest(recorder.directory)["lost"] == 1
    points = verify.chain_points(recorder.directory)
    assert _verdicts(points)["chain"] == verify.CONFIRMED
    assert _verdicts(points)["complete"] == verify.REFUTED


# --- the optional signature ----------------------------------------------------


def _keypair(tmp_path, name="owner"):
    if shutil.which("openssl") is None:
        pytest.skip("the signature needs openssl")
    key = tmp_path / f"{name}.pem"
    public = tmp_path / f"{name}.pub.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                    "ec_paramgen_curve:P-256", "-out", str(key)],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out",
                    str(public)], check=True, capture_output=True)
    return key, public


def test_a_package_is_signed_with_the_key_the_owner_named(tmp_path, monkeypatch):
    key, public = _keypair(tmp_path)
    _, stranger = _keypair(tmp_path, "stranger")
    monkeypatch.setenv("EVIDENCE_SIGNING_KEY", str(key))
    recorder, sealed = _package(tmp_path)

    assert sealed.signed
    assert _verdicts(verify.chain_points(
        recorder.directory, public_key=public))["signature"] == verify.CONFIRMED
    assert _verdicts(verify.chain_points(
        recorder.directory, public_key=stranger))["signature"] == verify.REFUTED
    # A signature nobody asked to check is reported, never assumed good — and
    # a signed package is not confirmed until it was.
    unasked = verify.chain_points(recorder.directory, root=sealed.root)
    assert _verdicts(unasked)["signature"] == verify.NOT_CHECKED
    assert verify.overall(unasked) == verify.NOT_CHECKED


def test_without_a_key_a_package_is_unsigned_and_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("EVIDENCE_SIGNING_KEY", raising=False)
    recorder, sealed = _package(tmp_path)

    assert not sealed.signed
    assert not (Path(recorder.directory) / evidence.SIGNATURE).exists()
    points = verify.chain_points(recorder.directory, root=sealed.root)
    signature = next(point for point in points if point.name == "signature")
    assert signature.verdict == verify.NOT_CHECKED
    assert "unsigned" in signature.detail
    # It claims no signature, so none stands between it and "confirmed".
    assert verify.overall(points) == verify.CONFIRMED


def test_a_public_key_demands_a_signature(tmp_path, monkeypatch):
    """Asked to check a signature, a package without one is refuted."""
    _, public = _keypair(tmp_path)
    monkeypatch.delenv("EVIDENCE_SIGNING_KEY", raising=False)
    recorder, _ = _package(tmp_path)

    assert _verdicts(verify.chain_points(
        recorder.directory, public_key=public))["signature"] == verify.REFUTED


# --- the reader's side ---------------------------------------------------------


def test_the_packages_of_a_task_are_listed_by_epoch(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    evidence.begin(project=3, task=7, epoch=1).seal({"outcome": "refused"})
    evidence.begin(project=3, task=7, epoch=2).seal({"outcome": "green"})
    evidence.begin(project=3, task=70, epoch=1).seal({"outcome": "green"})
    open_one = evidence.begin(project=3, task=7, epoch=3)

    listed = evidence.packages(project=3, task=7)

    assert [(item["epoch"], item["sealed"], item["outcome"]) for item in listed] == [
        (1, True, "refused"), (2, True, "green"), (3, False, None)]
    assert [item["proof"] for item in listed] == [0, 0, 0]
    assert all(len(item["root"]) == 64 for item in listed[:2])
    open_one.seal({})


def test_a_proof_on_a_later_default_branch_is_a_package_beside_its_execution_s(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path))
    evidence.begin(project=3, task=7, epoch=2).seal({"outcome": "green"})
    evidence.begin(project=3, task=7, epoch=2, proof=1).seal({"outcome": "needs_rebase"})
    evidence.begin(project=3, task=7, epoch=2, proof=2).seal({"outcome": "green"})

    listed = evidence.packages(project=3, task=7)

    assert [(item["epoch"], item["proof"], item["outcome"]) for item in listed] == [
        (2, 0, "green"), (2, 1, "needs_rebase"), (2, 2, "green")]
    assert evidence.package_dir(3, 7, 2, 2).name == "t7-e2-p2"


def test_the_summary_for_a_pull_request_names_the_root_and_the_command(tmp_path):
    recorder, sealed = _package(tmp_path)

    text = evidence.pull_section(sealed, link="https://panel.example/#/tasks/7")

    assert sealed.root in text
    assert "verify" in text
    assert "https://panel.example/#/tasks/7" in text
