"""agentctl/tph/server.py — the `tph` service's own HTTP surface.

TPH runs as its own sealed Compose service: the application
image, its own command (``python3 -m agentctl.tph``), the Planner's database
role, no published port, no Docker socket, a read-only root, ``prompts/`` and
``profiles/`` read-only, on the ``tomsquad`` network and the ``tomsquad-arch``
network the Structurizr service is on. It has **no login of
its own**: every route but ``GET /health`` requires
``X-TPH-Token`` — one shared value, ``config.tph_panel_token()`` — compared
without an early exit and never read from a query string. Its callers hold
that value: the panel's reverse proxy, which adds the header only once the
browser's own panel session already passed (``planner_panel/proxy.py``), and
the owner's re-plan of a failed Task (``agentctl/replan.py``), called by the
panel's own route and by the ``cli`` service, the human's command line.

**The routes:**

- ``GET  /health``                                — no token, ``{"ok": true}``
- ``GET  /sessions``                               — every session, newest first
- ``POST /sessions``             ``{project, title}`` — ``{"id": "<uuid>"}``
- ``GET  /sessions/<id>/events?after=<seq>``        — ``{"events": [...]}``
- ``GET  /sessions/<id>/stream``                    — server-sent events, live
- ``POST /sessions/<id>/messages`` ``{content}``    — starts a turn, returns at once
- ``POST /sessions/<id>/answers``  ``{id, content}`` — resumes a turn that asked
- ``POST /sessions/<id>/archive``                   — ``{"id", "archived_at"}``
- ``POST /sessions/<id>/stop``                      — ``{"id", "stopping": true}``
- ``GET  /sessions/<id>/groups``                    — the session's tool groups
- ``POST /sessions/<id>/groups``   ``{groups}``      — the owner switches groups on or off
- ``POST /tasks/<id>/replan``                       — the owner's re-plan of a failed Task

A message or an answer appends its own event (``agentctl/tph/sessions.py``)
and then runs one ``agentctl.tph.loop.run_turn`` in a
worker thread, so the HTTP request returns **at once** and the session's own
events are what a caller — the stream, or a poll of ``/events`` — reads next.
Exactly one turn may run per session at a time: a second message or answer
while one is already running is refused ``409`` before anything is appended,
because ``run_turn`` is the only writer of a session's events while it runs
and two at once would interleave them.

**The owner's re-plan of a failed Task** (``agentctl/replan.py``) is the one
turn that starts from a message the system writes: ``POST /tasks/<id>/replan``
carries nothing but the Task's id. TPH reads, under the Planner's role, whether
the Task may be re-planned — failed, filed by a Planner session, no
Replacement of it waiting for the owner's go — and, in the Task's own session,
that no turn is running and no question of the Planner is open; each refusal is
``409`` (``404`` for a Task the Queue does not hold) with its sentence, and
nothing is appended. An archived session is not reopened: the turn runs in a new
session of the same project, and the answer says so (``created``). The message
is stored as one ``user`` event marked ``"by": "system"`` with ``"action":
"re-plan"`` and the Task, and the turn runs exactly as a message's turn does —
the same profile, tools and prompt. Only the panel's route and the command line
call this route (``planner_panel/proxy.py`` refuses it to the browser): they
record the owner's decision once TPH answered that the turn started.

**The tool groups of a session** (``agentctl/tph/tools.py``): every turn
offers the profile's default set, ``architecture`` when the session's project
has ``architecture.enabled`` and whose starter pull request does not hold the
model back, and the groups the owner switched on for this
session in the Planning view, each one of the profile's ``switchable``.
``POST /sessions/<id>/groups`` takes the whole list the owner wants on — an
empty list switches every one off — and stores it as one ``notice`` event of
the session (``tph_tools.groups_notice``), so the switch is in the session's
own history and the Planner reads in its conversation which tools it holds
now; the latest such event is in force from the next turn. A group the profile
does not offer is refused ``400``, and a switch while a turn runs is refused
``409``, because ``run_turn`` is the only writer of a session's events while it
runs. ``GET /sessions/<id>/groups`` answers ``{"switchable", "on",
"architecture", "groups", "tools"}``: what the owner may switch, what is on,
whether the project adds the architecture tools, and the groups and tool names
the next turn offers.

**The human can stop a running turn**: ``POST /sessions/<id>/stop`` sets the
turn's own stop flag, which ``run_turn`` asks before every step and before it
continues a turn the deadline ended in the middle of tool work
(``agentctl/tph/loop.py``). The turn ends at the next step boundary with a
notice; a stop with no turn running is refused ``409``. Archiving a session
whose turn is running stops that turn too.

The stream is read by **polling** ``agentctl.tph.sessions.events`` — there is
no ``LISTEN``/``NOTIFY`` trigger, so there is no second channel to wait
on — at :data:`STREAM_POLL_S`, checked against the raw
socket each pass so a client that went away is noticed in about one poll
interval rather than only on the next write (:func:`_peer_gone`); a safety
ceiling, :data:`STREAM_MAX_S`, ends a stream nobody closed.

Every connection the Planner's turn needs — its own session row, the model
endpoint, the board and Structurizr tools — is opened fresh per call through
:func:`build`'s own parameters, each of which also doubles as the seam a test
replaces: ``conn_factory`` (a throwaway database under the Planner's own
role), ``client``/``endpoint_for`` (a :class:`FakeModel
<agentctl.testing.fake_model.FakeModel>`), ``profile`` (a short budget) and
``prompt_path`` (a fixture prompt) — so nothing here is reachable only through
a real deployment.
"""

from __future__ import annotations

import hmac
import json
import select
import socket
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import config, db, debuglog, decision_store, health, profiles, replan, starter
from ..agent.model import ModelClient
from ..endpoints import Resolver
from . import loop as tph_loop
from . import prompt as tph_prompt
from . import sessions
from . import tools as tph_tools

COMPONENT = "tph.server"

#: Bound inside its own container: a container's loopback is unreachable from
#: another container, and TPH publishes no port at all, so the
#: only things that ever reach this address are the panel and the human's
#: `cli` service, over the `tomsquad` network. `config.tph_url()`'s own default names this same port.
BIND = "0.0.0.0"
PORT = 8092

#: Every body here is a short JSON document — a message, an answer, a new
#: session's project and title — so a body past this is not a large request,
#: it is a request framing may refuse from its `Content-Length` alone
#: (the panel's and the board server's own ceiling).
MAX_BODY_BYTES = 1024 * 1024
BODY_READ_TIMEOUT = 10.0

#: A pasted message longer than this is not kept in the conversation. It
#: is stored as one ``attachment`` event and the message the model sees becomes a
#: one-line reference the Planner reads back with ``read_attachment(id,
#: offset)`` (``agentctl/tph/tools.py``), so a long issue or log does not crowd
#: every later request.
PASTE_LIMIT = 8_000

#: The one request header the credential arrives in, and the
#: deployment value `config.tph_panel_token()` reads it from.
TOKEN_HEADER = "X-TPH-Token"
TOKEN_ENV = "TPH_PANEL_TOKEN"

#: Where the Planner's own profile, Endpoint Settings and prompt live inside
#: this image — the repository root, the same root `agentctl/builder.py` and the
#: panel resolve `profiles/endpoints` under, and the Compose service's read-only
#: mounts for `prompts/` and `profiles/` (test_compose_shape.py).
#: The endpoint root must be the repository root, not the `profiles/` mount:
#: `endpoints._endpoints_dir` appends `profiles/endpoints` itself.
REPO_ROOT = profiles.REPO_ROOT
CATALOG_PATH = REPO_ROOT / "config" / "providers.yaml"
PROMPT_PATH = "/srv/prompts/planner.md"

#: The stream's own poll interval and its safety ceiling — a ``GET .../stream``
#: never blocks on a second channel (there is no ``LISTEN``/``NOTIFY``); a client that never closes is still let go after
#: this many seconds (`agentctl/structurizr_client.py`-adjacent precedent:
#: `planner_panel/proxy.py`'s own `WS_TIMEOUT` is the same order of magnitude).
STREAM_POLL_S = 0.1
STREAM_MAX_S = 3600.0

#: `_read_body`'s other failure: the caller stopped sending and the deadline
#: passed. `None` is the peer being gone, and bytes are what arrived.
_DEADLINE = object()


# ---------------------------------------------------------------------------
# Small, pure helpers
# ---------------------------------------------------------------------------


def _token_matches(sent: str | None, expected: str) -> bool:
    """Whether ``sent`` is the credential, compared without an early exit."""
    if sent is None:
        return False
    return hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


def _one_line(error) -> str:
    message = " ".join(str(error).split())
    return message or error.__class__.__name__


def _parse_uuid(raw: str):
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return None


def _parse_after(value):
    """``after``'s own value: 0 when absent, ``None`` when it is not a whole
    number — the caller's cue to refuse 400 rather than guess."""
    if value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _iso(value):
    return value.isoformat() if value is not None else None


def _event_json(row: dict) -> dict:
    return {
        "seq": row["seq"], "kind": row["kind"], "payload": row["payload"],
        "tokens_in": row["tokens_in"], "tokens_out": row["tokens_out"],
        "model_id": row["model_id"], "created_at": _iso(row["created_at"]),
    }


def _sse_frame(row: dict) -> bytes:
    return ("data: " + json.dumps(_event_json(row), ensure_ascii=False)
            + "\n\n").encode("utf-8")


def _json_object(body: bytes):
    """``(payload, problem)``: a JSON object, or the one line refusing it."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return None, "invalid JSON body"
    if not isinstance(payload, dict):
        return None, "a JSON object is required"
    return payload, None


def _extract_message(payload: dict):
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        return None, "content is required"
    return {"content": content}, None


def _extract_answer(payload: dict):
    call_id = payload.get("id")
    content = payload.get("content")
    if not isinstance(call_id, str) or not call_id.strip():
        return None, "id is required"
    if not isinstance(content, str):
        return None, "content is required"
    return {"id": call_id, "content": content}, None


def _message_event(content: str) -> dict:
    """The session event one POSTed message becomes.

    At or under :data:`PASTE_LIMIT` characters it is the user's own message. Over
    it, the whole text is stored on one ``attachment`` event and the message the
    model sees is a one-line reference naming the attachment's id and its size;
    ``read_attachment`` in ``agentctl/tph/tools.py`` reads it back in pieces.
    """
    if len(content) <= PASTE_LIMIT:
        return {"content": content}
    attachment_id = "att_" + uuid.uuid4().hex[:12]
    reference = (f'[attachment {attachment_id}: {len(content)} characters.'
                 f' Read it with read_attachment(id="{attachment_id}",'
                 f' offset=0).]')
    return {"content": reference, "id": attachment_id, "text": content,
            "chars": len(content)}


def _decision_record(conn, session_id):
    """``(slug, record)`` for the turn's system message: the session's project
    and its Decision Record as the builder last read it.

    ``record`` is ``None`` for a project that keeps none, and
    ``{"path", "commit", "record"}`` for one that does — ``record`` inside it
    ``None`` until the builder has read the default branch. A deployment whose
    schema has no such column or table yet, or any other failure to read, briefs
    the turn without the section: the Planner's turn is never held back by it.
    """
    try:
        row = conn.execute(
            "SELECT p.id, p.slug FROM planner_sessions ps"
            " JOIN projects p ON p.id = ps.project_id WHERE ps.id = %s",
            (session_id,)).fetchone()
        conn.commit()
        if row is None:
            return None, None
        opt_in = decision_store.config(conn, row[0])
        if opt_in is None:
            return row[1], None
        latest = decision_store.latest(conn, row[0])
        stored = latest if latest and latest["record"]["path"] == opt_in["path"] \
            else None
        return row[1], {"path": opt_in["path"],
                        "commit": stored["commit"] if stored else None,
                        "record": stored["record"] if stored else None}
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        debuglog.emit(COMPONENT, "decisions.unavailable", session=str(session_id),
                      error=_one_line(error))
        return None, None


def _model_waits(conn, session_id) -> bool:
    """Whether the session's project's starter pull request still holds the
    Architecture Model back: the project then works without the model, as its
    Tasks and the Filing Hints do. A state that cannot be read holds nothing
    back, as the Planner's own tools read it."""
    try:
        row = conn.execute("SELECT project_id FROM planner_sessions WHERE id = %s",
                           (str(session_id),)).fetchone()
        conn.commit()
        return bool(row) and bool(starter.waiting_for(conn, row[0])["architecture"])
    except Exception as error:  # noqa: BLE001 — a turn is never held back by it
        try:
            conn.rollback()
        except Exception:
            pass
        debuglog.emit(COMPONENT, "starter.unread", session=str(session_id),
                      error=_one_line(error))
        return False


def _session_groups(conn, session_id, profile) -> tuple[list[str], list[str], bool]:
    """``(groups, switched, architecture)`` for one session's next turn.

    ``architecture`` is the session's project's ``architecture.enabled``, while
    its starter pull request does not hold the model back;
    ``switched`` the groups the owner switched on, read from the session's own
    events; ``groups`` what :func:`agentctl.tph.tools.session_groups` makes of
    the two and the profile.
    """
    row = conn.execute(
        "SELECT p.architecture_enabled FROM planner_sessions ps"
        " JOIN projects p ON p.id = ps.project_id WHERE ps.id = %s",
        (str(session_id),)).fetchone()
    conn.commit()
    architecture = bool(row and row[0]) and not _model_waits(conn, session_id)
    switched = tph_tools.switched_of(sessions.events(conn, session_id))
    return (tph_tools.session_groups(profile, architecture=architecture,
                                     switched=switched),
            switched, architecture)


def _session_exists(conn, session_id) -> bool:
    row = conn.execute("SELECT 1 FROM planner_sessions WHERE id = %s",
                       (str(session_id),)).fetchone()
    conn.commit()
    return row is not None


def _peer_gone(sock) -> bool:
    """Whether the client side of ``sock`` has gone away.

    A non-blocking peek: readable with zero bytes is a close (graceful or
    reset — either way, this server never reads from the connection again on
    a GET), and any error reading the socket's own state counts as gone, so a
    stream never spins on a socket this process cannot trust. Checked once per
    poll, so a disconnect is noticed in about :data:`STREAM_POLL_S` rather than
    only on the stream's own next write.
    """
    try:
        ready, _writable, _exceptional = select.select([sock], [], [], 0)
    except OSError:
        return True
    if not ready:
        return False
    try:
        return sock.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


def planner_connection():
    """A connection with the Planner's own role."""
    return db.connect("planner")


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


def handler_class(*, conn_factory, expected_token, client, endpoint_for,
                  profile_source, prompt_path):
    """The one request handler, closed over this server's own dependencies.

    ``profile_source`` is a zero-argument callable answering the Planner's
    profile dict fresh for every turn — ``agentctl.profiles.
    load_planner_profile`` in production, so a saved change needs no restart,
    or a fixed dict a test hands in.
    """

    # One turn per session at a time (the module docstring's own reason): the
    # flag is set synchronously inside the request that starts a turn, before
    # its worker thread is even spawned, so a second request arriving right
    # after the first returns still sees it — there is no window in which the
    # flag is unset while a turn is actually starting.
    # Each running turn holds its own stop flag, so a stop reaches exactly the
    # turn it was meant for and a later turn of the same session starts unset.
    running_lock = threading.Lock()
    running: dict[str, threading.Event] = {}

    def start_turn(key: str) -> bool:
        with running_lock:
            if key in running:
                return False
            running[key] = threading.Event()
            return True

    def finish_turn(key: str) -> None:
        with running_lock:
            running.pop(key, None)

    def stop_flag(key: str) -> threading.Event | None:
        with running_lock:
            return running.get(key)

    def stop_turn(key: str) -> bool:
        """Ask the turn running for ``key`` to stop; ``False`` when none runs."""
        flag = stop_flag(key)
        if flag is None:
            return False
        flag.set()
        return True

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tomsquad-tph"

        # -- dispatch ---------------------------------------------------

        def do_GET(self):  # noqa: N802 — http.server's own spelling
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path == "/health":
                self._write_json(200, {"ok": True})
                return
            if not self._authorized():
                return
            query = {name: values[0] for name, values in
                     urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
            parts = [part for part in path.split("/") if part]
            if parts == ["sessions"]:
                self._list_sessions()
                return
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "events":
                self._get_events(parts[1], query)
                return
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "stream":
                self._get_stream(parts[1], query)
                return
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "groups":
                self._get_groups(parts[1])
                return
            self._refuse(404, "not found")

        def do_POST(self):  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if not self._authorized():
                return
            length, refusal = self._framing()
            if refusal is not None:
                self._refuse(*refusal)
                return
            body = self._read_body(length)
            if body is _DEADLINE:
                self._refuse(408, "request body timed out")
                return
            if body is None:  # the peer is gone; there is nobody to answer
                self.close_connection = True
                return
            if len(body) != length:
                self._refuse(400, "incomplete request body")
                return

            parts = [part for part in path.split("/") if part]
            if parts == ["sessions"]:
                self._create_session(body)
                return
            if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "replan":
                self._post_replan(parts[1])
                return
            if len(parts) == 3 and parts[0] == "sessions":
                raw_id, action = parts[1], parts[2]
                if action == "messages":
                    self._begin_turn(raw_id, body, kind="user",
                                     extract=_extract_message)
                    return
                if action == "answers":
                    self._begin_turn(raw_id, body, kind="answer",
                                     extract=_extract_answer)
                    return
                if action == "archive":
                    self._post_archive(raw_id)
                    return
                if action == "stop":
                    self._post_stop(raw_id)
                    return
                if action == "groups":
                    self._post_groups(raw_id, body)
                    return
            self._refuse(404, "not found")

        # -- the credential ------------------------------------------------

        def _authorized(self) -> bool:
            sent = self.headers.get(TOKEN_HEADER)
            if _token_matches(sent, expected_token):
                return True
            self._refuse(401, "credential")
            return False

        # -- framing, before a byte is read --------------------

        def _framing(self):
            values = self.headers.get_all("Content-Length") or []
            if not values:
                return 0, None
            if len(values) > 1:
                return None, (400, "conflicting Content-Length")
            raw = values[0].strip()
            if not (raw.isascii() and raw.isdigit()):
                return None, (400, "malformed Content-Length")
            length = int(raw)
            if length > MAX_BODY_BYTES:
                return None, (413, "request body over the tph service's ceiling")
            return length, None

        def _read_body(self, length: int):
            if length == 0:
                return b""
            previous = self.connection.gettimeout()
            self.connection.settimeout(BODY_READ_TIMEOUT)
            try:
                return self.rfile.read(length)
            except TimeoutError:
                return _DEADLINE
            except OSError:
                return None
            finally:
                self.connection.settimeout(previous)

        # -- routes ----------------------------------------------------------

        def _list_sessions(self) -> None:
            conn = conn_factory()
            try:
                rows = conn.execute(
                    "SELECT ps.id, p.slug, ps.title, ps.created_at, ps.archived_at"
                    " FROM planner_sessions ps"
                    " JOIN projects p ON p.id = ps.project_id"
                    " ORDER BY ps.created_at DESC").fetchall()
                conn.commit()
            finally:
                conn.close()
            self._write_json(200, {"sessions": [
                {"id": str(row[0]), "project": row[1], "title": row[2],
                 "created_at": _iso(row[3]), "archived_at": _iso(row[4])}
                for row in rows]})

        def _create_session(self, body: bytes) -> None:
            payload, problem = _json_object(body)
            if problem is not None:
                self._refuse(400, problem)
                return
            project = payload.get("project")
            title = payload.get("title")
            if not isinstance(project, str) or not project.strip():
                self._refuse(400, "project is required")
                return
            if not isinstance(title, str) or not title.strip():
                self._refuse(400, "title is required")
                return
            conn = conn_factory()
            try:
                session_id = sessions.create(conn, project, title)
            except sessions.SessionError as error:
                self._refuse(400, str(error))
                return
            except Exception as error:
                debuglog.emit(COMPONENT, "http.error", error=_one_line(error))
                self._refuse(500, "internal error")
                return
            finally:
                conn.close()
            self._write_json(200, {"id": str(session_id)})

        def _get_events(self, raw_id: str, query: dict) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            after = _parse_after(query.get("after"))
            if after is None:
                self._refuse(400, "after must be a whole number")
                return
            conn = conn_factory()
            try:
                if not _session_exists(conn, session_id):
                    self._refuse(404, "no such session")
                    return
                rows = sessions.events(conn, session_id, after)
            finally:
                conn.close()
            self._write_json(200, {"events": [_event_json(row) for row in rows]})

        def _post_archive(self, raw_id: str) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            conn = conn_factory()
            try:
                row = conn.execute(
                    "UPDATE planner_sessions SET archived_at = now()"
                    " WHERE id = %s RETURNING archived_at",
                    (str(session_id),)).fetchone()
                conn.commit()
            finally:
                conn.close()
            if row is None:
                self._refuse(404, "no such session")
                return
            # An archived session's running turn is stopped: nobody is
            # following it any more.
            if stop_turn(str(session_id)):
                debuglog.emit(COMPONENT, "turn.stop_requested",
                              session=str(session_id), by="archive")
            self._write_json(200, {"id": str(session_id), "archived_at": _iso(row[0])})

        def _post_stop(self, raw_id: str) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            conn = conn_factory()
            try:
                exists = _session_exists(conn, session_id)
            finally:
                conn.close()
            if not exists:
                self._refuse(404, "no such session")
                return
            if not stop_turn(str(session_id)):
                self._refuse(409, "no turn is running for this session")
                return
            debuglog.emit(COMPONENT, "turn.stop_requested",
                          session=str(session_id), by="human")
            self._write_json(200, {"id": str(session_id), "stopping": True})

        def _groups_answer(self, conn, session_id, profile) -> dict:
            groups, switched, architecture = _session_groups(conn, session_id, profile)
            return {"id": str(session_id),
                    "switchable": list(profile.get("switchable") or ()),
                    "on": [group for group in switched
                           if group in (profile.get("switchable") or ())],
                    "architecture": architecture, "groups": groups,
                    "tools": [tool["function"]["name"]
                              for tool in tph_tools.definitions(groups)]}

        def _get_groups(self, raw_id: str) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            conn = conn_factory()
            try:
                if not _session_exists(conn, session_id):
                    self._refuse(404, "no such session")
                    return
                answer = self._groups_answer(conn, session_id, profile_source())
            except Exception as error:
                debuglog.emit(COMPONENT, "http.error", error=_one_line(error))
                self._refuse(500, "internal error")
                return
            finally:
                conn.close()
            self._write_json(200, answer)

        def _post_groups(self, raw_id: str, body: bytes) -> None:
            """The owner switches tool groups on or off for one session."""
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            payload, problem = _json_object(body)
            if problem is not None:
                self._refuse(400, problem)
                return
            wanted = payload.get("groups")
            if not isinstance(wanted, list) or not all(
                    isinstance(group, str) for group in wanted):
                self._refuse(400, "groups must be a list of group names")
                return
            profile = profile_source()
            switchable = list(profile.get("switchable") or ())
            unknown = [group for group in wanted if group not in switchable]
            if unknown:
                self._refuse(400, f"not a group the owner switches on:"
                                  f" {', '.join(unknown)}; the groups are"
                                  f" {', '.join(switchable) or 'none'}")
                return
            key = str(session_id)
            if not start_turn(key):
                self._refuse(409, "a turn is running for this session — switch"
                                  " the tools once it has ended")
                return
            conn = conn_factory()
            try:
                if not _session_exists(conn, session_id):
                    self._refuse(404, "no such session")
                    return
                sessions.append(conn, session_id, "notice",
                                tph_tools.groups_notice(wanted, profile))
                answer = self._groups_answer(conn, session_id, profile)
            except Exception as error:
                debuglog.emit(COMPONENT, "http.error", error=_one_line(error))
                self._refuse(500, "internal error")
                return
            finally:
                conn.close()
                finish_turn(key)
            debuglog.emit(COMPONENT, "groups.switched", session=key,
                          on=answer["on"], groups=answer["groups"])
            self._write_json(200, answer)

        def _post_replan(self, raw_task: str) -> None:
            """Start the owner's re-plan turn of one failed Task (the module
            docstring). The body is not read: the Task's id is all it takes."""
            if not (raw_task.isascii() and raw_task.isdigit()):
                self._refuse(404, f"no such Task: {raw_task}")
                return
            task_id = int(raw_task)
            key = None
            started = False
            conn = conn_factory()
            try:
                problem = replan.refusal(conn, task_id)
                if problem is not None:
                    self._refuse(*problem)
                    return
                found = replan.session_of(conn, task_id)
                created = found["archived"]
                if created:
                    try:
                        session_id = sessions.create(
                            conn, found["project"],
                            replan.SESSION_TITLE.format(task=task_id))
                    except sessions.SessionError as error:
                        self._refuse(409, str(error))
                        return
                    key = str(session_id)
                    start_turn(key)
                else:
                    session_id = _parse_uuid(found["session"])
                    if session_id is None:
                        self._refuse(409, f"Task {task_id} names no session TPH holds")
                        return
                    key = str(session_id)
                    if not start_turn(key):
                        key = None
                        self._refuse(409, "a turn is running in the Planner session of"
                                          f" Task {task_id} — wait for it to end, or"
                                          " stop it, then re-plan")
                        return
                    problem = replan.open_question(conn, task_id)
                    if problem is not None:
                        self._refuse(*problem)
                        return
                content = replan.message(replan.facts(conn, task_id))
                sessions.append(conn, session_id, "user",
                                replan.event_payload(task_id, content))
                started = True
            except Exception as error:
                debuglog.emit(COMPONENT, "http.error", error=_one_line(error))
                self._refuse(500, "internal error")
                return
            finally:
                conn.close()
                if key is not None and not started:
                    finish_turn(key)

            debuglog.emit(COMPONENT, "replan.started", project=found["project_id"],
                          task=task_id, session=key, created=created,
                          chars=len(content))
            self._spawn_turn(session_id, key)
            self._write_json(200, {"ok": True, "task": task_id, "session": key,
                                   "created": created,
                                   "project": found["project_id"]})

        def _begin_turn(self, raw_id: str, body: bytes, *, kind: str, extract) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            payload, problem = _json_object(body)
            if problem is not None:
                self._refuse(400, problem)
                return
            event_payload, problem = extract(payload)
            if problem is not None:
                self._refuse(400, problem)
                return
            event_kind = kind
            if kind == "user":
                # Over the paste limit, the event is an attachment and the
                # model sees only its reference; an answer is never one.
                event_payload = _message_event(event_payload["content"])
                if "text" in event_payload:
                    event_kind = "attachment"

            key = str(session_id)
            if not start_turn(key):
                self._refuse(409, "a turn is already running for this session")
                return

            started = False
            conn = conn_factory()
            try:
                if not _session_exists(conn, session_id):
                    self._refuse(404, "no such session")
                    return
                sessions.append(conn, session_id, event_kind, event_payload)
                started = True
            except Exception as error:
                debuglog.emit(COMPONENT, "http.error", error=_one_line(error))
                self._refuse(500, "internal error")
                return
            finally:
                conn.close()
                if not started:
                    finish_turn(key)

            self._spawn_turn(session_id, key)
            self._write_json(200, {"ok": True})

        def _spawn_turn(self, session_id, key: str) -> None:
            flag = stop_flag(key)

            def worker() -> None:
                conn = conn_factory()
                try:
                    profile = profile_source()
                    groups, _switched, _architecture = _session_groups(
                        conn, session_id, profile)
                    tools = tph_tools.definitions(groups)
                    project, record = _decision_record(conn, session_id)
                    prompt_text = tph_prompt.system_message(
                        prompt_path, project=project, record=record)
                    tph_loop.run_turn(
                        conn=conn, session=session_id, client=client,
                        endpoint_for=endpoint_for, profile=profile, tools=tools,
                        prompt=prompt_text, deadline_s=profile["deadline_s"],
                        stop=flag.is_set if flag is not None else None)
                except Exception as error:
                    debuglog.emit(COMPONENT, "turn.crashed", session=key,
                                  error=_one_line(error))
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    finish_turn(key)

            threading.Thread(target=worker, daemon=True, name=f"tph-turn-{key}").start()

        def _get_stream(self, raw_id: str, query: dict) -> None:
            session_id = _parse_uuid(raw_id)
            if session_id is None:
                self._refuse(404, "no such session")
                return
            after = _parse_after(query.get("after"))
            if after is None:
                self._refuse(400, "after must be a whole number")
                return

            probe = conn_factory()
            try:
                exists = _session_exists(probe, session_id)
            finally:
                probe.close()
            if not exists:
                self._refuse(404, "no such session")
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.close_connection = True
            self.end_headers()

            conn = conn_factory()
            try:
                last_seq = after
                deadline = time.monotonic() + STREAM_MAX_S
                while time.monotonic() < deadline:
                    if _peer_gone(self.connection):
                        break
                    rows = sessions.events(conn, session_id, last_seq)
                    if not rows:
                        time.sleep(STREAM_POLL_S)
                        continue
                    for row in rows:
                        self._write_chunk(_sse_frame(row))
                        last_seq = row["seq"]
                else:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        pass
            finally:
                conn.close()
                debuglog.emit(COMPONENT, "stream.closed", session=str(session_id))

        # -- writing ----------------------------------------------------------

        def _write_chunk(self, data: bytes) -> None:
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

        def _write_json(self, status: int, obj) -> None:
            payload = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _refuse(self, status: int, message: str) -> None:
            self.close_connection = True
            debuglog.emit(COMPONENT, "http.refused", status=status, reason=message,
                          path=urllib.parse.urlsplit(self.path).path)
            self._write_json(status, {"error": message})

        def log_message(self, fmt, *args):
            pass  # tph reports through the debug sink, not stderr

    return Handler


# ---------------------------------------------------------------------------
# build() / main()
# ---------------------------------------------------------------------------


def build(*, token=None, conn_factory=None, client=None, endpoint_for=None,
          profile=None, prompt_path=None, bind=None, port=None) -> ThreadingHTTPServer:
    """TPH's HTTP server.

    ``token`` is resolved here and refused when it is unset or a placeholder,
    so a deployment with no credential does not start a
    listener at all. Every other parameter defaults to what production uses —
    the Planner's own database role, the shared model client, the Resolver
    reading the Planner's Endpoint Settings, the committed Planner profile and
    prompt — and each is a seam a test replaces with a throwaway database, a
    FakeModel's endpoint, a short budget or a fixture prompt.
    """
    expected = config.tph_panel_token() if token is None else token
    if config.is_placeholder(expected):
        raise config.ConfigError(f"{TOKEN_ENV} is unset")

    resolved_conn_factory = conn_factory or planner_connection
    resolved_client = client or ModelClient(None)
    if endpoint_for is None:
        resolver = Resolver(REPO_ROOT, CATALOG_PATH)
        resolved_endpoint_for = lambda: resolver.resolve("planner")  # noqa: E731
    else:
        resolved_endpoint_for = endpoint_for
    resolved_profile_source = ((lambda: profile) if profile is not None
                               else profiles.load_planner_profile)
    resolved_prompt_path = prompt_path or PROMPT_PATH

    address = bind or BIND
    number = PORT if port is None else port
    handler = handler_class(
        conn_factory=resolved_conn_factory, expected_token=expected,
        client=resolved_client, endpoint_for=resolved_endpoint_for,
        profile_source=resolved_profile_source, prompt_path=resolved_prompt_path)
    return ThreadingHTTPServer((address, number), handler)


def main() -> int:
    """Serve the Planner's sessions until the process is stopped."""
    try:
        token = config.tph_panel_token()
    except config.ConfigError as error:
        print(f"tph: {error}", file=sys.stderr)
        return 2
    try:
        debuglog.configure_db(config.db_dsn("planner"))
    except config.ConfigError as error:
        print(f"tph: event sink disabled — {error}", file=sys.stderr)

    # The health board's claim and its 5 s beat, on the Planner's own
    # role. A claim or a beat that fails is reported and never stops the
    # service.
    heartbeat = health.Heartbeat("tph", "planner")
    try:
        with heartbeat.connection() as startup:
            health.claim(startup, "tph", heartbeat.instance)
    except Exception as error:
        heartbeat.claim_failed(error)
    heartbeat.start()

    httpd = build(token=token)
    print(f"tph: the Planner's harness on {BIND}:{PORT}", file=sys.stderr)
    try:
        httpd.serve_forever()
    finally:
        heartbeat.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
