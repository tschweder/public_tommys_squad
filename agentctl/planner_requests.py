"""agentctl/planner_requests.py — the Planner asks, the builder answers.

The Planner holds no repository, no checkout and no Forgejo token,
and the Project Outline it reads holds a project's structure and no
file body — so its test paths and its Acceptance Command stayed a guess. The
human chose **capped reads** (2026-10-21): one file at a time, at most 16 KiB of
text per answer (a longer file, up to :data:`READ_TOTAL_LIMIT_BYTES`, in pieces
the request names), at most the project's ``limits.planner_reads`` reads per
Planner session (60 unless the project sets another number; each piece of
16 KiB is one read), and a refusal for ``.git/``, the exchange directory, the
project's Protected Paths and every path ``.gitignore`` or ``.plannerignore``
matches.

A read is therefore a **row the builder answers**, the same pattern as the
endpoint probe:

- the **Planner** resolves the project, refuses a read over its session's cap and
  inserts one ``pending`` row naming the path and the commit the project's latest
  Project Outline was rendered at (:func:`request_read`), then waits for the
  answer (:func:`wait`);
- the **builder** claims the pending rows, exports the commit the row names from
  its own clone of the default branch — never a Task's checkout — applies the
  rules and writes the answer back (:func:`answer_reads`).

Everything a repository wrote is **data**: the file's text is screened by
``textscan`` and redacted by the sink's one redaction function on the way in, so
the row and the Planner both hold the screened text, and the Planner's tool
returns it under ``UNTRUSTED_HEADER``. A read decides nothing:
no gate, Task state, branch or pull request is computed from this table, and the
export is thrown away when the answer is written.

**The Acceptance Probe is the second row of the same shape.** Even with
a project's Acceptance convention written down, the Planner cannot know
whether the command it proposes *runs* until a gate runs it — after the human
released the Task and a Worker spent tokens. So the Planner asks for one run
(:func:`request_probe`, at most :data:`PROBES_PER_SESSION` per session and only
for a command that references ``$TOMSQUAD_JUNIT`` — a command the gate could
never grade is refused before a row exists) and the builder answers it
(:func:`answer_probes`): a clean export of the outline's commit, then the
command through the **gate's own runner** (:func:`gates.run_acceptance`) in a
fresh sealed Sandbox, under the gate's own deadline (:data:`PROBE_DEADLINE_S`),
and the exit code, whether a JUnit report was written, its counts and the
output's last :data:`OUTPUT_TAIL_BYTES` written back. **Red before the tests
exist is the expected answer**: what a probe tells the Planner is whether its
command runs and writes a report at all.

The probe decides nothing: it writes no branch, no
commit, no pull request and no Task state, and no gate, Task state, branch or
pull request reads ``acceptance_probes``. The run is what a gate would run —
one runner, never a second way to run an Acceptance Command — and the Sandbox is
the gate's own, created by the gate's own factory with the gate's labels, so the
Sandbox's seal holds for it unchanged.

Both requests share one limit and one shape: :data:`WAIT_S` is how long the
Planner waits, and a row nobody answered stays ``pending`` for the builder's next
pass rather than being lost.

The role is the lock: the Planner may insert a request and read it back,
the builder may read every row and update only the answer columns, and neither
may delete one. The row is the record of what was asked and what came back.
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import (debuglog, gates, outline, outline_refresh, projects, sandbox,
               settings, stages, textscan)

COMPONENT = "planner.requests"

#: The most bytes of text one read answers. A longer file is answered **in
#: pieces**: the request names where its piece begins (``offset_chars``), and
#: the answer carries that piece and the whole file's size, so a Planner never
#: takes a piece for the whole file. In the bmd comparison of 2026-12-13 the
#: contract (21,408 bytes) was refused whole, and the owner pasted it into the
#: conversation twice.
READ_LIMIT_BYTES = 16384

#: The largest file a read answers at all, in pieces of ``READ_LIMIT_BYTES``.
#: Over it the refusal names the size and this limit. Four answers: a contract,
#: a specification or a long module fits, and a file that does not is one the
#: Planner should not plan from whole — each piece counts against
#: the session's cap of reads (:func:`reads_cap`).
READ_TOTAL_LIMIT_BYTES = 4 * READ_LIMIT_BYTES

#: The project setting that caps how many reads one Planner session may make.
#: A read the rules refused counts too: it is still a read the Planner asked
#: for, and the cap bounds the work it can make the builder do rather than the
#: number of successes. It was a fixed twenty, which a weak Planner met in a
#: project of a handful of small files; a project sets its own now.
READS_SETTING = "limits.planner_reads"

#: The cap of a project that sets none: the catalog's own default, read from
#: the catalog so the two numbers cannot disagree.
READS_PER_SESSION = settings.entry_for(READS_SETTING).default

#: The probe's cap, declared here because this module is the one place the two
#: request kinds' limits live.
PROBES_PER_SESSION = 5

#: The most bytes of the command's own output the answer keeps. The end of
#: the output is where a runner says what failed, and a bound is what stops a
#: command that printed without end from filling the Queue.
OUTPUT_TAIL_BYTES = 2048

#: The exit code the Sandbox reports for a command its own
#: ``timeout -s KILL`` stopped — ``sandbox.Sandbox.exec`` sets it, and it is what
#: "the command was stopped at the deadline" is recorded as. A run is only
#: *called* stopped when it also lasted at least the deadline: the same code is
#: what the kernel reports for a kill it performed itself, and that is not this.
STOPPED_EXIT_CODE = 137

#: How long the Planner waits for an answer. The row is not lost when it runs
#: out: it stays ``pending`` and the builder answers it on its next pass.
WAIT_S = 60.0

#: The probe's deadline is the gate's own acceptance deadline, reused rather than
#: restated: a probe runs exactly what a gate would run.
PROBE_DEADLINE_S = gates.ACCEPTANCE_TIMEOUT

#: How often :func:`wait` looks for the answer.
POLL_S = 0.05

#: The rows the state machine knows: a request is ``pending`` until the builder
#: answers it with text or refuses it with a reason.
PENDING = "pending"
ANSWERED = "answered"
REFUSED = "refused"

#: The table the Planner's reads live in.
READS_TABLE = "planner_reads"

#: The table the Planner's probes live in.
PROBES_TABLE = "acceptance_probes"

#: The tables :func:`wait` polls, and no others: a table name is never taken from
#: a caller unchecked.
REQUESTS = (READS_TABLE, PROBES_TABLE)

#: The gate's own command runner, held under this module's own name.
#: A probe does not bring a runner of its own: it calls **this** function, which
#: is ``gates.run_acceptance`` itself — the same Sandbox, the same command line,
#: the same report read and the same deadline a Task's gate gets.
run_acceptance = gates.run_acceptance

#: The one lock that guards the swap below. A caller that brings a Sandbox
#: factory (a test, and only a test) has the gate's own factory name swapped for
#: the length of one run; two such runs must not interleave.
_FACTORY_LOCK = threading.Lock()


class RequestRefused(ValueError):
    """The Planner may not ask for this read: one line, never a traceback."""


@dataclass(frozen=True)
class _ProjectRef:
    """The project facts one export and one set of rules needs, from its row."""

    id: int
    slug: str
    owner: str
    repo: str
    default_branch: str
    protected_paths: tuple
    #: The project's overlay image, so its probe runs in the same image a
    #: gate of that project would use (``sandbox.image_for``).
    worker_image: str | None = None


class _Answer(NamedTuple):
    """What one read answered: the screened piece, or the reason it was refused.

    Exactly one of ``refused`` and ``text`` is set. ``text`` is the piece that
    begins at ``offset`` (a character position in the whole screened text) and
    ``bytes`` its size; ``total_chars`` and ``total_bytes`` are the whole
    text's, so the Planner knows where the file ends. ``flags`` are the names
    ``textscan`` raised on the whole text — evidence the human reads, never a
    verdict.
    """

    refused: str | None
    text: str | None
    flags: tuple
    bytes: int
    offset: int = 0
    total_chars: int | None = None
    total_bytes: int | None = None


# ---------------------------------------------------------------------------
# The export: the builder's own, and the one seam a test replaces
# ---------------------------------------------------------------------------


def export(project, commit, work):
    """A clean export of ``commit`` under ``work`` — ``outline_refresh``'s own.

    The same function the Project Outline is rendered from: a clone of the
    project's default branch with the bot's credential passed per command, and
    the commit's blobs written under ``work``. Reusing it is the point — one
    export path in the builder, never a second one invented for reads, and never
    a Task's checkout.

    A test replaces this attribute to drive the rules without a repository.
    """
    return outline_refresh.export(project, commit, work)


# ---------------------------------------------------------------------------
# The Planner's side
# ---------------------------------------------------------------------------


def request_read(conn, *, project, path, session, offset=0, commit=None) -> int:
    """Insert one ``pending`` read as the Planner, and return its id.

    ``offset`` names the piece: where in the file's text, in characters, the
    answer begins (0 for the start). ``commit`` pins a later piece to the commit
    the first piece was read at, so the pieces of one file are one file even
    when a new Project Outline lands between them; without it the read is
    answered at the latest outline's commit.

    Three refusals happen **before** a row exists, because each of them is a fact
    the Planner's own role can read and a row nobody could answer is worse than a
    refusal:

    - an unknown project slug;
    - a read over the session's own cap (:func:`reads_cap`, the project's
      ``limits.planner_reads``), counted from the rows the session already has —
      including the ones that were refused;
    - a project with no Project Outline yet, because a read is answered **at a
      commit** and there is none to name.

    ``session`` is the Planner session the call came from; the MCP door holds
    none (``None``), and its reads share one nameless bucket. Everything else is
    decided where the tree is: the builder holds the commit, the ignore files and
    the project's facts.
    """
    row = conn.execute("SELECT id FROM projects WHERE slug = %s",
                       (project,)).fetchone()
    if row is None:
        raise RequestRefused(f"unknown project {project!r}")
    project_id = row[0]

    name = str(path or "").strip()
    if not name:
        raise RequestRefused("`path` is required and must name one file")

    used = _reads_used(conn, session)
    cap = reads_cap(project)
    if used >= cap:
        raise RequestRefused(
            f"this Planner session has asked for {used} reads already, and the"
            f" cap is {cap} reads per session — the file the"
            " request needs must come from the Project Outline or from the"
            f" human, or the owner raises the project's {READS_SETTING}.")

    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise RequestRefused("`offset` is a whole number of characters, 0 or more")

    commit = commit or _latest_outline(conn, project_id)
    if commit is None:
        raise RequestRefused(
            f"{project!r} has no Project Outline yet: a read is answered from the"
            " commit the builder rendered one at, and it renders one for every"
            " new head of the default branch.")

    request_id = conn.execute(
        "INSERT INTO planner_reads (project_id, session, path, commit_sha,"
        " offset_chars) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (project_id, session, name, commit, offset)).fetchone()[0]
    conn.commit()
    return request_id


def reads_cap(project) -> int:
    """How many reads one Planner session may make in ``project``.

    The project's ``limits.planner_reads``, read from its file as the Scheduler
    reads every setting; a project with no file, or one the loader refuses,
    has the catalog's default (:data:`READS_PER_SESSION`).
    """
    try:
        return int(projects.settings_for(project)[0].get(READS_SETTING))
    except Exception:  # noqa: BLE001 — a broken file never lifts the cap
        return READS_PER_SESSION


def reads_left(conn, *, project, session) -> tuple[int, int]:
    """``(left, cap)``: the reads this session may still make in ``project``.

    Counted exactly as :func:`request_read` counts before it inserts a row, so
    the number an answer names is the number the next request meets.
    """
    cap = reads_cap(project)
    return max(cap - _reads_used(conn, session), 0), cap


def _reads_used(conn, session) -> int:
    """How many reads one session has already asked for, refused ones included."""
    if session is None:
        row = conn.execute(
            "SELECT count(*) FROM planner_reads WHERE session IS NULL").fetchone()
    else:
        row = conn.execute("SELECT count(*) FROM planner_reads WHERE session = %s",
                           (session,)).fetchone()
    conn.commit()
    return int(row[0])


def _latest_outline(conn, project_id: int) -> str | None:
    """The commit of a project's latest Project Outline, or ``None``."""
    row = conn.execute(
        "SELECT commit_sha FROM project_outlines WHERE project_id = %s"
        " ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    conn.commit()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# The Planner's side, second request kind: one Acceptance Probe
# ---------------------------------------------------------------------------


def request_probe(conn, *, project, command, session) -> int:
    """Insert one ``pending`` probe as the Planner, and return its id.

    Four refusals happen **before** a row exists, because each is a fact the
    Planner's own role can read and a row nobody could answer is worse than a
    refusal:

    - an unknown project slug;
    - a blank command;
    - a command that does not reference ``$TOMSQUAD_JUNIT``: a probe runs the
      command through the gate's own runner, and the gate reads its verdict from
      that report, so a command without it could never be graded;
    - a probe over the session's own cap (:data:`PROBES_PER_SESSION`), counted
      from the rows the session already has — including the ones that were
      refused — and a project with no Project Outline yet, because a probe is
      answered **at a commit** and there is none to name.

    ``session`` is the Planner session the call came from; the MCP door holds
    none (``None``), and its probes share one nameless bucket. Everything else is
    decided where the tree and the Sandbox are: the builder holds the commit and
    the runner.
    """
    row = conn.execute("SELECT id FROM projects WHERE slug = %s",
                       (project,)).fetchone()
    if row is None:
        raise RequestRefused(f"unknown project {project!r}")
    project_id = row[0]

    text = str(command or "").strip()
    if not text:
        raise RequestRefused("`command` is required and must name one command")
    if stages.JUNIT_VARIABLE not in text \
            and stages.JUNIT_VARIABLE_BRACED not in text:
        raise RequestRefused(
            f"the command must write its JUnit report to {stages.JUNIT_VARIABLE}:"
            f" {text!r} — a probe runs exactly what a gate would run, and the gate"
            " reads its verdict from that report")

    used = _probes_used(conn, session)
    if used >= PROBES_PER_SESSION:
        raise RequestRefused(
            f"this Planner session has asked for {used} probes already, and the"
            f" cap is {PROBES_PER_SESSION} probes per session — a probe runs a"
            " real command in a real Sandbox, so spend them on the commands you"
            " are about to file.")

    commit = _latest_outline(conn, project_id)
    if commit is None:
        raise RequestRefused(
            f"{project!r} has no Project Outline yet: a probe is answered from the"
            " commit the builder rendered one at, and it renders one for every"
            " new head of the default branch.")

    request_id = conn.execute(
        "INSERT INTO acceptance_probes (project_id, session, command, commit_sha)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (project_id, session, text, commit)).fetchone()[0]
    conn.commit()
    return request_id


def _probes_used(conn, session) -> int:
    """How many probes one session has already asked for, refused ones included."""
    if session is None:
        row = conn.execute(
            "SELECT count(*) FROM acceptance_probes WHERE session IS NULL").fetchone()
    else:
        row = conn.execute(
            "SELECT count(*) FROM acceptance_probes WHERE session = %s",
            (session,)).fetchone()
    conn.commit()
    return int(row[0])


def wait(conn, table, id, timeout_s=WAIT_S) -> dict:
    """Poll one request row until the builder answers it, or ``timeout_s`` ends.

    The answer is the **row's own state**: the caller reads ``state`` and says
    what it means, so this function decides nothing. A row still ``pending`` when
    the wait ends is returned as it is — the request stays queued and the builder
    answers it on its next pass — so a builder that is down or busy costs the
    Planner one plain message and never the row.

    ``table`` is one of :data:`REQUESTS`; anything else is a caller's mistake and
    raises rather than reaching a statement (a table name is never taken from a
    caller unchecked).
    """
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        row = _row(conn, table, id)
        if row is None:
            raise RequestRefused(f"no {table} row {id}")
        if row["state"] != PENDING:
            return row
        if time.monotonic() >= deadline:
            return row
        time.sleep(POLL_S)


def _row(conn, table: str, id) -> dict | None:
    """One request row as a dict of its columns, or ``None`` when it is absent."""
    if table not in REQUESTS:
        raise ValueError(f"unknown request table: {table!r}")
    cursor = conn.execute(f"SELECT * FROM {table} WHERE id = %s", (id,))
    row = cursor.fetchone()
    conn.commit()
    if row is None:
        return None
    return dict(zip([column.name for column in cursor.description], row))


# ---------------------------------------------------------------------------
# The builder's side
# ---------------------------------------------------------------------------


# The claim is the endpoint probe's own idiom (``ProbeRunner._CLAIM``): the row
# is locked for this transaction with ``FOR UPDATE SKIP LOCKED``, so two builder
# loops answering at once never take the same row, and the lock is held until the
# answer is committed. The state is written as itself, because a row lock is
# taken by an UPDATE and ``state`` is one of the columns the builder may write.
_CLAIM = (
    "UPDATE planner_reads SET state = 'pending'"
    " WHERE id = (SELECT id FROM planner_reads WHERE state = 'pending'"
    "             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
    " RETURNING id, project_id, session, path, commit_sha, offset_chars")

# The write is guarded by the state the claim left, so a row another pass
# answered while this one was rolled back is never overwritten.
_FINISH = (
    "UPDATE planner_reads SET state = %s, text = %s, refused = %s,"
    " total_chars = %s, total_bytes = %s,"
    " answered_at = now() WHERE id = %s AND state = 'pending'")


def answer_reads(conn, workspace) -> int:
    """Answer every pending read, from a clean export of the commit it names.

    Returns how many rows it answered. ``workspace`` is the builder's own
    checkout root: the export of one commit is written into a temporary
    directory of its own under it — exactly as the outline refresh makes its own
    — and removed whatever happens, so nothing of a read survives beside a
    checkout.

    The claim and the answer share one transaction, so the row stays locked while
    the export and the rules run and a second builder loop skips it. A row whose
    answer raised — an export that failed, a project that is gone — is recorded
    as **refused**, with the failure as its reason rather than a traceback: the
    Planner is told at once that it will not get the file, which is more use than
    waiting for a timeout, and the failure is one ``planner.read_refused`` event.
    """
    answered = 0
    while True:
        claim = conn.execute(_CLAIM).fetchone()
        if claim is None:
            conn.commit()
            return answered
        request_id, project_id, session, path, commit, offset = claim

        try:
            answer = _answer_for(_project(conn, project_id), path, commit,
                                 workspace, offset)
        except Exception as error:
            # The claim rolls back with this, so the row is pending again if the
            # write below does not land.
            conn.rollback()
            answer = _Answer(
                refused=f"the builder could not answer: {type(error).__name__}:"
                        f" {_one_line(error)}",
                text=None, flags=(), bytes=0, offset=offset)

        if not _finish(conn, request_id, answer):
            conn.rollback()
            continue
        conn.commit()
        answered += 1
        _emit(project_id, session, path, commit, answer)


def _project(conn, project_id: int) -> _ProjectRef:
    """One project's own facts, read from the queue as the builder's role."""
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, protected_paths,"
        " worker_image FROM projects WHERE id = %s", (project_id,)).fetchone()
    conn.commit()
    if row is None:
        raise RequestRefused(f"no project {project_id}")
    return _ProjectRef(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                       default_branch=row[4], protected_paths=tuple(row[5] or ()),
                       worker_image=row[6])


def _finish(conn, request_id: int, answer: _Answer) -> bool:
    """Write one answer back; ``False`` when the row is no longer pending."""
    cursor = conn.execute(_FINISH, (
        REFUSED if answer.refused else ANSWERED, answer.text, answer.refused,
        answer.total_chars, answer.total_bytes, request_id))
    return cursor.rowcount == 1


def _emit(project_id: int, session, path: str, commit: str, answer: _Answer) -> None:
    """One event per answered row: what it read, or what it refused and why.

    The two kinds are this component's own contract: the flags
    ``textscan`` raised on a repository's text ride along as evidence, and they
    change nothing about the answer.
    """
    fields = {"session": session, "path": path, "commit": commit,
              "bytes": answer.bytes, "flags": list(answer.flags),
              "offset": answer.offset, "total_bytes": answer.total_bytes}
    if answer.refused:
        fields["refused"] = answer.refused
    debuglog.emit(COMPONENT, "planner.read_refused" if answer.refused
                  else "planner.read_answered", project=project_id, **fields)


def _answer_for(project, path, commit, workspace, offset=0) -> _Answer:
    """One read answered from a clean export of ``commit`` in ``workspace``."""
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"read-{project.id}-", dir=str(root)))
    try:
        return read_at(export(project, commit, work), project, path, offset)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# The builder's side, second request kind: one Acceptance Probe
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ProbeAnswer:
    """What one probe answered: the run's facts, or the reason it did not run.

    A refused probe carries ``refused`` and nothing else; an answered one carries
    the exit code, whether a JUnit report was read, the report's counts when there
    is one, and the screened tail of the command's own output. ``stopped`` is the
    over-the-deadline fact, and it decides nothing: the Planner reads it and
    judges for itself.
    """

    exit_code: int | None = None
    junit_written: bool | None = None
    tests: int | None = None
    failures: int | None = None
    errors: int | None = None
    tail: str | None = None
    flags: tuple = ()
    stopped: bool = False
    refused: str | None = None


# The claim is the reads' own idiom: the row is locked for this transaction with
# ``FOR UPDATE SKIP LOCKED``, so two builder loops answering at once never take
# the same row, and the lock is held until the answer is committed. One probe is
# answered at a time — each one is a real Sandbox and a real command — and the
# state is written as itself, because a row lock is taken by an UPDATE.
_PROBE_CLAIM = (
    "UPDATE acceptance_probes SET state = 'pending'"
    " WHERE id = (SELECT id FROM acceptance_probes WHERE state = 'pending'"
    "             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
    " RETURNING id, project_id, session, command, commit_sha")

# The write is guarded by the state the claim left, so a row another pass
# answered while this one was rolled back is never overwritten.
_PROBE_FINISH = (
    "UPDATE acceptance_probes SET state = %s, exit_code = %s, junit_written = %s,"
    " tests_total = %s, tests_failed = %s, tests_errors = %s, output_tail = %s,"
    " answered_at = now() WHERE id = %s AND state = 'pending'")


def answer_probes(conn, workspace, sandbox_factory=None) -> int:
    """Answer every pending probe, through the gate's own runner.

    Returns how many rows it answered. ``workspace`` is the builder's own
    checkout root: the export of one commit is written into a temporary directory
    of its own under it — exactly as the outline refresh and a read make their own
    — and removed whatever happens, so nothing of a probe survives beside a
    checkout. At most one probe runs at a time, and this never runs inside a
    Task's own gate: it is the builder's background pass, on its own connection.

    ``sandbox_factory`` names the factory the **gate's own runner** creates its
    Sandbox through. The builder brings none — a probe's Sandbox is the gate's
    own, from the gate's own factory, with the gate's labels — and a caller that
    brings one (a test) has that single name swapped for the length of one run.

    The claim and the answer share one transaction, so the row stays locked while
    the export and the command run and a second builder loop skips it. A row whose
    probe raised — an export that failed, a project that is gone — is recorded as
    **refused**, with the failure as its reason rather than a traceback: the
    Planner is told at once that the command will not run, which is more use than
    waiting for a timeout, and the failure is one ``planner.probe_refused`` event.
    """
    answered = 0
    while True:
        claim = conn.execute(_PROBE_CLAIM).fetchone()
        if claim is None:
            conn.commit()
            return answered
        request_id, project_id, session, command, commit = claim
        labels = _probe_labels(conn)

        try:
            answer = _probe_for(_project(conn, project_id), command, commit,
                                workspace, sandbox_factory, labels)
        except Exception as error:
            # The claim rolls back with this, so the row is pending again if the
            # write below does not land.
            conn.rollback()
            answer = _ProbeAnswer(
                refused=f"the builder could not run it: {type(error).__name__}:"
                        f" {_one_line(error)}")

        if not _finish_probe(conn, request_id, answer):
            conn.rollback()
            continue
        conn.commit()
        answered += 1
        _emit_probe(project_id, session, command, commit, answer)


def _probe_for(project, command, commit, workspace, sandbox_factory,
               labels) -> _ProbeAnswer:
    """One probe run: a clean export, then the gate's own runner over it.

    The command is run **exactly** as a gate runs it — same function
    (:data:`run_acceptance`), same image, same report path, same deadline — in a
    fresh Sandbox on a clean export of the commit the row named, and the export is
    removed whatever happens. Nothing here writes a branch, a commit, a pull
    request or a Task state, and nothing that decides reads the answer.
    """
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"probe-{project.id}-", dir=str(root)))
    try:
        tree = export(project, commit, work)
        started = time.monotonic()
        with _at_the_gates_factory(sandbox_factory):
            run = run_acceptance(tree, command, image=_image_for(project),
                                 labels=labels, timeout=PROBE_DEADLINE_S)
        elapsed = time.monotonic() - started
        return _probe_answer(run, elapsed)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _image_for(project) -> str:
    """The image a gate of this project would use, from the row's own facts.

    ``sandbox.image_for`` reads a **mapping** (that is how the Scheduler calls
    it), so the two facts it needs are handed over as one: the project's slug and
    its overlay, if it has one.
    """
    row = {"slug": project.slug, "worker_image": project.worker_image}
    if not row["worker_image"]:
        return sandbox.image_for(row)
    # A project with an overlay of its own: `image_for` only names its image,
    # and the project's loop builds it before its first claim. A probe may come
    # before that — the Planner's first probe of the bmd comparison of
    # 2026-12-09 ended in "Unable to find image" — so it is built here if the
    # daemon does not hold it yet.
    return sandbox.ensure_project_image(row)


@contextlib.contextmanager
def _at_the_gates_factory(sandbox_factory):
    """Run one gate's-own-run with a Sandbox factory of the caller's (or none).

    ``gates.run_acceptance`` creates its Sandbox through the module name
    ``gates.Sandbox`` — that is the one factory the gate's own runs use, and the
    reason a probe's Sandbox is the gate's own: the same argv, the same seal and
    the same destruction on every path. A caller that brings a factory has
    that single name swapped for the length of one run and restored afterwards; a
    caller that brings none — the builder, always — leaves the gate's own factory
    in place and this generator touches nothing at all.
    """
    if sandbox_factory is None:
        yield
        return
    with _FACTORY_LOCK:
        original = gates.Sandbox
        gates.Sandbox = sandbox_factory
        try:
            yield
        finally:
            gates.Sandbox = original


def _probe_answer(run, elapsed_s: float) -> _ProbeAnswer:
    """One ``AcceptanceRun`` as the row records it.

    ``junit_written`` is whether the gate's own read found a report it could
    parse; a report that is absent, refused or unparseable answers false, and the
    note saying which is in the tail because the gate's runner put it there. A run
    is called **stopped** when it ended on the code the Sandbox reports for its
    own kill *and* lasted at least the deadline — the same code is what an
    out-of-memory kill gives, and that is not this.
    """
    summary = run.junit
    tail, flags = _tail(run.output)
    stopped = (run.exit_code == STOPPED_EXIT_CODE
               and elapsed_s >= float(PROBE_DEADLINE_S))
    return _ProbeAnswer(
        exit_code=run.exit_code,
        junit_written=summary is not None,
        tests=None if summary is None else summary.tests,
        failures=None if summary is None else summary.failures,
        errors=None if summary is None else summary.errors,
        tail=tail, flags=flags, stopped=stopped)


def _tail(output) -> tuple[str | None, tuple]:
    """The last :data:`OUTPUT_TAIL_BYTES` of a command's output, screened.

    The end of the output is where a runner says what failed, so the **tail** is
    what is kept; the cut falls on a character boundary, ``textscan`` removes what
    hides in the text and the sink's one redaction function removes a credential,
    exactly as it does for a file a repository wrote.
    """
    encoded = str(output or "").encode("utf-8")
    if not encoded:
        return None, ()
    kept = encoded[-OUTPUT_TAIL_BYTES:].decode("utf-8", errors="ignore")
    clean, flags = textscan.scan(kept)
    body = debuglog._redact(clean)
    return (body or None), tuple(flags)


def _probe_labels(conn) -> dict:
    """The gate's own labels for a run that belongs to no Task.

    A probe is the Planner's and the builder runs it outside every Task, so its
    Sandbox carries the role a gate's Sandboxes carry and the database this
    builder is in — never a task and never an epoch, because there is no execution
    to fence it to. The labels are what the seal's live read and the sweep find a
    container by.
    """
    labels = {"tomsquad.role": "gate"}
    database = _database_of(conn)
    if database:
        labels["tomsquad.db"] = database
    return labels


def _database_of(conn) -> str | None:
    """The database a connection is in, or ``None`` when it cannot say."""
    try:
        return conn.info.dbname
    except Exception:
        return None


def _finish_probe(conn, request_id: int, answer: _ProbeAnswer) -> bool:
    """Write one probe's answer back; ``False`` when the row is no longer pending."""
    cursor = conn.execute(_PROBE_FINISH, (
        REFUSED if answer.refused else ANSWERED, answer.exit_code,
        answer.junit_written, answer.tests, answer.failures, answer.errors,
        answer.refused or answer.tail, request_id))
    return cursor.rowcount == 1


def _emit_probe(project_id: int, session, command: str, commit: str,
                answer: _ProbeAnswer) -> None:
    """One event per answered probe: what it ran and what came back, or why not.

    The two kinds are this component's own contract. What the probe
    decided is nothing, and the fields say so: the exit code, whether a report was
    written, its counts, whether the command was stopped at the deadline, and the
    flags ``textscan`` raised on the command's own output as evidence.
    """
    fields = {"session": session, "command": command, "commit": commit,
              "exit_code": answer.exit_code, "junit_written": answer.junit_written,
              "tests": answer.tests, "failures": answer.failures,
              "errors": answer.errors, "stopped": answer.stopped,
              "flags": list(answer.flags)}
    if answer.refused:
        fields["refused"] = answer.refused
    debuglog.emit(COMPONENT, "planner.probe_refused" if answer.refused
                  else "planner.probe_answered", project=project_id, **fields)


# ---------------------------------------------------------------------------
# The rules — everything a read may and may not see
# ---------------------------------------------------------------------------


def read_at(tree, project, path, offset=0) -> _Answer:
    """One piece of one file of an exported tree, or why it may not be read.

    The whole answer is decided here, from the tree and the project's own facts:
    the rules (:func:`refusal_reason`), then the text — screened by ``textscan``
    and redacted by the sink's one redaction function, so a credential in a
    project's file never reaches the row, the Planner or the debug sink's
    fields. The whole file is screened and redacted **before** it is cut, so a
    piece boundary never splits a credential past the redaction; the piece is
    the text from ``offset`` on, at most ``READ_LIMIT_BYTES`` of it, ending on a
    whole character. Nothing here writes, calls a model or opens a network.
    """
    name = _normalised(path)
    refused = refusal_reason(tree, project, name)
    if refused:
        return _Answer(refused=refused, text=None, flags=(), bytes=0,
                       offset=offset)
    data = (Path(tree) / name).read_bytes()
    clean, flags = textscan.scan(data.decode("utf-8"))
    body = debuglog._redact(clean)
    total_bytes = len(body.encode("utf-8"))
    if offset and offset >= len(body):
        return _Answer(
            refused=(f"offset {offset} is past the end of {name!r}: the file has"
                     f" {len(body)} characters ({total_bytes} bytes)"),
            text=None, flags=(), bytes=0, offset=offset,
            total_chars=len(body), total_bytes=total_bytes)
    piece = _piece(body, offset)
    return _Answer(refused=None, text=piece, flags=tuple(flags),
                   bytes=len(piece.encode("utf-8")), offset=offset,
                   total_chars=len(body), total_bytes=total_bytes)


def _piece(body: str, offset: int) -> str:
    """At most ``READ_LIMIT_BYTES`` of ``body`` from ``offset``, whole characters."""
    head = body[offset:offset + READ_LIMIT_BYTES].encode("utf-8")
    return head[:READ_LIMIT_BYTES].decode("utf-8", errors="ignore")


def refusal_reason(tree, project, path) -> str | None:
    """Why this path may not be read, or ``None`` when it may.

    Every rule, in the order it is asked here, because the
    two names a path carries — the repository's own metadata and the exchange
    directory — must be named as themselves rather than read as an absence:

    1. an absolute path, and a path with ``..`` in it, which never resolve;
    2. a path under ``.git/`` or ``.tomsquad/`` (the exchange
       directory), whatever the ignore files say;
    3. a path the commit's ``.gitignore`` or ``.plannerignore`` matches, through
       the Project Outline's own predicate (``outline.ignored``);
    4. a built-in Protected Path — the runner configuration every project
       has (``projects.DEFAULT_PROTECTED_PATHS``): the Acceptance convention
       is where the Planner learns how the tests run. A path the project's own
       list protects is read: no Worker may change it, and the Planner has to
       know it;
    5. a symlink, a directory, or a path the commit does not hold;
    6. a file over ``READ_TOTAL_LIMIT_BYTES`` — the reason names the size and
       the limit; a file up to it is read in pieces of ``READ_LIMIT_BYTES`` —
       and a file that is not UTF-8 text.
    """
    name = _normalised(path)
    if not name:
        return "the path is empty"
    if _absolute(name):
        return (f"an absolute path ({name!r}): a read names a path inside the"
                " project")

    parts = name.split("/")
    if any(part == ".." for part in parts):
        return (f"a path with `..` in it ({name!r}): a read never climbs out of"
                " the project")
    for directory in (".git", ".tomsquad"):
        if directory in parts:
            return (f"a path under `{directory}/` ({name!r}): the repository's own"
                    " metadata and the exchange directory are never read")

    if _ignored(tree, name):
        return (f"a path `.gitignore` or `.plannerignore` matches ({name!r}): the"
                " project's own ignore files are honoured")
    if _protected(project, name):
        return (f"a built-in Protected Path ({name!r}): the runner configuration"
                " is the human's, and the Acceptance convention is where its"
                " command is read. A path the project's own list protects is"
                " readable")

    target = Path(tree) / name
    if target.is_symlink():
        return f"a symlink ({name!r}): the builder never follows one"
    if not target.exists():
        return f"the commit does not hold this path ({name!r})"
    if target.is_dir():
        return f"a directory ({name!r}): a read names one file"
    if not target.is_file():
        return f"not a regular file ({name!r})"

    size = target.stat().st_size
    if size > READ_TOTAL_LIMIT_BYTES:
        return (f"{size} bytes, over the total read limit: a file of at most"
                f" {READ_TOTAL_LIMIT_BYTES} bytes is read, in pieces of at most"
                f" {READ_LIMIT_BYTES} bytes each")
    data = _head(target)
    if b"\0" in data:
        return f"a binary file ({name!r}): a read returns text"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return f"not UTF-8 text ({name!r}): a read returns text"
    return None


def _normalised(path) -> str:
    """A path as the rules talk about it: posix, without a leading ``./``.

    A leading ``/`` is **kept**, because ``_absolute`` is asked before anything
    resolves the path: stripping it first would turn ``/etc/passwd`` into a
    relative name and read whatever the tree holds under ``etc/``.
    """
    name = str(path or "").replace("\\", "/").strip()
    while name.startswith("./"):
        name = name[2:]
    return name


def _absolute(name: str) -> bool:
    """Whether a path is absolute, in either spelling a caller may send."""
    return name.startswith("/") or (len(name) > 1 and name[1] == ":")


def _ignored(tree, name: str) -> bool:
    """Whether either ignore file of that commit matches the path.

    The predicate is the Project Outline's own: ``.plannerignore`` wins
    where it disagrees with ``.gitignore``, negation and directory patterns
    included. It is handed the commit's own paths, because a directory pattern
    must not fire on an unrelated file of the same name.
    """
    root = Path(tree)
    files = [path.relative_to(root).as_posix() for path in root.rglob("*")
             if path.is_file() and not path.is_symlink()]
    return outline.ignored(root, files)(name)


def _protected(project, name: str) -> bool:
    """Whether one path is a built-in Protected Path — runner configuration.

    The project's own list is not asked. What a project protects no Worker may
    change, and the path gates see to that; the Planner still has to read it.
    In the bmd comparison of 2026-12-09 the owner protected the contract and
    the examples, and the Planner could then read none of what it was to plan
    against.
    """
    return any(gates.matches(name, pattern)
               for pattern in projects.DEFAULT_PROTECTED_PATHS)


def _head(target: Path) -> bytes:
    """The whole file — at most ``READ_TOTAL_LIMIT_BYTES`` by now — for the text
    rules: a piece is only ever cut from a file that is UTF-8 throughout."""
    with target.open("rb") as handle:
        return handle.read(READ_TOTAL_LIMIT_BYTES + 1)


def _one_line(error) -> str:
    """One error as a single line: a reason a model reads, never a traceback."""
    message = " ".join(str(error).split())
    return message or error.__class__.__name__
