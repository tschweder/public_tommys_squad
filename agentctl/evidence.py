"""agentctl/evidence.py — the Evidence Package of one Task Execution.

A Task ends in a pull request, and a pull request is a claim: *these tests were
red, this change made them green, and nothing else moved*. The package is what
that claim is checked against by someone who trusts neither this deployment nor
a model — a directory that holds everything the Scheduler saw, in the order it
saw it, and that ``agentctl/verify.py`` reads with Docker and git and nothing
else: no model, no queue, no panel.

One package per **Task Execution** — the Task and its claim epoch — whatever
its end: green, refused, abandoned or crashed. It is a directory:

- ``log.jsonl`` — every entry in the order it was made. An entry names its
  sequence number, what it records, the hash of the blob that holds its full
  payload, and ``prev``, the hash of the entry before it; its own ``hash`` is
  the sha256 of the rest, in canonical JSON. Changing, removing or reordering
  an entry breaks the link after it.
- ``blobs/<sha256>`` — the payloads, by content: the conversation of every
  model request, every reply, every tool result, every gate's output.
- ``files/`` — what a reader opens by name: the specification, the JUnit
  reports, the configuration the gates ran under. Each is an entry of the
  chain too.
- ``commits.bundle`` — the Task's commits as a git bundle, so they can be
  checked after the branch is gone. Its own hash is an entry.
- ``manifest.json`` — the summary ``verify`` starts from. The chain's **last**
  entry is the sha256 of the manifest's facts, and the manifest then names that
  entry's hash as the ``root``: one value covers the log, the blobs, the files
  and the manifest, and it is the value the pull request and the event stream
  repeat.
- ``manifest.sig`` — optional, the owner's signature over ``manifest.json``.

A hash chain proves that a package is *whole and unchanged since it was
sealed*; by itself it does not prove who sealed it, because whoever can rewrite
every file can recompute every hash. Two things outside the directory close
that: the root is written into the pull request and the events table when the
package is sealed, and a deployment whose owner names a key
(``EVIDENCE_SIGNING_KEY``) signs the manifest. This module creates no key.

The log is fed by the event API: ``begin`` registers the execution with
``debuglog.tap``, and every event any component emits with this Task and epoch
— a model request with its conversation, a reply, a tool result, an endpoint's
error with its answer, a gate's verdict and its output — becomes an entry, with
the same credential redaction the sink applies and no other. Recording is not
instrumentation, though: an entry that could not be written is counted, the
count is in the manifest (``lost``), and ``verify`` refuses a package that lost
one.

A request repeats the conversation before it, so sixty requests stored whole
are sixty copies of the first message. A request's messages are therefore
stored one blob each and the request's own blob lists them; ``read_blob`` puts
them back together.
"""

# debug: exempt — the package is the record; ``carry`` emits `evidence.sealed`

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import debuglog

SCHEMA = "tomsquad-evidence/1"

MANIFEST = "manifest.json"
LOG = "log.jsonl"
BLOBS = "blobs"
FILES = "files"
BUNDLE = "commits.bundle"
SIGNATURE = "manifest.sig"

#: What the first entry names as the hash before it.
GENESIS = "0" * 64

#: The marker of a blob stored as a list of its parts (a request's messages).
PARTS = "tomsquad-evidence-parts/1"

_ROOT_ENV = "AGENTCTL_EVIDENCE_ROOT"
_KEY_ENV = "EVIDENCE_SIGNING_KEY"
_PANEL_ENV = "PANEL_PUBLIC_URL"

# What the sink adds to a blob event for its own bookkeeping; the package
# names a blob by its hash instead.
_SINK_FIELDS = ("ts", "component", "kind", "project", "task", "epoch", "attempt",
                "name", "blob_written", "blob_path", "blob_bytes")


class EvidenceError(RuntimeError):
    """A package could not be opened, written or read."""


class Sealed(EvidenceError):
    """The package is sealed: it takes no further entry."""


@dataclass(frozen=True)
class Seal:
    """What sealing a package settled: where it is, its root, and its signature."""

    directory: Path
    root: str
    entries: int
    lost: int
    signed: bool
    unsigned_reason: str = ""


# --- canonical form -------------------------------------------------------------


def canonical(value) -> bytes:
    """The one rendering a hash is taken over: sorted keys, no whitespace, ASCII."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry_hash(entry: dict) -> str:
    """An entry's hash: everything it says except the hash itself."""
    return sha256(canonical({key: value for key, value in entry.items()
                             if key != "hash"}))


def manifest_hash(manifest: dict) -> str:
    """The manifest's hash as the chain's last entry records it.

    ``chain`` is left out because it names that entry's own hash — the root —
    which cannot be inside what the entry hashes.
    """
    return sha256(canonical({key: value for key, value in manifest.items()
                             if key != "chain"}))


# --- where packages live ---------------------------------------------------------


def root() -> Path:
    """``AGENTCTL_EVIDENCE_ROOT`` — beside the debug sink, and never pruned by it."""
    return Path(os.environ.get(_ROOT_ENV, "/var/lib/tomsquad/evidence"))


def package_dir(project, task, epoch, proof: int = 0) -> Path:
    """One directory per Task Execution: ``<root>/p<project>/t<task>-e<epoch>``.

    A proof the merge queue made of that execution's branch on a later default
    branch is a package of its own beside it: ``…-e<epoch>-p<n>``.
    """
    name = f"t{task}-e{epoch}" + (f"-p{proof}" if proof else "")
    return root() / f"p{project}" / name


# --- the recorder ----------------------------------------------------------------


class Recorder:
    """One open package: entries appended under a lock, then sealed once."""

    available = True
    reason = ""

    def __init__(self, directory):
        self.directory = Path(directory)
        if self.directory.exists():
            raise EvidenceError(f"{self.directory} already holds a package")
        (self.directory / BLOBS).mkdir(parents=True)
        (self.directory / FILES).mkdir()
        (self.directory / LOG).touch()
        self._lock = threading.RLock()
        self._seq = 0
        self._prev = GENESIS
        self._files: dict[str, str] = {}
        self._sealed = False
        self.lost = 0

    @classmethod
    def resume(cls, directory) -> "Recorder":
        """Reopen a package whose builder stopped before sealing it.

        The log is read back as far as it is whole: an entry the crash tore in
        two — or anything after it — is dropped and counted as lost, because a
        chain may only be continued from an entry that holds.
        """
        recorder = cls.__new__(cls)
        recorder.directory = Path(directory)
        recorder._lock = threading.RLock()
        recorder._seq, recorder._prev = 0, GENESIS
        recorder._files, recorder._sealed, recorder.lost = {}, False, 0
        path = recorder.directory / LOG
        kept = []
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines:
            try:
                entry = json.loads(line)
                whole = (entry["seq"] == recorder._seq + 1
                         and entry["prev"] == recorder._prev
                         and entry["hash"] == entry_hash(entry))
            except (ValueError, KeyError, TypeError):
                whole = False
            if not whole:
                break
            kept.append(line)
            recorder._seq, recorder._prev = entry["seq"], entry["hash"]
            if entry["kind"] == "evidence.file":
                recorder._files[entry["fields"]["path"]] = entry["fields"]["sha256"]
        if len(kept) != len(lines):
            recorder.lost = len(lines) - len(kept)
            path.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
        return recorder

    @property
    def sealed(self) -> bool:
        return self._sealed

    def entry(self, kind, fields=None, *, content=None, name=None,
              component="evidence", attempt=None, ts=None) -> dict:
        """Append one entry; ``content`` is its full payload, kept as a blob."""
        with self._lock:
            if self._sealed:
                raise Sealed(f"{self.directory} is sealed")
            blob = None
            if content is not None:
                data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
                blob = {"sha256": self._blob(kind, name, data), "bytes": len(data),
                        "name": name}
            entry = {"seq": self._seq + 1, "ts": time.time() if ts is None else ts,
                     "component": component, "kind": kind, "attempt": attempt,
                     "fields": dict(fields or {}), "blob": blob, "prev": self._prev}
            entry["hash"] = entry_hash(entry)
            with open(self.directory / LOG, "a", encoding="utf-8") as log:
                log.write(json.dumps(entry, ensure_ascii=True) + "\n")
            self._seq, self._prev = entry["seq"], entry["hash"]
            return entry

    def _blob(self, kind, name, data: bytes) -> str:
        """Store one payload by content; a request's messages one by one."""
        if kind == "model.request" and name == "messages":
            try:
                messages = json.loads(data)
            except ValueError:
                messages = None
            if isinstance(messages, list):
                parts = [self._store(canonical(message)) for message in messages]
                return self._store(canonical({PARTS: parts}))
        return self._store(data)

    def _store(self, data: bytes) -> str:
        digest = sha256(data)
        path = self.directory / BLOBS / digest
        if not path.exists():
            partial = path.with_name(f".{digest}.{threading.get_ident()}")
            partial.write_bytes(data)
            os.replace(partial, path)
        return digest

    def file(self, path, content, **fields) -> str:
        """Keep one named file under ``files/`` and record it in the chain."""
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise EvidenceError(f"{path} is not a path inside the package")
        with self._lock:
            if self._sealed:
                raise Sealed(f"{self.directory} is sealed")
            target = self.directory / FILES / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            digest = sha256(data)
            self._files[relative.as_posix()] = digest
            self.entry("evidence.file", {"path": relative.as_posix(),
                                         "sha256": digest, "bytes": len(data),
                                         **fields})
            return digest

    def json(self, path, value, **fields) -> str:
        """``file`` for a value, rendered so a person can read it."""
        return self.file(path, json.dumps(value, indent=2, sort_keys=True,
                                          ensure_ascii=False, default=str) + "\n",
                         **fields)

    def bundle(self, write) -> str | None:
        """Keep the Task's commits: ``write(path)`` produces the git bundle.

        A bundle that cannot be produced is an entry saying why — the package
        is then checked against a repository that still holds the commits.
        """
        with self._lock:
            if self._sealed:
                raise Sealed(f"{self.directory} is sealed")
            target = self.directory / BUNDLE
            try:
                write(target)
                digest = sha256(target.read_bytes())
            except Exception as error:  # noqa: BLE001 — recorded, never raised
                target.unlink(missing_ok=True)
                self.entry("evidence.bundle", {"sha256": None,
                                               "error": f"{type(error).__name__}: {error}"})
                return None
            self.entry("evidence.bundle", {"sha256": digest,
                                           "bytes": target.stat().st_size})
            return digest

    def observe(self, record: dict, content) -> None:
        """One event of this execution, from ``debuglog.tap``.

        Never raises into the emitter. What could not be recorded is counted,
        and the count is part of the manifest.
        """
        try:
            fields = {key: value for key, value in record.items()
                      if key not in _SINK_FIELDS}
            self.entry(record["kind"], fields, content=content,
                       name=record.get("name"), component=record["component"],
                       attempt=record.get("attempt"), ts=record.get("ts"))
        except Sealed:
            pass   # an event after the seal belongs to no package
        except Exception:  # noqa: BLE001
            with self._lock:
                self.lost += 1

    def seal(self, manifest: dict) -> Seal:
        """Write the manifest under the chain's root, sign it, and close.

        The last entry is the hash of the manifest's facts; the manifest then
        names that entry's hash. Nothing is appended afterwards and every file
        is made read-only — the chain, not the mode, is what proves it.
        """
        with self._lock:
            if self._sealed:
                raise Sealed(f"{self.directory} is sealed")
            body = {**manifest, "schema": SCHEMA, "lost": self.lost,
                    "files": dict(sorted(self._files.items()))}
            body = json.loads(json.dumps(body, default=str))
            last = self.entry("evidence.manifest", {"sha256": manifest_hash(body)})
            body["chain"] = {"algorithm": "sha256", "entries": last["seq"],
                             "root": last["hash"]}
            (self.directory / MANIFEST).write_text(
                json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            self._sealed = True
        signed, why = _sign(self.directory, os.environ.get(_KEY_ENV) or None)
        _read_only(self.directory)
        return Seal(directory=self.directory, root=last["hash"],
                    entries=last["seq"], lost=self.lost, signed=signed,
                    unsigned_reason=why)


class Unavailable:
    """The recorder of an execution whose package could not be opened.

    The execution still runs — a full disk must not hold a Task hostage — and
    everything that would have named a package names the reason instead, so a
    pull request without evidence says so in its own body.
    """

    available = False
    sealed = False
    lost = 0
    directory = None

    def __init__(self, reason: str):
        self.reason = reason

    def entry(self, *args, **kwargs) -> None:
        return None

    def file(self, *args, **kwargs) -> None:
        return None

    def json(self, *args, **kwargs) -> None:
        return None

    def bundle(self, *args, **kwargs) -> None:
        return None

    def observe(self, *args, **kwargs) -> None:
        return None

    def seal(self, manifest) -> None:
        return None


def begin(*, project, task, epoch, proof: int = 0):
    """Open this Task Execution's package and route its events into it.

    Returns a :class:`Recorder`, or an :class:`Unavailable` naming why there is
    none. The tap is removed when the package is sealed. ``proof`` opens the
    package of the merge queue's n-th proof of that execution instead.
    """
    try:
        recorder = _Tapped(package_dir(project, task, epoch, proof),
                           task=task, epoch=epoch)
    except (OSError, EvidenceError) as error:
        return Unavailable(f"{type(error).__name__}: {error}")
    debuglog.tap(task, epoch, recorder.observe)
    return recorder


class _Tapped(Recorder):
    """A recorder that receives its execution's events until it is sealed."""

    def __init__(self, directory, *, task, epoch):
        super().__init__(directory)
        self._tap = (task, epoch)

    def seal(self, manifest: dict) -> Seal:
        try:
            return super().seal(manifest)
        finally:
            debuglog.untap(*self._tap)


def seal_orphans() -> list:
    """Seal every package a stopped builder left open; the seals.

    Called by a builder as it starts, before it claims anything: no execution
    of this deployment is running then, so a package without a manifest is one
    whose builder died under it. It is closed as ``crashed`` with what its log
    holds — the Task itself is the reaper's, and gets a new execution and a new
    package.
    """
    seals = []
    for directory in sorted(root().glob("p*/t*-e*")):
        if (directory / MANIFEST).exists() or not (directory / LOG).is_file():
            continue
        try:
            project = int(directory.parent.name[1:])
            task, _, epoch = directory.name[1:].partition("-e")
            epoch, _, proof = epoch.partition("-p")
            identity = {"project_id": project, "task": int(task), "epoch": int(epoch)}
            if proof:
                identity["proof"] = int(proof)
            seals.append(Recorder.resume(directory).seal(
                {"outcome": "crashed", "package": identity,
                 "sealed_at": time.time()}))
        except (OSError, ValueError, EvidenceError):
            continue
    return seals


# --- the signature ----------------------------------------------------------------


def _sign(directory: Path, key) -> tuple[bool, str]:
    """Sign ``manifest.json`` with the owner's key, when the owner named one.

    The key is a file the owner created and mounted; nothing here generates,
    copies or prints one. ``openssl dgst -sha256 -sign`` writes the signature,
    and the matching public key is what ``verify --public-key`` takes.
    """
    if not key:
        return False, f"{_KEY_ENV} is not set"
    done = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key), "-out",
         str(directory / SIGNATURE), str(directory / MANIFEST)],
        capture_output=True)
    if done.returncode != 0:
        (directory / SIGNATURE).unlink(missing_ok=True)
        return False, "openssl could not sign with the configured key"
    return True, ""


def signature_holds(directory, public_key) -> bool:
    """Whether ``manifest.sig`` is ``public_key``'s signature over the manifest."""
    directory = Path(directory)
    done = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(public_key), "-signature",
         str(directory / SIGNATURE), str(directory / MANIFEST)],
        capture_output=True)
    return done.returncode == 0


def _read_only(directory: Path) -> None:
    for path in directory.rglob("*"):
        if path.is_file():
            os.chmod(path, 0o444)


# --- reading a package ------------------------------------------------------------


def read_manifest(directory) -> dict:
    """The manifest of a sealed package; ``EvidenceError`` when there is none."""
    path = Path(directory) / MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EvidenceError(f"{path}: {error}") from None
    if not isinstance(manifest, dict):
        raise EvidenceError(f"{path} is not a manifest")
    return manifest


def entries(directory) -> list:
    """The log's entries, in the file's own order."""
    path = Path(directory) / LOG
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]
    except (OSError, ValueError) as error:
        raise EvidenceError(f"{path}: {error}") from None


def read_blob(directory, blob) -> bytes:
    """A blob's payload as it was recorded, its parts put back together."""
    digest = blob["sha256"] if isinstance(blob, dict) else str(blob)
    data = (Path(directory) / BLOBS / digest).read_bytes()
    if data.startswith(b'{"' + PARTS.encode("ascii")):
        parts = json.loads(data)[PARTS]
        messages = [json.loads((Path(directory) / BLOBS / part).read_bytes())
                    for part in parts]
        return json.dumps(messages, ensure_ascii=False).encode("utf-8")
    return data


def blob_parts(directory, digest) -> list:
    """The blobs one blob is made of, or ``[]`` for an ordinary one."""
    data = (Path(directory) / BLOBS / digest).read_bytes()
    if data.startswith(b'{"' + PARTS.encode("ascii")):
        return list(json.loads(data)[PARTS])
    return []


def derived(directory) -> dict:
    """What a manifest repeats from its own log, read back from the log.

    The gate verdicts as the Scheduler recorded them, the models that were
    asked and the parameters each request carried, and the instruction hashes
    every attempt was pinned to. They are in the manifest so a reader need not
    walk the log, and ``verify`` checks the verdicts against it.
    """
    verdicts, models, instructions = [], [], []
    for entry in entries(directory):
        kind, fields = entry.get("kind"), entry.get("fields") or {}
        if kind == "scheduler.gate":
            verdicts.append({"attempt": entry.get("attempt"),
                             "position": fields.get("position"),
                             "gate": fields.get("gate"),
                             "passed": fields.get("passed"),
                             "detail": fields.get("detail")})
        elif kind == "model.request" and entry.get("blob") is None:
            # The request's own event; its conversation is a second entry.
            model = {key: fields.get(key) for key in
                     ("profile", "provider", "model", "endpoint_version", "parameters")}
            if model not in models:
                models.append(model)
        elif kind == "attempt.started":
            instructions.append({"attempt": entry.get("attempt"),
                                 **{key: fields.get(key) for key in
                                    ("prompt_sha256", "profile_sha256",
                                     "tool_contract_sha256")}})
        elif kind == "attempt.briefing":
            for pinned in instructions:
                if pinned["attempt"] == entry.get("attempt"):
                    pinned["briefing_sha256"] = (entry.get("blob") or {}).get("sha256")
    return {"verdicts": verdicts, "models": models, "instructions": instructions}


def packages(*, project, task) -> list:
    """The packages of one Task, oldest execution first, as a reader lists them."""
    found = []
    parent = root() / f"p{project}"
    prefix = f"t{task}-e"
    for directory in parent.glob(f"{prefix}*"):
        epoch, _, proof = directory.name[len(prefix):].partition("-p")
        try:
            item = describe(directory, epoch=int(epoch))
            item["proof"] = int(proof) if proof else 0
        except ValueError:
            continue
        found.append(item)
    return sorted(found, key=lambda item: (item["epoch"], item["proof"]))


def describe(directory, *, epoch=None) -> dict:
    """One package in a line: sealed or not, how it ended, and its root."""
    directory = Path(directory)
    item = {"epoch": epoch, "sealed": False, "outcome": None, "root": None,
            "entries": None, "lost": None,
            "signed": (directory / SIGNATURE).is_file()}
    try:
        manifest = read_manifest(directory)
    except EvidenceError:
        return item
    chain = manifest.get("chain") or {}
    item.update(sealed=True, outcome=manifest.get("outcome"),
                root=chain.get("root"), entries=chain.get("entries"),
                lost=manifest.get("lost"), sealed_at=manifest.get("sealed_at"),
                base=(manifest.get("commits") or {}).get("base"),
                # The version of the specification this execution ran against.
                spec_version=(manifest.get("spec") or {}).get("version"))
    return item


def archive(directory) -> bytes:
    """The whole package as one ``.tar.gz``, for a reader who takes it away."""
    directory = Path(directory)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(directory, arcname=directory.name)
    return buffer.getvalue()


# --- what the pull request says ---------------------------------------------------


def panel_link(task) -> str:
    """The Task's page in the panel, when the deployment names its address."""
    base = (os.environ.get(_PANEL_ENV) or "").strip().rstrip("/")
    return f"{base}/#/tasks/{task}" if base else ""


def _proven(manifest: dict) -> list:
    """The manifest in two lines: which commits, what the two runs said, where."""
    lines = []
    commits = manifest.get("commits") or {}
    tests = manifest.get("tests") or {}
    spec = manifest.get("spec") or {}
    if "approved" in spec:
        approved = spec.get("approved")
        lines.append(
            f"- specification version {spec.get('version')} `{spec['sha256'][:12]}`,"
            f" approved by {approved['by']} at {approved['at']}"
            if approved and approved.get("sha256") == spec.get("sha256") else
            f"- specification `{str(spec.get('sha256'))[:12]}` — **not approved**")
    steps = []
    if commits.get("base"):
        steps.append(f"base `{commits['base'][:12]}`")
    for role, label, run in (("test", "tests", "red"),
                             ("implementation", "implementation", "green")):
        if not commits.get(role):
            continue
        step = f"{label} `{commits[role][:12]}`"
        summary = (tests.get(run) or {}).get("summary")
        if summary:
            failing = summary["failures"] + summary["errors"]
            step += (f" ({run}: {failing} of {summary['tests']} failing)" if run == "red"
                     else f" ({run}: {summary['tests'] - failing} of"
                          f" {summary['tests']} passing)")
        steps.append(step)
    if steps:
        lines.append("- " + " → ".join(steps))
    image = ((manifest.get("environment") or {}).get("image") or {}).get("id")
    if image:
        lines.append(f"- image `{image[:19]}…`")
    return lines


def pull_section(seal, *, link: str = "", reason: str = "") -> str:
    """The short form a pull request carries: the root, what was proven on
    which commits, and how to check it."""
    if seal is None:
        return ("\n\nEvidence package:\n\n"
                f"- none — {reason or 'the package could not be written'}\n")
    try:
        proven = _proven(read_manifest(seal.directory))
    except EvidenceError:
        proven = []
    lines = ["", "", "Evidence package:", "",
             f"- root `{seal.root}` ({seal.entries} entries"
             + (", signed" if seal.signed else ", unsigned")
             + (f", {seal.lost} lost" if seal.lost else "") + ")",
             *proven,
             f"- package `{seal.directory.parent.name}/{seal.directory.name}`"
             + (f" — {link}" if link else ""),
             "- check it: `scripts/verify.sh <package> --repo <repository>"
             f" --root {seal.root}`"]
    return "\n".join(lines) + "\n"
