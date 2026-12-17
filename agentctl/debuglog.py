"""agentctl/debuglog.py — the event API.

Every component reports through this one API: ``emit()`` writes every
event to the ``events`` table (always on — it is the run history) and,
when debugging is switched on, also to the JSONL debug sink, with full
payloads in blobs. There is no inference from module paths and no
fallback component: components are declared in ``COMPONENTS`` and passed
explicitly to every call.

Instrumentation never changes behaviour: ``emit()`` and
``emit_blob()`` never raise into their caller — every failure is
swallowed and counted. The database writer is asynchronous and bounded;
when its buffer is full it drops events and counts the drops.

The sink also reports its own health and keeps itself bounded:
a JSONL or blob write that fails is a
``debug.write_failed`` (at most once per directory per hour), drops are a
``debug.dropped`` carrying the count since the last report, and ``prune()``
removes the executions past ``AGENTCTL_DEBUG_RETENTION_DAYS`` and then the
oldest until the sink is under ``AGENTCTL_DEBUG_MAX_TOTAL_BYTES``, never one
named in ``keep``. Health events go to the events table and never through the
JSONL sink — the file is what failed — and never through the bounded queue,
because a report that the queue is dropping events must not be dropped by it.

Redaction covers credentials only: every configured secret
value ``agentctl.config`` can see, plus credential-shaped text — Bearer
and Authorization values, the userinfo of URLs, ``token=``,
``password=`` and ``secret=`` values. Nothing else is redacted; the
events table and the sink contain real Target Project source. A field
whose value the payload's JSON cannot carry is stored as its ``repr``,
redacted like any other text, so one exotic value never costs the whole
event.

A Task Execution's Evidence Package is fed from here: ``tap`` registers
one observer for a Task and its claim epoch, and every event emitted with that
pair is handed to it — the record as the events table gets it and, for a blob
event, the whole redacted payload, whether or not the sink is switched on. The
observer is the package's own (``agentctl/evidence.py``); the sink only routes,
and an observer that raises costs the emitter nothing.
"""

from __future__ import annotations

import json
import os
import queue as _queue_mod
import re
import shutil
import threading
import time
from pathlib import Path

# ``psycopg`` is **not** imported here, and that is deliberate. It is a
# pin of the application image, and a human's machine does not have it — so a
# module-level import in the sink would put the driver in the import closure of
# every module that imports the sink for its ``emit``, which is most of them: a
# human could not read a proof document on their own machine because a module
# they never asked for wanted a database. The one call that needs the driver is
# in :func:`_write_row`, where a missing driver is handled exactly like a refused
# connection. ``tests/test_host_commands.py`` pins this.

COMPONENT = "sink"

COMPONENTS = {
    "agent": "The agent loop: the builder's model client, tools and turn loop.",
    "agent_messages": "A Task's typed message traffic: the rows the store appends (or dedupes on their source) and reads forward.",
    "architecture": "The Architecture Model: its pre-screen, its client and the normalised graph.",
    "architecture.client": "TPH's own HTTP client for the Structurizr service: whether the handshake completes, and the tools it lists and calls.",
    "board.http": "The board server over HTTP: the client profile it serves, its refusals and its framing.",
    "board_mcp": "The Planner's board MCP server: its requests, tools and refusals.",
    "board_messages": "The exchange with an external client: the messages it screens, redacts, stores and reads.",
    "bootstrap": "The bootstrap service: the one-shot bring-up of a fresh device.",
    "builder": "The builder service: its loops, their supervision and its heartbeat.",
    "cases": "The Public-Source Cases: their manifests and the screening that proves a case's own red→green.",
    "checkout": "The Scheduler's checkout: clone, import, export, commit and push.",
    "cli": "The agentctl command line: which command ran and what it decided.",
    "codegraph": "The code graph: the pre-screen's refusals by reason and what an extraction counted.",
    "codegraph.store": "The code-graph snapshot store: the one insert-only row a claim records, with its status and counts.",
    "control": "The control plane: the builder_control row and the waker's notifications.",
    "decisions": "The Decision Record: what was read at a default-branch head or a Task's starting commit — its status, hash, entries and broken links.",
    "effects": "Durable effects: what the pump enqueued, performed, deferred and gave up on.",
    "endpoints": "Endpoint Settings: the resolver's snapshots, their changes and refusals.",
    "forge": "The Forgejo client: every request the manager makes to the forge.",
    "gates": "The Stage gates: parse checks and the Acceptance Command's own run.",
    "health": "The narrow first-party health board: each claim, its refusal, the beat it lost and the beat that failed.",
    "lesson.detector": "The lesson detector: fixed rules over the pass's own facts, and the five lessons they raise.",
    "lessons": "The lesson store: the pass's insert-only records, their stable signatures and their counts.",
    "lifecycle": "The builder's lifecycle loops: the reaper, the reconciler and what they settle.",
    "merge": "The human's merge tool: the guard's verdict and the one merge request.",
    "images": "The image addresses: the tag a build produced and the address it computed.",
    "release": "A release: the manifest it wrote, the pre-flight's refusals and the digests it named.",
    "worker.proposals": "A worker bundle: what was refused and why, and what passed.",
    "settings.proposals": "A Settings Proposal: what an agent asked to change, and what the human decided.",
    "starter": "The starter pull request of a new project: the builder opening it, the state the forge gives it, and whether a head or a Task's starting commit holds its files.",
    "worker.registry": "The Agent Profile registry projection: the records it read, the files it refused, and the statuses and origins it found.",
    "outline": "The Project Outline the builder renders for every new default-branch head: what it rendered, and what failed.",
    "panel": "The Planner panel: HTTP surface, sessions, auth, and the Planner's turns.",
    "panel.journey": "The click-through driver: one run over the panel's own routes, its step count and its first failure.",
    "planner.requests": "The Planner's reads and probes: the rows the Planner asks for, and the builder's answers.",
    "planner.tools": "The board's tool functions: what each tool did for the Planner, under either door.",
    "probe": "The endpoint probe: one tool request through a profile's Endpoint Settings.",
    "projector": "The Forgejo projection: the one writer of issues from the queue.",
    "proxy": "The panel's reverse proxy to TPH: relays and refusals.",
    "public.source": "The public-source pass authoring: the pinned prompt and the Planner's own Task, recorded verbatim.",
    "queue": "The PostgreSQL queue: schema migrations and lifecycle facts.",
    "replan": "The owner's re-plan of a failed Task: the decision it records once TPH started the turn, and every refusal.",
    "replay": "The replay corpus and the candidate registry: cases, candidates and their hashes.",
    "research": "The one egress: the searches it asks, the pages it reads and every refusal, with the session and the query or URL and never the page.",
    "sandbox": "The Worker sandbox: docker create/copy/exec/destroy and sweep.",
    "scheduler": "The Scheduler: claimed Tasks, their Stages, gate verdicts and pull requests.",
    "scheduler.attempt": "The shared Attempt seam: one Worker attempt's briefing, Sandbox, loop result and gate verdict, for live execution and Replay alike.",
    "sink": "The debug sink itself: its health and its own failures.",
    "skills": "The skill detector: suggestions raised from the Scheduler's own facts.",
    "tph.compact": "TPH's compaction of a long session: the span it summarised, and the summary it refused.",
    "tph.loop": "TPH's agent loop: one Planner turn, its model requests, its tool dispatch and its stop reason.",
    "tph.prompt": "The Planner's system message: prompts/planner.md followed by its approved skills.",
    "tph.prune": "Pruning a long tool result before it reaches the Planner's next request.",
    "tph.research": "The Planner's two research tools: every call that reached the sealed reader and every one the budget, a refusal or an absent reader stopped, with the session and the query or URL and never the page.",
    "tph.server": "The tph service's own HTTP surface: sessions, events, the server-sent event stream, messages, answers and archive.",
    "tph.sessions": "The Planner's session store: sessions created, and every event appended to one.",
    "tph.tools": "TPH's own tool dispatch: the board tools, the Structurizr tools and ask_user_question.",
}

_ENABLED_ENV = "AGENTCTL_DEBUG"
_ROOT_ENV = "AGENTCTL_DEBUG_ROOT"
_MAX_FIELD_ENV = "AGENTCTL_DEBUG_MAX_FIELD"
_MAX_EXEC_BYTES_ENV = "AGENTCTL_DEBUG_MAX_EXEC_BYTES"
_RETENTION_DAYS_ENV = "AGENTCTL_DEBUG_RETENTION_DAYS"
_MAX_TOTAL_BYTES_ENV = "AGENTCTL_DEBUG_MAX_TOTAL_BYTES"

_DEFAULT_MAX_FIELD = 20_000
_DEFAULT_MAX_EXEC_BYTES = 200 * 1024 * 1024  # 200 MiB of blobs per Task execution
_DEFAULT_RETENTION_DAYS = 14
_DEFAULT_MAX_TOTAL_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB of sink, all executions
_QUEUE_MAX = 10_000
_HEALTH_QUEUE_MAX = 100  # bounded for the same reason the event queue is
_CONNECT_TIMEOUT_S = 2
_WRITER_POLL_S = 0.2  # a writer waiting for work checks the health queue this often

# The sink's own health: one `debug.write_failed` per directory per hour,
# and one `debug.dropped` carrying the events dropped since the last report.
_WRITE_FAILED_INTERVAL_S = 3600.0
_DROPPED_REPORT_S = 60.0

_lock = threading.Lock()  # guards counters, configuration and per-directory state
_cond = threading.Condition(_lock)  # the same lock, with signaling for flush()

_enabled_cache: bool | None = None
_process_start = time.time()  # module import ~= process start

_dir_state: dict[str, dict] = {}  # exec-dir path -> blob budget and sequence
_write_reported: dict[str, float] = {}  # directory path -> when write failure was reported

_db_dsn: str | None = None
_queue: _queue_mod.Queue | None = None
_writer: threading.Thread | None = None
# The sink's own health events take this path, not the bounded queue: a report
# that the queue is dropping events must not itself be dropped by that queue.
_health_queue: list[dict] = []
_health_pending = 0
_enqueued = 0
_processed = 0
_dropped = 0
_dropped_reported = 0
_dropped_reported_at = 0.0
_failures_count = 0


_DROP = object()  # sentinel: the writer must release its connection


def _reset_state() -> None:
    """Test-only: forget the process caches and counters, and make the
    writer release its database connection (a test database cannot be
    dropped while the writer holds it)."""
    global _enabled_cache, _db_dsn, _enqueued, _processed, _dropped, _failures_count
    global _dir_state, _write_reported, _dropped_reported, _dropped_reported_at
    global _health_queue, _health_pending
    with _cond:
        _enabled_cache = None
        _db_dsn = None
        _enqueued = 0
        _processed = 0
        _dropped = 0
        _dropped_reported = 0
        _dropped_reported_at = 0.0
        _failures_count = 0
        _dir_state = {}
        _write_reported = {}
        _health_queue = []
        _health_pending = 0
        _taps.clear()
        if _queue is not None:
            try:
                _queue.put_nowait(_DROP)
            except _queue_mod.Full:
                pass  # the queue is full; the writer drops its connection on its next item
            else:
                _enqueued += 1
            deadline = time.monotonic() + 2.0
            while _processed < _enqueued and time.monotonic() < deadline:
                _cond.wait(deadline - time.monotonic())
        _cond.notify_all()


def _failures() -> int:
    """How many emit failures this process swallowed (the sink's own health)."""
    with _lock:
        return _failures_count


# ---------------------------------------------------------------------------
# The switch and where things land


def enabled() -> bool:
    """AGENTCTL_DEBUG truthy on 1/true/yes (case-insensitive), read once
    per process — changing it requires a restart. A disabled sink costs
    exactly one boolean check."""
    global _enabled_cache
    if _enabled_cache is None:
        _enabled_cache = os.environ.get(_ENABLED_ENV, "").strip().lower() in ("1", "true", "yes")
    return _enabled_cache


def _root() -> Path:
    return Path(os.environ.get(_ROOT_ENV, "/var/lib/tomsquad/debug"))


def exec_dir(project, task, epoch) -> Path:
    """One directory per Task execution: <root>/p<project>/t<task>-e<epoch>/."""
    return _root() / f"p{project}" / f"t{task}-e{epoch}"


def _process_dir(component: str) -> Path:
    """Events that belong to no Task: <root>/_process/<component>-<pid>-<start>/."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", component)
    return _root() / "_process" / f"{safe}-{os.getpid()}-{int(_process_start)}"


# ---------------------------------------------------------------------------
# Redaction — credentials only


_PATTERN_REDACTIONS = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-=]+"), "Bearer <redacted>"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)([^\r\n]*)", re.MULTILINE), r"\1<redacted>"),
    (re.compile(r'(?i)("?(?:token|password|passwd|secret)"?\s*[:=]\s*"?)[^"\s,}]+'), r"\1<redacted>"),
    (re.compile(r"(https?://)[^/@\s]+@"), r"\1<redacted>@"),  # userinfo in clone URLs
]


def _secret_values() -> list[str]:
    """The configured secrets of this process, read at call time."""
    try:
        from agentctl import config

        return config.secret_values()
    except Exception:
        return []


def _redact(text: str) -> str:
    for pattern, repl in _PATTERN_REDACTIONS:
        text = pattern.sub(repl, text)
    for secret in _secret_values():
        if secret and secret in text:
            text = text.replace(secret, "<redacted>")
    return text


def _max_field_bytes() -> int:
    try:
        return int(os.environ.get(_MAX_FIELD_ENV, _DEFAULT_MAX_FIELD))
    except ValueError:
        return _DEFAULT_MAX_FIELD


def _max_exec_bytes() -> int:
    try:
        return int(os.environ.get(_MAX_EXEC_BYTES_ENV, _DEFAULT_MAX_EXEC_BYTES))
    except ValueError:
        return _DEFAULT_MAX_EXEC_BYTES


def retention_days() -> int:
    """``AGENTCTL_DEBUG_RETENTION_DAYS`` (default 14).

    Read at call time, with the default when it is unset or not a number: a
    bad value costs the documented default, never an exception into a caller.
    """
    try:
        return int(os.environ.get(_RETENTION_DAYS_ENV, _DEFAULT_RETENTION_DAYS))
    except ValueError:
        return _DEFAULT_RETENTION_DAYS


def max_total_bytes() -> int:
    """``AGENTCTL_DEBUG_MAX_TOTAL_BYTES`` (default 5368709120)."""
    try:
        return int(os.environ.get(_MAX_TOTAL_BYTES_ENV, _DEFAULT_MAX_TOTAL_BYTES))
    except ValueError:
        return _DEFAULT_MAX_TOTAL_BYTES


def _text(value) -> str:
    """One field's text: redacted, and truncated past the field cap.

    A value the payload's JSON cannot carry is stored as its ``repr`` rather
    than losing the whole event — and a ``repr`` that raises
    cannot lose it either. The text is redacted like any other, because a
    repr can quote a secret as easily as a message can.
    """
    value = _redact(value)
    limit = _max_field_bytes()
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) > limit:
        kept = encoded[:limit].decode("utf-8", errors="ignore")
        return f"{kept}…[truncated {len(encoded) - limit} bytes]"
    return value


def _repr(value) -> str:
    """``repr(value)``, or a stand-in when even that raises."""
    try:
        return repr(value)
    except Exception:
        return f"<unserializable {type(value).__name__}>"


def _sanitize(value):
    """Redact and truncate one field value, recursively."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        # jsonb keys are strings anyway; a key that is not one is stored as
        # its repr so the event is never lost to an exotic key.
        return {k if isinstance(k, str) else _text(_repr(k)): _sanitize(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _text(_repr(value))


# ---------------------------------------------------------------------------
# Records


def _payload(record) -> dict:
    """What goes into the events row's payload: ts plus the event's own
    fields — the correlation key lives in its own columns."""
    return {
        key: value
        for key, value in record.items()
        if key not in ("component", "kind", "project", "task", "epoch", "attempt")
    }


# ---------------------------------------------------------------------------
# The sink's own health


def _health_record(kind: str, **fields) -> dict:
    """One health event's record, in the contract's key order."""
    record = {"ts": time.time(), "component": COMPONENT, "kind": kind, "project": None,
              "task": None, "epoch": None, "attempt": None}
    for key, value in fields.items():
        record[key] = _sanitize(value)
    return record


def _emit_health(kind: str, **fields) -> None:
    """Record one health event to the events table, and never raise.

    The sink's own health takes its own path to the writer. It is not written
    to the JSONL sink — the file is what failed — and it does not go through
    the bounded queue, because a report that the queue is dropping events must
    not be dropped by that same queue: it would report the drop with a drop,
    and the count would grow by one every time it spoke.
    """
    global _health_pending
    try:
        with _cond:
            if _queue is None or _db_dsn is None:
                return  # nothing is recording; there is nothing to report to
            _health_queue.append(_health_record(kind, **fields))
            _health_pending += 1
            # Bounded like the event queue: a database that stays away must not
            # let health reports grow without limit. The oldest goes first —
            # the newest report is the one worth keeping.
            while len(_health_queue) > _HEALTH_QUEUE_MAX:
                _health_queue.pop(0)
                _health_pending -= 1
            _cond.notify_all()
    except Exception:
        _bump_failures()


def _report_write_failed(directory: Path, error: BaseException) -> None:
    """One ``debug.write_failed`` per directory per hour, never raised.

    Called from the sink's own write paths, after ``_bump_failures()``: the
    count stays what it always was, and the event is what makes the failure
    legible when somebody reads the run.
    """
    try:
        key = str(directory)
        now = time.monotonic()
        with _lock:
            reported = _write_reported.get(key)
            if reported is not None and now - reported < _WRITE_FAILED_INTERVAL_S:
                return
            _write_reported[key] = now
        _emit_health("debug.write_failed", path=key,
                     error=f"{type(error).__name__}: {error}")
    except Exception:
        _bump_failures()


def _report_drops() -> int:
    """Record ``debug.dropped`` with the events dropped since the last report.

    Returns the count it reported — 0 when nothing new was dropped or when the
    interval has not passed. Called while the process is emitting, and by the
    pruner, so a process that drops events says so rather than going quiet.
    """
    global _dropped_reported, _dropped_reported_at
    try:
        with _lock:
            new = _dropped - _dropped_reported
            due = time.monotonic() - _dropped_reported_at >= _DROPPED_REPORT_S
            if new <= 0 or not due:
                return 0
            _dropped_reported = _dropped
            _dropped_reported_at = time.monotonic()
        _emit_health("debug.dropped", count=new, dropped_total=_dropped)
        return new
    except Exception:
        _bump_failures()
        return 0


# ---------------------------------------------------------------------------
# The database writer — one daemon thread per process, a bounded queue


def configure_db(dsn: str) -> None:
    """Start this process's event writer against ``dsn``. One thread per
    process; calling it again only re-points the DSN. Without it, nothing
    is written to the database."""
    global _queue, _writer, _db_dsn
    with _cond:
        if _queue is None:
            _queue = _queue_mod.Queue(maxsize=_QUEUE_MAX)
        _db_dsn = dsn
        _cond.notify_all()
    with _lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_writer_loop, name="tomsquad-events", daemon=True)
            _writer.start()


def _enqueue(record: dict) -> None:
    global _enqueued, _processed, _dropped
    dropped = False
    with _cond:
        if _queue is None or _db_dsn is None:
            return
        if _queue.full():
            # A drop is an accepted event that will never be written, so it
            # counts toward the drained total (flush()'s business) rather than
            # toward the written one — which is what a health report enqueued
            # right afterwards needs, to be waited for rather than assumed.
            _dropped += 1
            dropped = True
        else:
            _queue.put_nowait(record)
            _enqueued += 1
        _cond.notify_all()
    if dropped:
        # Outside the lock: reporting a drop emits, and emitting enquires.
        _report_drops()


def _writer_loop() -> None:
    global _processed, _health_pending
    conn = None
    conn_dsn: str | None = None
    while True:
        try:
            record = _queue.get(timeout=_WRITER_POLL_S)
        except _queue_mod.Empty:
            # Nothing ordinary to write; the health queue is what is waiting.
            with _cond:
                if _health_pending:
                    record = _health_queue.pop(0)
                    _health_pending -= 1
                else:
                    continue
        try:
            if record is _DROP:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
                conn_dsn = None
            else:
                conn, conn_dsn = _write_row(conn, conn_dsn, record)
        finally:
            with _cond:
                _processed += 1
                _cond.notify_all()


def _write_row(conn, conn_dsn, record: dict):
    """Write one record's row, (re)connecting as the DSN requires.

    Returns the connection and the DSN it is open on. A connection that raised
    is closed and forgotten, so the next record tries a fresh one — the old
    behaviour, kept in one place because the health queue is drained beside the
    ordinary one.

    The driver is imported here rather than at module level, so this is the only
    place in the sink that needs the database installed — and a machine without
    it lands in the same ``except`` a refused connection does, which is the
    point: the event is lost, the sink reports its own health, and nothing
    raises into whoever emitted.
    """
    import psycopg
    dsn = _db_dsn
    if dsn is None and conn is not None:
        # The configuration went away; release the connection.
        try:
            conn.close()
        except Exception:
            pass
        conn = None
        conn_dsn = None
    if dsn is not None:
        if conn is None or conn_dsn != dsn:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = None
            conn_dsn = None
            try:
                conn = psycopg.connect(dsn, autocommit=True, connect_timeout=_CONNECT_TIMEOUT_S)
                conn_dsn = dsn
            except Exception:
                conn = None
                _bump_failures()  # the event is lost; the sink reports its own health
        if conn is not None:
            try:
                conn.execute(
                    "INSERT INTO events (component, kind, project_id, task_id, epoch, attempt_id, payload)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        record["component"],
                        record["kind"],
                        record["project"],
                        record["task"],
                        record["epoch"],
                        record["attempt"],
                        json.dumps(_payload(record), ensure_ascii=False),
                    ),
                )
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
                conn_dsn = None
                _bump_failures()  # the event is lost; the sink's health reports it
    return conn, conn_dsn


def flush(timeout: float = 2.0) -> bool:
    """Wait for the queue to drain; True when every accepted event is
    written (or dropped) within ``timeout``.

    The sink's own health events count: they are rows too, and a caller that
    asked to flush wants them written, not merely enqueued.
    """
    deadline = time.monotonic() + timeout
    with _cond:
        while _processed + _dropped < _enqueued or _health_pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _cond.wait(remaining)
        return True


# ---------------------------------------------------------------------------
# The JSONL sink


def _write_jsonl(directory: Path, component: str, record: dict) -> None:
    """Append one line to the directory's component file.

    A write that fails counts the failure as it always did and
    also records ``debug.write_failed`` — at most once per
    directory per hour. The sink's own health events never come through here
    (``_emit_health`` writes them to the events table alone, because the file
    is what failed), so this cannot report a failure with the failing write.
    """
    try:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", record["component"])
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{safe}.jsonl"
        with _lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as error:
        _bump_failures()
        _report_write_failed(directory, error)


def _bump_failures() -> None:
    global _failures_count
    with _lock:
        _failures_count += 1


def _emit_record(record: dict) -> None:
    """One record to the events table, and to the sink when enabled."""
    _enqueue(record)
    if enabled():
        if record["task"] is None:
            directory = _process_dir(record["component"])
        else:
            directory = exec_dir(record["project"], record["task"], record["epoch"])
        _write_jsonl(directory, record["component"], record)


def _emit_unknown(component, kind, project, task, epoch, attempt) -> None:
    try:
        emit("sink", "sink.unknown_component", project=project, task=task, epoch=epoch,
             attempt=attempt, attempted_component=component, attempted_kind=kind)
    except Exception:
        _bump_failures()


# ---------------------------------------------------------------------------
# The tap — one observer per Task Execution

_taps: dict[tuple[int, int], object] = {}


def tap(task, epoch, observer) -> None:
    """Hand every event of this Task Execution to ``observer(record, content)``.

    ``content`` is a blob event's whole payload as redacted bytes, and ``None``
    for an event that has none. One observer per execution; a second
    registration replaces the first.
    """
    with _lock:
        _taps[(int(task), int(epoch))] = observer


def untap(task, epoch) -> None:
    """The execution is over: its events are nobody's to observe."""
    with _lock:
        _taps.pop((int(task), int(epoch)), None)


def _observer(task, epoch):
    """The execution's observer, or None — one dict lookup when nothing taps."""
    if not _taps or task is None or epoch is None:
        return None
    try:
        return _taps.get((int(task), int(epoch)))
    except (TypeError, ValueError):
        return None


def _tapped(observer, record: dict, content) -> None:
    try:
        observer(dict(record), content)
    except Exception:
        _bump_failures()


def _blob_bytes(content) -> bytes:
    """A blob's payload, redacted: text as it is, bytes decoded, a value as JSON."""
    if isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode("utf-8", errors="replace")
    elif isinstance(content, str):
        text = content
    else:
        text = json.dumps(content)
    return _redact(text).encode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# The API


def emit(component, kind, *, project=None, task=None, epoch=None, attempt=None, **fields) -> None:
    """Record one event: to the ``events`` table always, to the JSONL
    sink when debugging is on. Never raises; an unknown
    component records a sink ``sink.unknown_component`` event and
    nothing else."""
    try:
        if component not in COMPONENTS:
            return _emit_unknown(component, kind, project, task, epoch, attempt)
        record = {
            "ts": time.time(),
            "component": component,
            "kind": kind,
            "project": project,
            "task": task,
            "epoch": epoch,
            "attempt": attempt,
        }
        for key, value in fields.items():
            record[key] = _sanitize(value)
        _emit_record(record)
        observer = _observer(task, epoch)
        if observer is not None:
            _tapped(observer, record, None)
    except Exception:
        _bump_failures()


def emit_blob(component, kind, name, content, *, project=None, task=None, epoch=None, attempt=None, **fields) -> None:
    """Record an event whose full payload belongs in a blob — full
    transcripts and full command output are never truncated inline.
    The blob is written to ``blobs/<kind>-<n>`` in the
    event's directory; past ``AGENTCTL_DEBUG_MAX_EXEC_BYTES`` per
    directory it is not written and exactly one ``debug.cap_reached`` is
    emitted for that directory."""
    try:
        if component not in COMPONENTS:
            return _emit_unknown(component, kind, project, task, epoch, attempt)
        record = {
            "ts": time.time(),
            "component": component,
            "kind": kind,
            "project": project,
            "task": task,
            "epoch": epoch,
            "attempt": attempt,
            "name": name,
        }
        for key, value in fields.items():
            record[key] = _sanitize(value)

        blob_bytes = None
        blob_path = None
        blob_written = False
        over_cap = False
        just_crossed = False
        observer = _observer(task, epoch)
        if observer is not None:
            # The execution's Evidence Package takes the whole payload, with
            # the sink on or off and whatever the sink's own cap says.
            _tapped(observer, record, _blob_bytes(content))
        if enabled():
            if task is None:
                directory = _process_dir(component)
            else:
                directory = exec_dir(project, task, epoch)
            # A gate hands its output over as bytes; `json.dumps` refuses them,
            # and the refusal used to cost the whole event.
            encoded = _blob_bytes(content)
            redacted = encoded.decode("utf-8", errors="replace")
            key = str(directory)
            with _lock:
                state = _dir_state.setdefault(key, {"bytes": 0, "seq": 0, "capped": False})
                # Once a directory is over its budget it stays over it:
                # blobs_written stays false for the rest of the execution.
                over_cap = state["capped"] or state["bytes"] + len(encoded) > _max_exec_bytes()
                just_crossed = over_cap and not state["capped"]
                if over_cap:
                    state["capped"] = True
                else:
                    state["bytes"] += len(encoded)
                    state["seq"] += 1
                    seq = state["seq"]
            if not over_cap:
                blob_name = f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', kind)}-{seq}"
                try:
                    (directory / "blobs").mkdir(parents=True, exist_ok=True)
                    (directory / "blobs" / blob_name).write_text(redacted, encoding="utf-8")
                    blob_written = True
                    blob_path = f"blobs/{blob_name}"
                    blob_bytes = len(encoded)
                except Exception as error:
                    _bump_failures()
                    # The execution directory is what failed to take a write,
                    # and the unit the hour's one report is keyed on.
                    _report_write_failed(directory, error)

        record["blob_written"] = blob_written
        record["blob_path"] = blob_path
        if blob_bytes is not None:
            record["blob_bytes"] = blob_bytes
        _emit_record(record)
        if just_crossed:
            cap_record = {
                "ts": time.time(),
                "component": component,
                "kind": "debug.cap_reached",
                "project": project,
                "task": task,
                "epoch": epoch,
                "attempt": attempt,
                "max_exec_bytes": _max_exec_bytes(),
            }
            _emit_record(cap_record)
    except Exception:
        _bump_failures()


# ---------------------------------------------------------------------------
# Retention


def prune(root, *, retention_days: int, max_total_bytes: int,
          keep=frozenset()) -> dict:
    """Delete executions by age, then by total size, and say what went.

    One *unit* is an execution directory — ``<root>/p<project>/t<task>-e<epoch>``
    — or a no-Task directory under ``_process/``. Every unit older than
    ``retention_days`` goes first; then, while the total is still over
    ``max_total_bytes``, the oldest of what is left goes too. A unit named in
    ``keep`` — the executions in flight, as ``(project, task, epoch)`` triples or
    the relative path ``p<project>/t<task>-e<epoch>`` — is never removed, however
    old or large it is.

    Returns ``{"removed", "freed_bytes", "total_bytes"}`` and emits one
    ``debug.pruned`` with those three numbers. A root that does not exist is not
    an error: nothing was there to prune.
    """
    root = Path(root)
    kept = _keep_keys(keep)
    units = _sink_units(root)
    total = sum(unit["bytes"] for unit in units)
    freed = 0
    removed = 0

    def drop(unit: dict) -> None:
        nonlocal total, freed, removed
        freed += unit["bytes"]
        total -= unit["bytes"]
        removed += 1
        _forget_dir(unit["path"])
        _remove_dir(unit["path"])

    # The age pass: everything past retention, except what is in flight.
    deadline = time.time() - max(0, retention_days) * 86_400
    left: list[dict] = []
    for unit in units:
        if unit["key"] in kept:
            continue  # in flight: not a candidate here, or for the size cap
        if unit["mtime"] < deadline:
            drop(unit)
        else:
            left.append(unit)

    # The size pass: the oldest of what the age pass left, oldest first.
    for unit in sorted(left, key=lambda item: (item["mtime"], item["key"])):
        if total <= max_total_bytes:
            break
        drop(unit)

    result = {"removed": removed, "freed_bytes": freed, "total_bytes": total}
    emit(COMPONENT, "debug.pruned", **result)
    return result


def _keep_keys(keep) -> set:
    """``keep`` as the relative path, in either spelling a caller may hand us."""
    keys = set()
    for item in keep or ():
        if isinstance(item, str):
            keys.add(item)
        else:
            try:
                project, task, epoch = item
            except (TypeError, ValueError):
                continue
            keys.add(f"p{project}/t{task}-e{epoch}")
    return keys


def _forget_dir(directory: Path) -> None:
    """Drop the per-directory state of a directory that is gone."""
    key = str(directory)
    with _lock:
        _dir_state.pop(key, None)
        _write_reported.pop(key, None)


def _remove_dir(directory: Path) -> None:
    """Remove one directory tree; a failure leaves it for the next pass."""
    shutil.rmtree(directory, ignore_errors=True)


def _dir_bytes_mtime(directory: Path):
    """``(bytes, newest mtime)`` of one directory tree.

    A symlinked entry is not followed: the sink's budget is about the bytes this
    root holds, and a link out of it is not this root's to measure or remove.
    """
    total = 0
    try:
        newest = directory.stat().st_mtime
    except OSError:
        return 0, 0.0
    for path in directory.rglob("*"):
        if path.is_symlink():
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if path.is_file():
            total += info.st_size
        newest = max(newest, info.st_mtime)
    return total, newest


def _sink_units(root: Path) -> list[dict]:
    """Every execution directory under ``root``, with its size and its age.

    Only real directories are units, and a symlinked directory is never one:
    pruning must not reach outside the root (HARD RULES).
    """
    units: list[dict] = []
    if not root.is_dir():
        return units

    def add(path: Path, relative: str) -> None:
        if path.is_symlink() or not path.is_dir():
            return
        size, mtime = _dir_bytes_mtime(path)
        units.append({"path": path, "key": relative, "bytes": size, "mtime": mtime})

    for project in sorted(root.iterdir()):
        if project.is_symlink() or not project.is_dir() or project.name.startswith("."):
            continue
        if project.name == "_process":
            for entry in sorted(project.iterdir()):
                add(entry, f"_process/{entry.name}")
            continue
        if not project.name.startswith("p"):
            continue
        for entry in sorted(project.iterdir()):
            add(entry, f"{project.name}/{entry.name}")
    return units
