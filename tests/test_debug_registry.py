"""tests/test_debug_registry.py — the event API and its coverage.

Covers the debug-log contract (the Events contract): one emit() API to the
events table always and to the
JSONL sink when AGENTCTL_DEBUG is on; declared components; the
coverage checker; redaction; caps; and instrumentation that can never
change behaviour.
"""

import json
import sys
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog  # noqa: E402
from scripts.check_debug_coverage import scan  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_sink(monkeypatch):
    """A pristine sink per test: no DB configured, no JSONL switch cached."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_MAX_FIELD", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_MAX_EXEC_BYTES", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def sink_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def sink_on(sink_root, monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG", "1")
    return sink_root


def _jsonl_files(root: Path) -> dict[Path, list[dict]]:
    files = sorted(root.rglob("*.jsonl"))
    return {
        path: [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        for path in files
    }


# ---------------------------------------------------------------------------
# The events table


def test_emit_with_configure_db_writes_row_with_correlation(conn, fresh_db, monkeypatch):
    debuglog.configure_db(fresh_db)
    debuglog.emit("panel", "test.kind", project=7, task=9, epoch=3, attempt=5, extra="x", count=2)
    assert debuglog.flush(timeout=5.0) is True
    row = conn.execute(
        "SELECT component, kind, project_id, task_id, epoch, attempt_id, payload"
        " FROM events WHERE kind = 'test.kind'"
    ).fetchone()
    assert row is not None
    component, kind, project_id, task_id, epoch, attempt_id, payload = row
    assert (component, kind) == ("panel", "test.kind")
    assert (project_id, task_id, epoch, attempt_id) == (7, 9, 3, 5)
    assert payload["extra"] == "x"
    assert payload["count"] == 2
    assert "ts" in payload


def test_without_configure_db_nothing_is_written_to_the_database(conn, monkeypatch):
    # `events` belongs to the whole deployment, not to this test: anything else
    # writing while the suite runs lands rows a global count cannot tell from
    # this test's own. `_reset_sink` has already configured no database, so the
    # rule this test states is that *its own* emit leaves no row behind; a row
    # from anywhere else is not what the rule is about.
    debuglog.emit("panel", "test.no_db", project=1, task=1, epoch=1)
    assert debuglog.flush(timeout=1.0) is True
    mine = conn.execute(
        "SELECT count(*) FROM events WHERE kind = 'test.no_db'").fetchone()[0]
    assert mine == 0


def test_unknown_component_records_a_sink_event_and_nothing_else(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    assert debuglog.emit("made_up_component", "some.kind", project=1) is None
    assert debuglog.flush(timeout=5.0) is True
    # Scoped to what this test emitted: the sink's event for the unknown
    # component, and nothing else *of this test's*. A row from another writer
    # sharing the deployment's `events` table is not this test's to assert on.
    rows = conn.execute(
        "SELECT component, kind FROM events WHERE kind IN"
        " ('sink.unknown_component', 'some.kind')").fetchall()
    assert rows == [("sink", "sink.unknown_component")]
    payload = conn.execute(
        "SELECT payload FROM events WHERE kind = 'sink.unknown_component'"
    ).fetchone()[0]
    assert payload["attempted_component"] == "made_up_component"
    assert payload["attempted_kind"] == "some.kind"


def test_unreachable_database_never_raises(monkeypatch):
    debuglog.configure_db("postgresql://tomsquad:x@127.0.0.1:1/tomsquad")
    started = time.monotonic()
    debuglog.emit("panel", "test.unreachable", project=1, task=1, epoch=1)
    debuglog.flush(timeout=4.0)  # must return without raising
    assert time.monotonic() - started < 30.0


# ---------------------------------------------------------------------------
# The JSONL sink


def test_sink_off_by_default_writes_nothing(sink_root):
    assert debuglog.enabled() is False
    debuglog.emit("panel", "test.off", project=1, task=1, epoch=1)
    debuglog.emit_blob("panel", "test.off.blob", "name", "content", project=1, task=1, epoch=1)
    assert list(sink_root.rglob("*")) == []  # no files, no directories


def test_line_lands_in_exec_dir_in_contract_key_order(sink_on):
    debuglog.emit("panel", "test.ordered", project=3, task=5, epoch=2, first="one")
    (line_path,) = list(sink_on.rglob("*.jsonl"))
    assert line_path == sink_on / "p3" / "t5-e2" / "panel.jsonl"
    pairs = json.loads(line_path.read_text(encoding="utf-8"), object_pairs_hook=list)
    keys = [key for key, _ in pairs]
    assert keys[:7] == ["ts", "component", "kind", "project", "task", "epoch", "attempt"]
    values = dict(pairs)
    assert values["component"] == "panel"
    assert values["kind"] == "test.ordered"
    assert values["project"] == 3
    assert values["task"] == 5
    assert values["epoch"] == 2
    assert values["attempt"] is None
    assert values["first"] == "one"


def test_events_without_a_task_land_under_process(sink_on):
    debuglog.emit("sink", "test.process", note="no task here")
    (line_path,) = list(sink_on.rglob("*.jsonl"))
    parts = line_path.relative_to(sink_on).parts
    assert parts[0] == "_process"
    assert parts[1].startswith("sink-")
    values = json.loads(line_path.read_text(encoding="utf-8"))
    assert values["task"] is None


def test_blob_is_stored_in_full_and_recorded(sink_on):
    content = "A" * 5000
    debuglog.emit_blob("panel", "transcript", "messages", content, project=1, task=1, epoch=1)
    directory = sink_on / "p1" / "t1-e1"
    (blob_path,) = list((directory / "blobs").iterdir())
    assert blob_path.name == "transcript-1"
    assert blob_path.read_text(encoding="utf-8") == content
    values = json.loads((directory / "panel.jsonl").read_text(encoding="utf-8"))
    assert values["blob_written"] is True
    assert values["blob_path"] == "blobs/transcript-1"
    assert values["blob_bytes"] == 5000
    assert values["name"] == "messages"


def test_a_blob_handed_over_as_bytes_is_stored_too(sink_on):
    """The gates hand their output over as bytes. ``json.dumps`` refuses bytes,
    and that refusal used to cost the event as well as the blob."""
    debuglog.emit_blob("gates", "gate.acceptance", "output", "1 failed\n".encode(),
                       project=1, task=1, epoch=1)
    directory = sink_on / "p1" / "t1-e1"
    (blob_path,) = list((directory / "blobs").iterdir())
    assert blob_path.read_text(encoding="utf-8") == "1 failed\n"
    values = json.loads((directory / "gates.jsonl").read_text(encoding="utf-8"))
    assert values["blob_written"] is True
    assert debuglog._failures() == 0


def test_exec_dir_cap_records_one_cap_reached(sink_on, monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_MAX_EXEC_BYTES", "100")
    directory = sink_on / "p1" / "t1-e1"
    debuglog.emit_blob("panel", "transcript", "one", "B" * 300, project=1, task=1, epoch=1)
    debuglog.emit_blob("panel", "transcript", "two", "C" * 50, project=1, task=1, epoch=1)
    assert not (directory / "blobs").exists()  # nothing was written past the cap
    values = [json.loads(line) for line in (directory / "panel.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [value["kind"] for value in values]
    assert kinds.count("transcript") == 2
    assert kinds.count("debug.cap_reached") == 1
    transcripts = [value for value in values if value["kind"] == "transcript"]
    assert all(value["blob_written"] is False for value in transcripts)
    assert all(value["blob_path"] is None for value in transcripts)
    cap = [value for value in values if value["kind"] == "debug.cap_reached"]
    assert cap[0]["max_exec_bytes"] == 100
    # A different directory has its own budget.
    debuglog.emit_blob("panel", "transcript", "three", "D" * 50, project=1, task=2, epoch=1)
    assert (sink_on / "p1" / "t2-e1" / "blobs" / "transcript-1").exists()


# ---------------------------------------------------------------------------
# Redaction


def test_configured_secret_and_credential_shapes_are_redacted(conn, fresh_db, sink_on, monkeypatch):
    monkeypatch.setenv("WORKER_API_KEY", "sekrit42")
    debuglog.configure_db(fresh_db)
    content = (
        "Bearer abc123def token=xyz password=hunter2 Authorization: Basic dXNlcjpwYXNz\n"
        "clone url https://user:pw@example.org/repo.git and the key sekrit42"
    )
    debuglog.emit("panel", "test.redact", project=1, task=1, epoch=1, blob=content)
    debuglog.emit_blob("panel", "transcript", "messages", content, project=1, task=1, epoch=1)
    assert debuglog.flush(timeout=5.0) is True

    payload = conn.execute("SELECT payload FROM events WHERE kind = 'test.redact'").fetchone()[0]
    text = payload["blob"]
    assert "sekrit42" not in text
    assert "abc123def" not in text
    assert "Bearer <redacted>" in text
    assert "token=<redacted>" in text
    assert "password=<redacted>" in text
    assert "Authorization: <redacted>" in text
    assert "https://<redacted>@example.org/repo.git" in text

    blob = (sink_on / "p1" / "t1-e1" / "blobs" / "transcript-1").read_text(encoding="utf-8")
    assert blob == text  # the sink line and the row carry the same redacted text
    line = (sink_on / "p1" / "t1-e1" / "panel.jsonl").read_text(encoding="utf-8")
    assert "sekrit42" not in line
    assert "abc123def" not in line


# ---------------------------------------------------------------------------
# Instrumentation never changes behaviour


def test_emit_never_raises_and_counts_failures(sink_on):
    # An unwritable exec directory must not raise; the failure is counted.
    blocked = sink_on / "p1" / "t1-e1"
    sink_on.joinpath("p1").mkdir()
    blocked.write_text("a file where the directory must go")
    debuglog.emit("panel", "test.blocked", project=1, task=1, epoch=1)
    debuglog.emit_blob("panel", "transcript", "name", "content", project=1, task=1, epoch=1)
    debuglog.emit("made_up", "test.any", project=1, task=1, epoch=1)
    assert debuglog._failures() >= 1
    # And emit() keeps working for a good path afterwards.
    blocked.unlink()
    debuglog.emit("panel", "test.after", project=1, task=1, epoch=1)
    assert list(sink_on.rglob("*.jsonl"))


def test_string_fields_are_truncated_with_a_marker(sink_on, monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_MAX_FIELD", "100")
    debuglog.emit("panel", "test.truncated", project=1, task=1, epoch=1, big="x" * 500)
    values = json.loads(list(sink_on.rglob("*.jsonl"))[0].read_text(encoding="utf-8"))
    assert values["big"].endswith("…[truncated 400 bytes]")
    assert len(values["big"].removesuffix("…[truncated 400 bytes]").encode("utf-8")) == 100


# ---------------------------------------------------------------------------
# The coverage checker


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_checker_fails_on_synthetic_tree(tmp_path):
    _write(tmp_path, "agentctl/alpha.py", "")  # undeclared module
    _write(tmp_path, "agentctl/beta.py", 'COMPONENT = "made_up"\n')  # unregistered name
    _write(tmp_path, "agentctl/gamma.py", 'COMPONENT = "panel"\n')  # declared but silent
    problems = scan(tmp_path)
    assert any("alpha.py" in problem for problem in problems)
    assert any("made_up" in problem for problem in problems)
    assert any('"panel"' in problem for problem in problems)


def test_checker_passes_on_the_repository():
    assert scan(REPO_ROOT) == []


# ---------------------------------------------------------------------------
# The registry itself


def test_registry_names_components_with_one_line_each():
    # The one line per component: `bootstrap` (the bring-up service)
    # and `forge` (the Forgejo client); `proxy` (the panel's relay to
    # the Planner's runtime), `gates` (the gate evidence),
    # `checkout`, `scheduler` and `merge` (the human's
    # tool and its guard);
    # `board_mcp` (the Planner's board MCP server) and
    # `projector` (the one writer of issues from the queue);
    # `lifecycle` (the reaper and the pull-request reconciler);
    # `control` (the builder_control row and the waker's notifications);
    # `skills` (the suggestion detector); `replay` (the replay
    # corpus and the candidate registry); `endpoints` (the Endpoint
    # Settings resolver and what it changes or refuses); `probe` (one
    # tool request through a profile's Endpoint Settings);
    # `panel.journey` (the click-through driver: one run and its first failure);
    # `architecture` (the Architecture Model's pre-screen, its client
    # and the normalised graph);
    # `scheduler.attempt` (the one Attempt seam live execution and
    # Replay both run through);
    # `cases` (the Public-Source Cases and the screening that proves a case's
    # own red→green); `public.source` (authoring the pass's Task: the
    # pinned prompt and the Planner's own row, recorded verbatim);
    # `lessons` (the insert-only lesson store, its stable signatures and counts);
    # `lesson.detector` (fixed rules over the pass's own facts).
    # `board.http` (the board server over HTTP: the client profile it
    # serves, its refusals and its framing).
    # `board_messages` (the exchange with an external client: the
    # messages it screens, redacts, stores and reads).
    # `planner.tools` (the board's tool functions, both doors over
    # them: what each tool did for the Planner).
    # `outline` (the Project Outline the builder renders for every new
    # default-branch head: what it rendered, and what failed).
    # `planner.requests` (the Planner's capped file reads: the row it
    # asks with, and the builder's answer or refusal).
    # `architecture.client` (TPH's own HTTP client for the
    # Structurizr service: whether the handshake completes, and the tools it
    # lists and calls).
    # `tph.sessions` (the Planner's session store: sessions
    # created, and every event appended to one).
    # `tph.loop` (one Planner turn, its model requests, its tool
    # dispatch and its stop reason), `tph.prompt` (the Planner's system
    # message: prompts/planner.md followed by its approved skills),
    # `tph.prune` (pruning a long tool result before the Planner's next
    # request) and `tph.tools` (TPH's own tool dispatch: the board tools, the
    # Structurizr tools and ask_user_question).
    # `tph.server` (the tph service's own HTTP surface: sessions,
    # events, the server-sent event stream, messages, answers and archive).
    # `tph.compact` (TPH's compaction of a long session: the span it
    # summarised, and the summary it refused).
    # `architecture.relay` is gone: the stdio relay its component reported
    # from is deleted with DeepSeek Harness, and TPH's own client
    # (`architecture.client`) is what reaches the sealed service now.
    # `tph.research` (the Planner's two research tools: the calls
    # `effects` (the durable effects a state write commits with
    # itself, and the pump that performs them after that commit: what was
    # enqueued, performed, deferred and given up on).
    # that reached the sealed reader, and every one the budget, a refusal or
    # an unreachable reader stopped).
    # `agent_messages` (the Agent Message store: the row it appended,
    # or the existing row its source deduped onto, and each forward read).
    # `release` (the release manifest and its pre-flight: the verdict
    # the pre-flight gave and every reason it refused, and the row it recorded).
    # `images` (the content address of every image this deployment builds:
    # the tag a build produced and the address it computed).
    # `worker.registry` (the Agent Profile registry projection: the
    # records it read, the files it refused, and the statuses and origins it
    # found).
    # `health` (the narrow first-party health board: each claim, its
    # refusal, the beat it lost and the beat that failed).
    # `codegraph` (the code graph: the pre-screen's refusals by
    # reason, and what one extraction counted).
    # `codegraph.store` (the Code-Graph Snapshot store: the one
    # insert-only row a claim records, with its status and counts).
    # `settings.proposals` (a Settings Proposal: what an agent asked
    # to change, and what the human decided).
    # `replan` (the owner's re-plan of a failed Task: the decision it
    # records once TPH started the turn, and every refusal).
    # `starter` (the starter pull request of a new project: opened, watched,
    # and whether a commit holds its files).
    assert set(debuglog.COMPONENTS) == {"agent", "agent_messages",
                                        "architecture", "architecture.client",
                                        "board.http", "board_mcp", "board_messages",
                                        "bootstrap",
                                        "builder", "cases",
                                        "checkout", "cli", "codegraph",
                                        "codegraph.store",
                                        "control", "decisions", "effects",
                                        "endpoints",
                                        "forge", "gates", "health", "images",
                                        "lesson.detector",
                                        "lessons",
                                        "lifecycle", "merge", "outline", "panel",
                                        "panel.journey", "planner.requests",
                                        "planner.tools", "probe",
                                        "projector",
                                        "proxy", "public.source", "queue", "release",
                                        "worker.proposals", "worker.registry",
                                        "replan", "replay",
                                        "research",
                                        "sandbox",
                                        "scheduler", "scheduler.attempt",
                                        "settings.proposals", "sink",
                                        "skills", "starter", "tph.compact", "tph.loop",
                                        "tph.prompt",
                                        "tph.prune", "tph.research", "tph.server",
                                        "tph.sessions", "tph.tools"}
    for name, line in debuglog.COMPONENTS.items():
        assert isinstance(line, str) and line.strip(), f"COMPONENTS[{name!r}] needs a line"
        assert "\n" not in line