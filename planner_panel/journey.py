"""planner_panel/journey.py — one click-through of the panel.

Every route the panel serves has a test that calls it with a hand-built
request. None of them signs in, walks the tabs in the order the sidebar lists
them, and follows where one answer leads — and that composition is where a
re-encoded query string, a duplicated ``Origin`` and an unclosable
first-run modal were found, while the whole suite was green.

This module is that composition as **data**: a :class:`Step` is one click, a
:class:`Journey` is one signed-in browser making them, and :data:`STEPS` is the
journey itself. Because it is data, the same list runs in a process over a
throwaway database and against a deployed panel, and a failing
click is a sentence naming its route and its field rather than a traceback.

It acts as the human: every request is one the panel's own frontend makes,
through the panel's own routes, and a state-changing one goes through the
queue's own human functions. It never merges, never pushes
and never writes outside the database it is pointed at.

What is here: the driver and every surface's steps. The completeness check
lives in the test, which compares :data:`STEPS` with the census of the routes
the frontend can reach; the deployed pass judges shape only, which is the
judgment a deployment needs.

The names beside the driver: a caller may pass an expect to
:meth:`Journey.request`, and :data:`expects` holds the shape checks the steps
share, :func:`connect` makes one connection, split from the URL,
:data:`LIVE_STATES` and :data:`DESIRED` are the lifecycle and the control values
this module reads rather than re-derives, and :data:`LEARNS` is what one step
teaches the next. :func:`proxy_step` takes ``base_url`` as well as
``session``: a step with no host to reach is not a step.

:data:`BUILDER_ANSWERS` and :data:`Journey.asks_builder`: a
probe is an answer the *builder* gives, so a pass with no builder skips and
names it rather than waiting for a reply that cannot come.
:data:`STREAMS`: the event stream's body never ends, so it is read for its first
part and dropped, which is what closing the tab does. :data:`expects` has
``is_text`` and ``event_stream`` because "the blob
came back as text" and "the stream carried an event" are shapes, and the
namespace is where the shapes live.

:func:`listed` is a list shape whose ``required=False`` form is
what a **deployment** is judged by — a route owes a shape, a row is a
deployment's business — and :func:`rows_optional` applies it to the steps; :data:`NO_ROWS` and
:data:`Journey.may_have_nothing`: a step a deployment has nothing to click is
named as skipped, where a seeded pass fails it. The Planning view has no seam
of its own: it is the panel's chat over TPH, and each of its clicks is a
Step.

The docs surface clicks the Architecture section's route
(``GET /api/projects/<slug>/architecture``) and, beside it, the Code graph
section's route (``GET /api/projects/<slug>/codegraph``) — the computed
model the Docs view shows beside the human's — and the Decision Record section's
(``GET /api/projects/<slug>/decisions``). A route nothing clicks is not a surface.

Three surfaces sit between Docs and Metrics, in the sidebar's order: the skill
stocktake and the human's verdict on it, the human's own skill proposal and
the replay runs and the human's promotion. There is
exactly one Step per route. The proposal's surface is ``proposals``
rather than ``proposal``: the browser steps named ``proposal-open`` and
``proposal-decided`` are about the Skills tab's own Proposals sub-view, and a
surface called ``proposal`` would file those two clicks
under this one.

The Lessons tab's route (``GET /api/lessons``) is in the Insight group, so the
pass's own records and the counts the store returned are clicked like every
other route.

The planning surface has five steps: listing
sessions, starting one, sending a message, reading its events and its stream
are ordinary Steps like every other surface's — starting a session and sending
a message are writes a deployed read-only pass skips and names.

The Messages view sits between
MCP and Profiles, with its route (``GET /api/board-messages``) — the exchange with
an External Client, in order with its authors, its times and its flags, and the
two deployment facts the human owns as states. The
read is a shape check, because a deployment may never have been talked to at all.

The Worker proposals
view is in the Review group after the replay runs, with the bundle's every part
and its outcome, the diff against the nearest profile of its Stage type, and the
human's two decisions — approve (with an edited prompt, if any) and reject with
a reason. The bundle the detail needs is one a throwaway's seed does not hold,
so those steps are skipped and named rather than failed.

The same surface has deprecation and
un-deprecation, the softer recorded human acts — keep the plans that exist,
refuse the new ones — each writing its own row with its own reason. They need
the approved bundle a throwaway's seed does not hold, so they are skipped and
named like the bundle's own steps, and a deployed pass skips them as writes.

A step passes when the route answers 2xx **and** its expect holds. The contract
gives ``expect`` the parsed body alone, so the status is the driver's rule and
every failure — a wrong shape, a 404, a 401, a 500, a hole with nothing to fill
it — arrives as the same sentence: ``METHOD path → status: why``.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, replace

from agentctl import debuglog

COMPONENT = "panel.journey"

#: The one route whose body this module fills from its own password: the shell
#: posts the panel's password at login and nothing else ever holds it.
#: A session lives in the panel's memory, so signing in and out are
#: not ``writes`` steps — they change nothing the deployment keeps.
LOGIN_PATH = "/api/login"

#: The header the browser sends with every state-changing request, and the
#: server's own rule for it (``app.MUTATING``).
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "tomsquad"

#: A hole in a path, as ``<task>`` — filled from what the steps before learned.
HOLE = re.compile(r"<([a-z_]+)>")

#: A failed step's detail never quotes more than this of an answer, so a stray
#: HTML page cannot fill a report.
DETAIL_MAX = 200

#: ``status`` on a :class:`StepResult` when the step was not performed at all:
#: the deployed pass skips the write steps, and a skipped step did not fail.
SKIPPED = 0

#: The reason a skipped step carries, in the report the human reads.
SKIP_REASON = "skipped: the deployment's state is not this test's"

#: The reason a step whose learnable the deployment has nothing to show for
#: carries. A hole with nothing to fill it is a failed step in a seeded
#: throwaway pass — the seed should have provided it — and a **skipped and
#: named** step against a deployment, which may never have run a Worker at all.
#: Never a pass: a click that did not happen is not a click that
#: worked.
NO_ROWS = "skipped: the deployment has nothing to click"

#: The reason a step whose answer is the builder's carries instead. A probe
#: is a request the panel *files* and waits on, so a pass with no builder
#: would wait its timeout for a reply that cannot come; the step is named in the
#: report as skipped rather than left to hang.
BUILDER_REASON = "skipped: the builder answers this, and this pass has no builder"

#: The routes the panel answers only once the builder has: a probe it requested
#: through the queue. Keyed as :data:`LEARNS` is keyed, by method and the step's
#: own path. The Planner's
#: endpoint is resolved before every request like a Worker's,
#: so no step files a restart.
#: The rollback control is the second: the panel files a
#: `release_rollback_requests` row and the builder answers it, so a pass with no
#: builder names it skipped rather than filing an order nobody takes.
BUILDER_ANSWERS = frozenset({
    ("PUT", "/api/endpoints/<endpoint_profile>"),
    ("POST", "/api/release/rollback"),
})

#: The routes whose body never ends, and the first part of one the journey
#: reads. The event stream answers frames for as long as the browser is there;
#: the walk needs the first one, and closing the connection is what the browser
#: does when the Events tab is closed. The Planner's own session
#: stream is here for the same reason: TPH's `/sessions/<id>/stream` answers for as
#: long as the chat is open.
STREAMS = ("/api/events/stream", "/tph/sessions/<tph_session>/stream")
STREAM_BYTES = 8192


def _short(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= DETAIL_MAX else text[:DETAIL_MAX] + "…"


def connect(base_url: str, timeout: float):
    """One connection to the panel at ``base_url``, the way a browser opens one
    per click. The URL is the deployment's own — a name the stack resolves, or
    a loopback address a test's panel binds."""
    parts = urllib.parse.urlsplit(
        base_url if "//" in base_url else f"http://{base_url}")
    if parts.scheme == "https":
        factory, default = http.client.HTTPSConnection, 443
    elif parts.scheme == "http":
        factory, default = http.client.HTTPConnection, 80
    else:
        raise ValueError(f"base_url must be http or https, not {base_url!r}")
    return factory(parts.hostname, parts.port or default, timeout=timeout)


def _parse(raw: bytes, text: bool):
    """The answer as an expect is handed it: the text for a blob or a page, the
    parsed body for a route, and the text again when a body is not JSON at all."""
    if text:
        return raw.decode("utf-8", "replace")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


# --- one click, and what came of it -------------------------------------------


@dataclass(frozen=True)
class Step:
    """One click, as a person names it, and the shape its answer must hold.

    ``name`` is the click; ``method``/``path``/``query`` are the request the
    click makes; ``expect`` is the shape: it is handed the parsed body — the
    text, when ``text=True``, for the one route that answers with a blob — and
    returns None when the shape holds, or a sentence naming the field that does
    not when it does not. ``path`` and ``query`` may hold ``<project>``,
    ``<task>`` and the other variables the steps before this one learned.

    ``writes=True`` marks a step that changes the deployment's own state. The
    pass against a running stack skips exactly those and names them, because a
    test has no business moving a real board.
    """

    name: str
    method: str
    path: str
    query: dict | None = None
    body: dict | None = None
    expect: "Callable[[object], str | None] | None" = None
    text: bool = False
    writes: bool = False
    #: A variable this step's premise teaches. When the premise was skipped —
    #: New project on a read-only deployment — the variable is absent and this
    #: step is skipped with its reason rather than failed: the walk reports what
    #: it did not do instead of pretending the deployment broke.
    needs: str | None = None


@dataclass(frozen=True)
class StepResult:
    """What one click got back: the status, whether the shape held, and the
    sentence saying why not. ``detail`` is None for a step that held."""

    name: str
    method: str
    path: str
    status: int
    ok: bool
    detail: str | None


@dataclass
class RunReport:
    """A whole run: its steps in the order they were clicked, and the two
    timestamps of the run itself. It never raises for a failed click — a run
    that failed is a value to read, which is what makes it printable."""

    ok: bool
    steps: list
    started_at: float
    finished_at: float

    @property
    def failed(self) -> list:
        return [result for result in self.steps if not result.ok]

    @property
    def skipped(self) -> list:
        return [result for result in self.steps if result.status == SKIPPED]

    def render(self) -> str:
        """The run as a person reads it: one line per click, then the totals.
        No credential appears here."""
        width = max((len(result.name) for result in self.steps), default=0)
        lines = []
        for result in self.steps:
            if result.status == SKIPPED and result.ok:
                mark = "skip"
            elif result.ok:
                mark = "ok  "
            else:
                mark = "FAIL"
            status = "-" if result.status == SKIPPED else str(result.status)
            target = f"{result.method:<5} {result.path}"
            lines.append(f"{result.name:<{width}}  {target:<48} {status:>3}"
                         f"  {mark}" + (f"  {result.detail}"
                                        if result.detail else ""))
        lines.append("")
        # A skipped step is not an ok step: the deployed pass skips what it cannot
        # perform, and a total that counted those as ok would claim passes the run
        # never earned.
        performed = len(self.steps) - len(self.skipped)
        lines.append(f"run: {len(self.steps)} step(s), "
                     f"{performed - len(self.failed)} ok, "
                     f"{len(self.failed)} failed, {len(self.skipped)} skipped "
                     f"in {self.finished_at - self.started_at:.2f}s")
        return "\n".join(lines)


# --- the expects: one shared shape per surface, written from the contract ----


#: The event's own columns: the ``events`` row read out,
#: the project as a slug and the payload as ``fields``.
EVENT_KEYS = ("id", "ts", "component", "kind", "project", "task", "epoch",
              "attempt", "fields")

#: A Planner session's own event columns (the *TPH* contract) —
#: different from :data:`EVENT_KEYS`, which is the live debug stream's own.
TPH_EVENT_KEYS = ("seq", "kind", "payload", "tokens_in", "tokens_out",
                  "model_id", "created_at")


def _object(data) -> str | None:
    return None if isinstance(data, dict) else \
        f"body is not an object ({_short(data)})"


def _absent(data, keys) -> list:
    """The keys of ``keys`` this object does not carry — the list every shape
    check here agrees on, so "is anything absent?" is asked once."""
    return [key for key in keys if key not in data]


def _missing_keys(data, keys) -> str:
    missing = _absent(data, keys)
    if len(missing) == 1:
        return f"body has no {missing[0]!r} key"
    return f"body has no {', '.join(repr(key) for key in missing)} keys"


def has_keys(*keys: str):
    """A JSON object carrying every one of these keys — the shape the *Panel
    views* contract states as an object with these keys."""
    def check(data) -> str | None:
        problem = _object(data)
        return problem or (None if all(key in data for key in keys)
                           else _missing_keys(data, keys))
    check.__name__ = "has_keys" + "".join(f"_{key}" for key in keys)
    return check


def listed(key: str, *, required: bool = True):
    """A list of objects under this key — the difference between a route
    answering and a deployment having something to show.

    ``required=False`` is the deployed pass's: a route owes a **shape**, and a deployment
    may have nothing to show, so a pass against a deployment judges the key and
    the list and not its rows. The strict form is a throwaway database's, which
    is seeded for every surface, where an empty list is a defect in the seed.
    """
    def check(data) -> str | None:
        problem = _object(data)
        if problem:
            return problem
        if key not in data:
            return f"body has no {key!r} key"
        value = data[key]
        if not isinstance(value, list):
            return f"{key!r} is a {type(value).__name__}, not a list"
        if not all(isinstance(item, dict) for item in value):
            return f"{key!r} holds something that is not an object"
        if required and not value:
            return f"{key!r} is empty — the journey has nothing to click"
        return None
    check.__name__ = f"listed_{key}" if required else f"maybe_listed_{key}"
    return check


def non_empty_list(key: str):
    """The strict form, with at least one entry: every seeded
    pass's. ``check.loose`` on it is the shape alone, which is what a
    deployment is judged by (:func:`rows_optional`)."""
    check = listed(key)
    check.loose = listed(key, required=False)
    return check


def lists_project(key: str, slug: str, *, label: str | None = None):
    """A list of project objects that names this project by its slug — the
    selector holding what New made. The other rows are not
    judged: a deployment's board holds projects of its own."""
    def check(data) -> str | None:
        problem = _object(data)
        if problem:
            return problem
        rows = data.get(key)
        if not isinstance(rows, list):
            return f"body's {key!r} is not a list"
        slugs = [row.get("slug") for row in rows if isinstance(row, dict)]
        if slug not in slugs:
            return f"{key!r} does not name {slug!r} ({len(slugs)} row(s))"
        return None
    check.__name__ = f"lists_project_{key}_{label or slug}"
    return check


def text_contains(needle: str):
    """A text body carrying this — the shell's page, and the debug blob."""
    def check(text) -> str | None:
        if not isinstance(text, str):
            return f"body is not text ({_short(text)})"
        if needle not in text:
            return f"body does not contain {needle!r} ({_short(text)})"
        return None
    check.__name__ = f"text_contains_{needle}"
    return check


def is_text():
    """A body that came back as text and is not empty — the debug blob.

    The check that says nothing about the blob's *contents*, because the
    contents are whatever the sink recorded: a full transcript or a full command
    output, and a check that named either would be checking the seed, not the
    route.
    """
    def check(text) -> str | None:
        if not isinstance(text, str):
            return f"body is not text ({_short(text)})"
        return None if text else "the body is empty"
    check.__name__ = "is_text"
    return check


def event_stream():
    """One ``data:`` frame carrying an event of the live stream's shape.

    The live stream answers ``text/event-stream``: ``: ping`` comments
    while it is idle, and one ``data:`` line per event with the ``events`` row's
    own columns. A ping is not an event, so a stream that carried only pings has
    delivered nothing and the step says so.
    """
    def check(text) -> str | None:
        if not isinstance(text, str):
            return f"body is not text ({_short(text)})"
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[len("data:"):].strip()
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                return f"a data line is not JSON ({_short(raw)})"
            if not isinstance(event, dict):
                return f"a data line is not an object ({_short(raw)})"
            missing = _absent(event, EVENT_KEYS)
            if not missing:
                return None
            return ("the first event has no "
                    + ", ".join(repr(key) for key in missing)
                    + (" key" if len(missing) == 1 else " keys"))
        return "the stream carried no event"
    check.__name__ = "event_stream"
    return check


def tph_stream():
    """One frame from the Planner's own session stream — TPH's event shape,
    carried as server-sent events exactly as the live debug
    stream is, so the walk reads it the same way: the first ``data:`` line
    that parses as an object is judged, and the rest is not."""
    def check(text) -> str | None:
        if not isinstance(text, str):
            return f"body is not text ({_short(text)})"
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[len("data:"):].strip()
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                return f"a data line is not JSON ({_short(raw)})"
            if not isinstance(event, dict):
                return f"a data line is not an object ({_short(raw)})"
            missing = _absent(event, TPH_EVENT_KEYS)
            if not missing:
                return None
            return ("the first event has no "
                    + ", ".join(repr(key) for key in missing)
                    + (" key" if len(missing) == 1 else " keys"))
        return "the stream carried no event"
    check.__name__ = "tph_stream"
    return check


def true(key: str):
    """A ``{"ok": true}`` answer — the shell's session routes and the
    human's own Task actions."""
    def check(data) -> str | None:
        problem = _object(data)
        if problem:
            return problem
        if data.get(key) is not True:
            return f"{key!r} is {data.get(key)!r}, not true"
        return None
    check.__name__ = f"true_{key}"
    return check


def all_of(*checks):
    """Every one of these — a step whose answer must hold two shapes at once,
    as the builder's control does: it must be an ``ok`` and the value it asked
    for."""
    def check(data) -> str | None:
        for one in checks:
            problem = one(data)
            if problem:
                return problem
        return None
    check.__name__ = "all_of_" + "_".join(
        getattr(one, "__name__", "check") for one in checks)
    return check


def value_is(key: str, value, *, label: str | None = None):
    """A field holding exactly this — the control step asked for ``paused`` and
    must be answered ``paused``."""
    def check(data) -> str | None:
        problem = _object(data)
        if problem:
            return problem
        if key not in data:
            return f"body has no {key!r} key"
        if data[key] != value:
            return f"{key!r} is {data[key]!r}, not {value!r}"
        return None
    # The evidence reads this name as the check's identifier, so a value that
    # is a dict or holds spaces names itself.
    check.__name__ = f"value_is_{key}_{label}" if label else f"value_is_{key}_{value}"
    return check


#: The shape checks in one place, so a step names the contract line it asserts
#: rather than carrying a lambda that says which line it meant.
expects = type("expects", (), {
    "has_keys": staticmethod(has_keys),
    "listed": staticmethod(listed),
    "non_empty_list": staticmethod(non_empty_list),
    "lists_project": staticmethod(lists_project),
    "text_contains": staticmethod(text_contains),
    "is_text": staticmethod(is_text),
    "event_stream": staticmethod(event_stream),
    "tph_stream": staticmethod(tph_stream),
    "true": staticmethod(true),
    "value_is": staticmethod(value_is),
    "all_of": staticmethod(all_of),
})


# --- the journey ---------------------------------------------------------------


class Journey:
    """One signed-in browser, making the clicks a person would make.

    The session cookie comes from the login step and is sent on every later
    request, and every POST and PUT carries the custom header — exactly what
    ``planner_panel/public/api.js`` does, which is the point: the same requests,
    over the same session, in the same order. One connection per request, as a
    browser opens one per click.
    """

    #: Whether this journey may perform the steps that change state. One over
    #: a throwaway database may; the pass against a deployment may not.
    permits_writes = True

    #: Whether this journey expects a **builder** to answer the steps that are a
    #: request rather than a read (see :data:`BUILDER_ANSWERS`). False by
    #: default, because a :class:`Journey` that a test builds in a process is
    #: talking to a panel with no builder beside it, and a step that waits for
    #: one would hang the pass instead of failing it. :func:`run_stack` — the
    #: only pass that talks to a deployment — sets it, and the deployment has
    #: one.
    asks_builder = False

    #: Whether a step this deployment has **nothing to click** is a failed step
    #: or a skipped one. False by default: a throwaway database is seeded for
    #: every surface, so a hole there is a defect in the seed and a failed step
    #: says so. :func:`run_stack` — the pass that talks to a deployment — sets
    #: it, because a deployment may have no Task, no skill and no execution yet,
    #: and a step it cannot make is named as skipped rather than failed. It is
    #: never a pass: see :data:`NO_ROWS`.
    may_have_nothing = False

    def __init__(self, base_url: str, password: str, *, timeout: float = 15):
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout
        self.session: str | None = None
        self.vars: dict = {}

    # --- one request ---------------------------------------------------------

    def request(self, method: str, path: str, *, query: dict | None = None,
                body: dict | None = None, text: bool = False,
                expect=None) -> StepResult:
        """One request, and the shape check on its answer. A route that refuses,
        a path no route knows, and a handler that raises are all answers like
        any other: a status, reported as one. ``click`` is this, plus the step's
        own name and what the answer taught."""
        try:
            sent, payload = self._prepare(path, query, body)
        except LookupError as missing:
            return StepResult(path, method, path, SKIPPED, False,
                              f"{method} {path} → 0: no {str(missing)!r} in vars")
        result, _answer = self._perform(path, method, sent, payload, text, expect)
        return result

    def _prepare(self, path: str, query: dict | None, body: dict | None):
        """The request line and the body, with the learned variables filled in
        and the panel's own password added to the login body — the one request
        whose body is not a step's to carry."""
        sent = self._fill(path)
        params = {key: self._fill_value(value)
                  for key, value in (query or {}).items()}
        if body is None and sent == LOGIN_PATH:
            body = {"password": self.password}
        encoded = urllib.parse.urlencode(params)
        return (f"{sent}?{encoded}" if encoded else sent,
                None if body is None
                else json.dumps(self._fill_value(body)).encode())

    def _learned(self, name: str):
        """One learned value, or the :class:`LookupError` that fails the step
        naming the hole it could not fill."""
        if name not in self.vars:
            raise LookupError(name)
        return self.vars[name]

    def _fill(self, text: str) -> str:
        """``<task>`` and the other holes, from what the steps before this one
        learned. A hole with nothing to fill it raises, and the step fails
        naming it — a journey never sends a path with a placeholder in it."""
        return HOLE.sub(lambda match: str(self._learned(match.group(1))), text)

    def _fill_value(self, value):
        """A hole filled **as the value it stands for**, not as its text.

        A string that is nothing but a hole is replaced by the learned value
        whatever its type — the profile save sends ``max_turns`` back as the
        number the read returned, or ``validate`` refuses it as text — and a
        string with a hole inside it is filled as text, which is what a path and
        a query value are. A dict or a list is walked, so a whole body may be
        one hole.
        """
        if isinstance(value, str):
            whole = HOLE.fullmatch(value)
            return self._learned(whole.group(1)) if whole else self._fill(value)
        if isinstance(value, dict):
            return {key: self._fill_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._fill_value(item) for item in value]
        return value

    def _headers(self, method: str, body, text: bool) -> dict:
        headers = {"Accept": "text/plain" if text else "application/json"}
        if self.session:
            headers["Cookie"] = self.session
        if method in ("POST", "PUT", "DELETE"):
            headers[CSRF_HEADER] = CSRF_VALUE
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    def _exchange(self, method: str, sent: str, body, text: bool,
                  streamed: bool = False):
        """The connection, the status and the parsed body — or a finished
        StepResult when the request itself failed or the route did not answer
        with a 2xx. The panel is a server, not a peer: a refused request is a
        result, never an exception into the caller."""
        connection = connect(self.base_url, self.timeout)
        try:
            connection.request(method, sent, body=body,
                               headers=self._headers(method, body, text))
            response = connection.getresponse()
            status = response.status
            # A stream is read for its first part and then dropped, which is what
            # the browser does when it closes the tab; reading it whole would
            # wait for a stream that never ends.
            raw = (response.read1(STREAM_BYTES) if streamed
                   else response.read())
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    self._keep_cookie(value)
        except (OSError, http.client.HTTPException) as error:
            return 0, StepResult("", method, sent, 0, False,
                                 f"{method} {sent} → 0: {type(error).__name__}:"
                                 f" {error}"), None
        finally:
            connection.close()

        answer = _parse(raw, text)
        if not 200 <= status < 300:
            return status, StepResult("", method, sent, status, False,
                                      f"{method} {sent} → {status}:"
                                      f" {_short(answer)}"), None
        return status, None, answer

    def _keep_cookie(self, value: str) -> None:
        """The browser keeps the session cookie the panel sets, and forgets it
        when the panel expires it."""
        name, _, rest = value.partition("=")
        if name != "tomsquad_session":
            return
        session = rest.split(";")[0]
        self.session = f"{name}={session}" if session else None

    def _perform(self, name: str, method: str, sent: str, body, text: bool,
                 expect, streamed: bool = False):
        """One request judged by one expect: the status, the StepResult, and the
        answer the steps after this one may learn from."""
        status, failed, answer = self._exchange(method, sent, body, text,
                                               streamed)
        if failed is not None:
            return failed, answer
        if expect is not None:
            try:
                problem = expect(answer)
            except Exception as error:  # noqa: BLE001 — a step's own callable
                problem = (f"the step's own expect raised"
                           f" {type(error).__name__}: {error}")
            if problem:
                return StepResult(name, method, sent, status, False,
                                  f"{method} {sent} → {status}: {problem}"), answer
        return StepResult(name, method, sent, status, True, None), answer

    # --- one click -----------------------------------------------------------

    def click(self, step: Step) -> StepResult:
        """Make one click and judge it against the shape its own step names."""
        try:
            sent, body = self._prepare(step.path, step.query, step.body)
        except LookupError as missing:
            hole = f"no {str(missing)!r} in vars"
            if self.may_have_nothing:
                return StepResult(step.name, step.method, step.path, SKIPPED,
                                  True, f"{NO_ROWS} — {hole}")
            return StepResult(step.name, step.method, step.path, SKIPPED, False,
                              f"{step.method} {step.path} → 0: {hole}"
                              " — the step before it did not learn one")
        result, answer = self._perform(step.name, step.method, sent, body,
                                       step.text, step.expect,
                                       streamed=step.path in STREAMS)
        if result.ok:
            self._learn(step, answer)
        return result

    def _learn(self, step: Step, answer) -> None:
        """What one step learned into the next: the project the person picked out
        of the list of projects, and the Tasks the board showed them. Learning
        happens only from an answer that held, so one broken step cannot poison
        the next."""
        teaches = LEARNS.get((step.method, step.path))
        if teaches is not None and isinstance(answer, dict):
            learned = teaches(answer)
            # The project list is the one learner that also reads what earlier
            # steps learnt: New's own answer names the project it made, and the
            # person opens *that* project, whatever else the deployment's board
            # already holds.
            if (step.method, step.path) == PROJECT_LIST:
                learned = teaches(answer, label=self.vars.get("label"))
            self.vars.update({key: value for key, value in learned.items()
                              if value is not None})

    # --- the run -------------------------------------------------------------

    def run(self, steps) -> RunReport:
        """Every step, in order, over one session. A failed click does not
        raise and does not stop the run: the point is to see everything the
        click-through found, which is why the report is a value."""
        started = time.time()
        results = []
        for step in steps:
            if step.writes and not self.permits_writes:
                results.append(StepResult(step.name, step.method, step.path,
                                          SKIPPED, True, SKIP_REASON))
                continue
            # The builder's answer is asked before the premise: a step no pass
            # can ever complete is named for the reason that is true of this
            # pass, and "this pass has no builder" is true whether or not an
            # earlier step also failed to teach it (the rollback is both).
            if not self.asks_builder and (step.method, step.path) in BUILDER_ANSWERS:
                results.append(StepResult(step.name, step.method, step.path,
                                          SKIPPED, True, BUILDER_REASON))
                continue
            if step.needs and step.needs not in self.vars:
                results.append(StepResult(
                    step.name, step.method, step.path, SKIPPED, True,
                    f"{SKIP_REASON} — no {step.needs!r} in vars, because the"
                    " step before it was skipped"))
                continue
            results.append(self.click(step))
        report = RunReport(all(result.ok for result in results), results,
                           started, time.time())
        _emit(steps=len(results),
              failed=(report.failed[0].name if report.failed else None),
              ok=report.ok)
        return report


def _emit(**fields) -> None:
    """One event per run, never one per step, and never one
    that reaches the caller: a sink that raises changes nothing about the run."""
    try:
        debuglog.emit(COMPONENT, "journey.run", **fields)
    except Exception:  # noqa: BLE001 — instrumentation is never behaviour
        return


def proxy_step(name: str, path: str, *, session: str | None, base_url: str,
               expect=None, text: bool = True) -> StepResult:
    """A click on a surface that is not a JSON API answer: the shell's own
    page.

    ``session`` is the panel's own cookie, passed in as the browser would carry
    it, so a step on a relayed page is judged the way a step on a route is, and
    ``base_url`` is the panel to ask — the contract elides it, but a step with
    no host to reach is not a step. The expect is the seam's own: the shell
    answers HTML, a harness's index answers HTML that names the bundle to fetch, and a
    refused upgrade answers a status.
    """
    headers = {"Accept": "text/html" if text else "application/json"}
    if session:
        headers["Cookie"] = session
    try:
        connection = connect(base_url, 15)
    except ValueError as error:
        return StepResult(name, "GET", path, 0, False,
                          f"GET {path} → 0: {error}")
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        status, raw = response.status, response.read()
    except (OSError, http.client.HTTPException) as error:
        return StepResult(name, "GET", path, 0, False,
                          f"GET {path} → 0: {type(error).__name__}: {error}")
    finally:
        connection.close()
    answer = raw.decode("utf-8", "replace") if text else _parse(raw, False)
    if not 200 <= status < 300:
        return StepResult(name, "GET", path, status, False,
                          f"GET {path} → {status}: {_short(answer)}")
    if expect is None:
        return StepResult(name, "GET", path, status, True, None)
    try:
        problem = expect(answer)
    except Exception as error:  # noqa: BLE001 — a step's own callable
        problem = f"the step's own expect raised {type(error).__name__}: {error}"
    return StepResult(name, "GET", path, status, problem is None,
                      None if problem is None else f"GET {path} → {status}: {problem}")


# --- the planning view is a route like any other -----------------------
#
# The view is the
# panel's own chat over TPH, reached through the panel's `/tph/` proxy
# under the panel's own session, and every click it makes is a
# Step below. TPH has no login of its own and no token to exchange, so there is
# no seam left to add.


def rows_optional(steps):
    """The steps as a **deployment** is judged: every shape check that demanded
    a row now demands only the key (:func:`listed`, ``required=False``), and a
    check with no ``loose`` form of its own — the event stream, which owes an
    *event* — is left exactly as it is.

    A throwaway database is seeded for every surface, so an empty list there is
    a defect in the seed. A deployment is not: a board with no Task, a project
    with no skill and an install that has never run a Worker are all states the
    panel answers correctly, and the pass must go green on them.
    What cannot be clicked at all — a Task that does not exist — is named as
    skipped, never passed.
    """
    return tuple(
        replace(step, expect=step.expect.loose)
        if getattr(step.expect, "loose", None) is not None else step
        for step in steps)


# --- the journey itself --------------------------------------------------------

#: The views the journey walks, in the order the sidebar lists them: app.js's
#: GROUPS, then each view's own ``order``. Every one of them is a view the
#: frontend registers, and the journey's test says the whole set — so a view nobody
#: walks fails the gate there. The Planning view is the panel's own
#: chat over TPH, so it is walked like every other surface.
SURFACES = ("home", "board", "planning", "builder", "skills", "docs", "stocktake",
            "proposals", "replay", "workers", "metrics", "events",
            "debug", "lessons", "mcp", "messages", "settings", "profiles",
            "endpoints", "release", "deploy")

#: The states the board draws, in its own order (the lifecycle, as
#: ``routes/board.py`` holds it).
LIVE_STATES = ("parked", "queued", "claimed", "building", "reviewing", "failed")

#: The three values the panel may put in the builder's control row
#: (``routes/builder.DESIRED``), and the one the journey asks for.
DESIRED = ("running", "paused", "stopped", "draining")
PAUSED = "paused"

#: The reason each human decision carries, written as a person writes one. The
#: journey does not invent an id, a model or a key name; a reason is text, and
#: this is its own.
REJECTED_REASON = "not the lesson I wanted"
WORKER_REJECTION = "not the specialist I asked for"
RETIRED_REASON = "it did not help"
DISMISSED_REASON = "we solved it another way"
#: Retirement is a recorded human act with a reason, and un-retiring is
#: another named act. The walk makes both and leaves the profile nameable again.
PROFILE_RETIREMENT = "it stopped earning its place"
PROFILE_UNRETIREMENT = "the replacement is not ready after all"
#: Deprecation is the softer recorded act, and un-deprecating is another
#: one with its own row. The walk makes both, so the history keeps both.
WORKER_DEPRECATION = "a project specialist is replacing it"
WORKER_UNDEPRECATION = "the specialist was withdrawn"

#: The human's stocktake verdict, and the note every verdict
#: carries: a reason is text a person writes, so this module writes its own.
#: Recording a verdict writes one row and changes no skill — retiring stays
#: the deliberate human function.
KEPT_VERDICT = "keep"
VERDICT_NOTE = "it earns its place"

#: The skill the human drafts by hand in the panel: front matter and
#: body, a name nothing else holds and the Stage type its audience allows. It is
#: a *proposal*, so it waits and is inert until the human approves it by the
#: ordinary function.
HUMAN_PROPOSAL_NAME = "journey-human-draft"
HUMAN_PROPOSAL_BODY = (
    "---\n"
    f"name: {HUMAN_PROPOSAL_NAME}\n"
    "description: a lesson the human wrote down\n"
    "stages: [implementation]\n"
    "---\n"
    "Read the Failure Report before you change a path.\n")


def _first(rows, key=None, *, source=None):
    """The first row, and the value under ``key`` when one is named.

    ``source`` narrows it to the rows the view offers for one action: a catalog
    provider is not one the tab can save, because a custom provider may not
    shadow it (``agentctl/endpoints.py``), so the walk picks the custom one.
    """
    if source is not None:
        rows = [row for row in rows if row.get("source") == source]
    if not rows:
        return None
    return rows[0] if key is None else rows[0].get(key)


def _learn_suggestions(answer: dict) -> dict:
    """The suggestion the human dismisses, and the suppression they reopen.

    Both come out of the project's own list: a dismissal needs an *open*
    suggestion, and a reopen needs a key something really is suppressed under,
    so neither is invented here.
    """
    open_ones = [row for row in answer.get("suggestions") or []
                 if row.get("state") == "open"]
    return {"suggestion": _first(open_ones, "id"),
            "suppression_key": _first(answer.get("suppressions") or [], "key")}


def _learn_proposals(answer: dict) -> dict:
    """The two pending proposals the human decides differently: the first is
    approved and the second rejected, and a proposal may only be decided once."""
    pending = [row for row in answer.get("proposals") or []
               if row.get("state") == "pending"]
    learned = {"proposal": _first(pending, "id")}
    if len(pending) > 1:
        learned["reject_proposal"] = pending[1]["id"]
    return learned


def _learn_skills(answer: dict) -> dict:
    """The skill the human retires: the first the list shows still active, which
    is the one the view offers to retire."""
    active = [row for row in answer.get("skills") or [] if row.get("active")]
    return {"skill": _first(active, "id")}


def _learn_stocktake(answer: dict) -> dict:
    """The skill the human records a verdict on: the first the stocktake
    lists, which is the row the surface shows first — and a stocktake lists only
    *active* skills, so the verdict can only ever be about one of them."""
    return {"stocktake_skill": _first(answer.get("skills") or [], "id")}


def _learn_replay(answer: dict) -> dict:
    """The candidate the human promotes: the first the panel lists that
    is not already the active baseline, which is the only one a promotion
    accepts — a candidate that is the baseline is refused by name."""
    baseline = (answer.get("baseline") or {}).get("sha256")
    for row in answer.get("candidates") or []:
        if row.get("sha256") and row.get("sha256") != baseline:
            return {"replay_candidate": row["sha256"]}
    return {}


def _learn_approved(answer: dict) -> dict:
    """The skill an approval created — the id the route answers with."""
    return {"approved_skill": answer.get("skill")}


def _learn_units(answer: dict) -> dict:
    """The unit the human refreshes: the first stale one, which is the one the
    docs view lists first and the only kind a Refresh is for."""
    units = answer.get("units") or []
    stale = [row for row in units if row.get("status") == "stale"]
    return {"unit": _first(stale or units, "path")}


def _learn_page(answer: dict) -> dict:
    """A word from the unit's own title, for the search step that follows.

    The search step needs a word, and only a unit that exists can give it one, so
    a deployment whose project has not opted into documentation skips the search
    instead of failing it: there is nothing there to search. The route refuses such a
    project with its own 404, which is the route working — the step that is
    skipped is the walk's, not the route's.
    """
    words = re.findall(r"[A-Za-z]{3,}", str(answer.get("title") or ""))
    return {"doc_word": words[0]} if words else {}


def _learn_executions(answer: dict) -> dict:
    """The execution the Debug tab opens: the newest one, which is the row the
    view lists first."""
    row = _first(answer.get("executions") or [])
    if row is None:
        return {}
    return {"debug_task": row.get("task"), "debug_epoch": row.get("epoch")}


def _learn_execution_events(answer: dict) -> dict:
    """The blob the human opens, named by the event that carries it: the sink
    writes the path, so the walk never writes one."""
    for event in answer.get("events") or []:
        path = (event.get("fields") or {}).get("blob_path")
        if path:
            return {"blob": path}
    return {}


def _learn_evidence(answer: dict) -> dict:
    """The package the human downloads: the newest one that is sealed."""
    sealed = [item.get("epoch") for item in answer.get("packages") or []
              if item.get("sealed")]
    return {"evidence_epoch": sealed[-1]} if sealed else {}


def _learn_profiles(answer: dict) -> dict:
    """The profile the Settings tabs open: the first the list shows."""
    return {"profile": _first(answer.get("profiles") or [], "name")}


def _learn_profile_body(answer: dict) -> dict:
    """The six fields a save sends back — the profile's own read, unchanged, so
    the walk never writes a field the panel did not return."""
    return {"profile_fields": answer.get("profile")}


def _learn_endpoints(answer: dict) -> dict:
    """What the Endpoint Settings tab saves, all of it from the list.

    The provider is saved with exactly the keys the list returned — a model id,
    a base URL and a key *name*, never one this module made up — and
    the profile is one the list itself shows.
    """
    listed = answer.get("profiles") or []
    row = _first(answer.get("providers") or [], source="custom")
    learned = {"endpoint_profile": _first(listed, "name"),
               "endpoint_settings": _first(listed, "settings")}
    if row is not None:
        learned["provider"] = row.get("name")
        learned["provider_row"] = row
        learned["provider_fields"] = {
            key: value for key, value in row.items()
            if key not in ("name", "source")}
    return learned


def _learn_plan(answer: dict) -> dict:
    """Two plans a person can open: sessions the list already holds, before the
    walk starts one of its own. The first one's Tasks are what the rail's
    approval and release act on, one action each; the second one's are what
    the owner's go approves and releases in one. Absent when the list holds
    no second session."""
    rows = answer.get("sessions") or []
    learned = {"plan_session": _first(rows, "id")}
    if len(rows) > 1:
        learned["go_session"] = rows[1].get("id")
    if len(rows) > 2:
        # A third plan, which the owner ends with one action.
        learned["cancel_session"] = rows[2].get("id")
    return learned


def _drafts(answer: dict) -> dict:
    """The hash of every draft a plan's rail showed, by Task id."""
    return {str(task["id"]): task["spec"]["sha256"]
            for task in answer.get("tasks") or []
            if task.get("state") == "parked" and task.get("spec")
            and not task["spec"].get("approved")}


def _learn_plan_drafts(answer: dict) -> dict:
    """The hash of every draft the plan's rail showed — what the plan's one
    approval names back, Task by Task. Absent when the plan holds no draft."""
    return {"plan_specs": _drafts(answer) or None}


def _learn_go_drafts(answer: dict) -> dict:
    """The same for the plan the go acts on: what the go names back."""
    return {"go_specs": _drafts(answer) or None}


def _learn_planning_session(answer: dict) -> dict:
    """The session the chat sends its first message to and reads its stream
    from — the id TPH's own ``POST /sessions`` answers with."""
    return {"tph_session": answer.get("id")}


#: The route whose answer is the list of projects a person may open: the one
#: learner :meth:`Journey._learn` hands the project New learnt.
PROJECT_LIST = ("GET", "/api/projects")


def _learn_made_project(answer: dict) -> dict:
    """The project New's own answer names: what the person opens next.

    A deployment whose writes are skipped never runs New, so this teaches
    nothing and the step that reads the project it made is skipped with its
    reason rather than failed — the walk is honest about what it did not do.
    """
    project = answer.get("project")
    slug = project.get("slug") if isinstance(project, dict) else None
    return {"made_project": slug} if slug else {}


def _learn_project(answer: dict, *, label: str | None = None) -> dict:
    """The project the person opens the board on: the first of the list, as the
    shell does when localStorage names none.

    ``label`` is the project New made — the **seeded** project of the throwaway
    — when the list holds it. The walk makes its own project and
    deletes it again, and a read after that Delete must open a project that
    genuinely exists; the label is the one named in the read half's evidence, so
    the read half opens that instead of whatever sorts first (a deployment's
    own projects can sort before or after it). When the label is absent the
    first of the list is used, which is what the shell does.
    """
    projects = answer.get("projects") or []
    if not projects:
        return {}
    slugs = [project["slug"] for project in projects]
    if label in slugs:
        return {"project": label}
    # The walk's own throwaway is the project New made and Delete removed: it
    # holds no Tasks, so a board opened on it teaches the rest of the walk
    # nothing. A person reads the board of a project that has work in it, so the
    # first project that is not the throwaway is the one the walk opens.
    elsewhere = [slug for slug in slugs if slug != JOURNEY_SLUG]
    return {"project": elsewhere[0] if elsewhere else slugs[0]}


def _learn_settings(answer: dict) -> dict:
    """The revision a project's settings were read at.

    A save names it back, and a file that changed since is refused rather than
    overwritten — so the walk saves against what it just read, as the view does.
    """
    revision = answer.get("revision")
    return {"settings_revision": revision} if revision else {}


def _learn_setting_proposals(answer: dict) -> dict:
    """One pending Settings Proposal to approve and another to reject.

    A deployment where no agent has proposed anything teaches nothing, and the
    two decisions are then skipped with their reason rather than failed.
    """
    pending = [item.get("id") for item in answer.get("proposals") or []
               if isinstance(item, dict) and item.get("state") == "pending"]
    learned = {}
    if pending:
        learned["setting_proposal"] = pending[0]
    if len(pending) > 1:
        learned["setting_rejected"] = pending[1]
    return learned


def _learn_release(answer: dict) -> dict:
    """The release a rollback would restore, or nothing when there is none.

    ``current`` is null on a deployment that has not released, and the id it
    carries is what the rollback step names. A throwaway with no release teaches
    nothing, and the step that needs one is skipped with its reason rather than
    failed on a hole it could never have filled.
    """
    current = answer.get("current")
    if not isinstance(current, dict):
        return {}
    returned = {"manifest": current.get("id")}
    if answer.get("previous"):
        returned["rollback_manifest"] = answer["previous"].get("id")
    return returned


def _learn_deploy(answer: dict) -> dict:
    """A target the walk may ask a deploy of, and the ref it would name.

    Only a target that is not protected: the walk types no confirmation, and
    the live target is not a test's to move. A panel whose host runs no deploy
    runner publishes no targets and teaches nothing, so the steps that need one
    are skipped with their reason.
    """
    open_targets = [target for target in answer.get("targets") or []
                    if isinstance(target, dict) and not target.get("protected")]
    if not open_targets:
        return {}
    refs = answer.get("refs") or {}
    return {"deploy_target": open_targets[0].get("name"),
            "deploy_ref": refs.get("default") or None}


def _learn_board(answer: dict) -> dict:
    """The Tasks the pass acts on, each named by what the human does to it, off
    the board that project selected."""
    groups = answer.get("groups") or {}
    learned = {}
    for state in LIVE_STATES:
        cards = groups.get(state) or []
        if cards:
            learned[state] = cards[0]["id"]
    # The first card on the board is the one a person opens, and the first
    # parked one is the one they release; cancelling needs a Task of its own.
    parked = groups.get("parked") or []
    if parked:
        learned["task"] = learned["release_task"] = parked[0]["id"]
    if len(parked) > 1:
        learned["cancel_task"] = parked[1]["id"]
    # The edit step edits a parked Task, and the first two parked ones are released and
    # cancelled before that step: the third is the one still parked when the
    # walk reaches it.
    if len(parked) > 2:
        learned["edit_task"] = parked[2]["id"]
    if learned.get("failed"):
        learned["failed_task"] = learned["failed"]
    # A Blocking Relation a person can unlink: the first card that waits on
    # another Task, and the first Task it waits on.
    for state in LIVE_STATES:
        for card in groups.get(state) or []:
            if card.get("blockers") and "unlink_task" not in learned:
                learned["unlink_task"] = card["id"]
                learned["unlink_blocker"] = card["blockers"][0]["id"]
    return learned


#: What a step teaches the ones after it, read from its own answer. This is the
#: composition a person performs: the project comes out of the list of projects,
#: every Task off the board that project selected, and every id, path, field and
#: blob a later view opens out of the answer of the view that listed it. This is
#: the module's **only** learning table; a step that needs something new adds an
#: entry here rather than a second mechanism.
LEARNS = {
    ("GET", "/api/projects"): _learn_project,
    # New's own answer names the project it wrote: the person opens *that*
    # project next, from its own answer.
    ("POST", "/api/projects"): _learn_made_project,
    ("POST", "/tph/sessions"): _learn_planning_session,
    # A plan that is already there, and the hashes of its drafts.
    ("GET", "/tph/sessions"): _learn_plan,
    ("GET", "/api/planning/sessions/<plan_session>/tasks"): _learn_plan_drafts,
    ("GET", "/api/planning/sessions/<go_session>/tasks"): _learn_go_drafts,
    ("GET", "/api/board"): _learn_board,
    # The hash of the specification the Task view showed, which the approval
    # names back.
    ("GET", "/api/tasks/<task>"): lambda answer: {
        "spec_hash": (answer.get("spec") or {}).get("sha256")},
    # The execution a stop of the building Task is bound to.
    ("GET", "/api/tasks/<building>"): lambda answer: (
        {"building_epoch": (answer.get("stop") or {}).get("epoch")}
        if (answer.get("stop") or {}).get("epoch") else {}),
    ("GET", "/api/skills/suggestions"): _learn_suggestions,
    ("GET", "/api/skills/proposals"): _learn_proposals,
    ("GET", "/api/skills"): _learn_skills,
    ("GET", "/api/skills/stocktake"): _learn_stocktake,
    ("GET", "/api/replay"): _learn_replay,
    ("POST", "/api/skills/proposals/<proposal>/approve"): _learn_approved,
    ("GET", "/api/docs/units"): _learn_units,
    ("GET", "/api/docs/page"): _learn_page,
    ("POST", "/api/docs/refresh"): lambda answer: {"docs_task": answer.get("task")},
    ("GET", "/api/debug/executions"): _learn_executions,
    ("GET", "/api/debug/executions/<debug_task>/<debug_epoch>"):
        _learn_execution_events,
    ("GET", "/api/evidence/<debug_task>"): _learn_evidence,
    ("GET", "/api/profiles"): _learn_profiles,
    ("GET", "/api/profiles/<profile>"): _learn_profile_body,
    ("GET", "/api/endpoints"): _learn_endpoints,
    # The release in force, so the rollback step has an id to name.
    ("GET", "/api/release"): _learn_release,
    # A target a deploy may be asked of, and then the request the walk filed —
    # which is the one it reads and withdraws again.
    ("GET", "/api/deploy"): _learn_deploy,
    ("POST", "/api/deploy"): lambda answer: {"deploy_job": answer.get("id")},
    # The revision the settings were read at, which the save names back.
    ("GET", "/api/projects/<project>/settings"): _learn_settings,
    # The proposals waiting, so the two decisions each have one to name.
    ("GET", "/api/settings/proposals"): _learn_setting_proposals,
}


#: One step per route, grouped by surface in ``SURFACES``' order, with the
#: shell's session routes bracketing the walk: the person signs in, the shell
#: asks whether this browser still holds a session, and signs out at the end.
#: One route, one step, one name.
#: The project the throwaway seeds and the walk reads for the rest of the run.
#: It is the one whose file the seed writes into the copy, so
#: it survives the New/Delete pair the walk performs on its own project.
SEEDED_PROJECT = "journeyproj"

#: The project the journey creates and deletes. A slug under
#: ``journey-`` is what tells it apart from a project a person made.
JOURNEY_SLUG = "journey-project"
JOURNEY_OWNER = "journey"
JOURNEY_REPO = "journey-project"
#: The label the expect carries into the evidence: a check's name is an
#: identifier there, and a hyphen is not one.
JOURNEY_SLUG_LABEL = "journeyproject"

STEPS = (
    Step("Sign in", "POST", LOGIN_PATH, expect=expects.true("ok")),
    Step("Is this session good?", "GET", "/api/whoami", expect=expects.true("ok")),

    # home
    # Where a visit starts: every project's waiting work, load, cost and
    # health in one answer. A read, so a pass against a deployment makes it too.
    Step("What needs me", "GET", "/api/home",
         expect=expects.has_keys("needs_you", "running", "cost", "system")),

    # board
    Step("The projects", "GET", "/api/projects",
         expect=expects.non_empty_list("projects")),
    # The two controls beside the selector. New writes the
    # project's file and learns it (so it is a project on the board while the
    # walk runs); Delete removes that file and is an archive. The journey makes
    # one in its own order and deletes it again, so the throwaway database and
    # the tree are as they were — and what proves the project file is the
    # loader's is tests/test_project_files.py.
    Step("New project", "POST", "/api/projects",
         body={"slug": JOURNEY_SLUG, "owner": JOURNEY_OWNER,
               "repo": JOURNEY_REPO, "default_branch": "main"},
         expect=expects.all_of(expects.true("ok"),
                               expects.value_is("project", {"slug": JOURNEY_SLUG,
                                                            "owner": JOURNEY_OWNER,
                                                            "repo": JOURNEY_REPO,
                                                            "default_branch": "main"},
                                                label=JOURNEY_SLUG_LABEL)),
         writes=True),
    # The person opens the project New just made, by selecting it on the surface
    # — so the walk's read half, which skips New and so never learns its answer,
    # still opens a project that genuinely exists (a deployment's own projects
    # sort either side of a throwaway's).
    # The route takes no query: the person reads the whole list and finds the
    # project New named there. A deployment whose New was skipped has no such
    # project, so this step is skipped with its reason rather than failed — the
    # walk is honest about what it did not do.
    Step("The project that was made", "GET", "/api/projects",
         expect=expects.lists_project("projects", JOURNEY_SLUG,
                                      label=JOURNEY_SLUG_LABEL),
         needs="made_project"),
    Step("Delete project", "DELETE", f"/api/projects/{JOURNEY_SLUG}",
         expect=expects.all_of(expects.true("ok"),
                               expects.value_is("slug", JOURNEY_SLUG,
                                                label=JOURNEY_SLUG_LABEL)),
         writes=True),
    Step("Open the board", "GET", "/api/board", query={"project": "<project>"},
         expect=expects.has_keys("project", "groups", "counts")),
    Step("Open a Task", "GET", "/api/tasks/<task>",
         expect=expects.has_keys("task", "plan", "executions")),
    # What agents said about the Task through the message gate, and the
    # human's own note for its next execution. The note is kept with the Task
    # and moves no state, so the Tasks below are still where the board put them.
    Step("A Task's messages", "GET", "/api/tasks/<task>/messages",
         expect=expects.all_of(expects.true("ok"), expects.has_keys("messages"))),
    Step("Leave a note on a Task", "POST", "/api/tasks/<task>/note",
         body={"note": "Keep the change small; reuse the helper that is there."},
         expect=expects.true("ok"), writes=True),
    # A parked Task is a draft until its specification is approved: the owner
    # approves the hash the Task view showed, and only then releases it.
    Step("Approve a specification", "POST", "/api/tasks/<release_task>/approve",
         body={"sha256": "<spec_hash>"},
         expect=expects.all_of(expects.true("ok"), expects.has_keys("version")),
         writes=True),
    Step("Release a parked Task", "POST", "/api/tasks/<release_task>/release",
         expect=expects.true("ok"), writes=True),
    # Back to parked, as a draft, from a state nothing is running in.
    Step("Revise a queued Task", "POST", "/api/tasks/<queued>/revise",
         expect=expects.true("ok"), writes=True, needs="queued"),
    # Re-plan, beside requeue: the failed Task a Planner session filed is handed
    # to the Planner in one turn of that session, with a message the system
    # writes. It moves no Task, so the requeue after it still finds it failed.
    Step("Re-plan a failed Task", "POST", "/api/tasks/<failed_task>/replan",
         expect=expects.all_of(expects.true("ok"), expects.has_keys("session")),
         writes=True),
    Step("Requeue a failed Task", "POST", "/api/tasks/<failed_task>/requeue",
         expect=expects.true("ok"), writes=True),
    Step("Cancel a parked Task", "POST", "/api/tasks/<cancel_task>/cancel",
         expect=expects.true("ok"), writes=True),
    # A building Task is stopped, not cancelled: the Task view names the
    # execution a stop is bound to, and the request names it back. The
    # Scheduler honours it at the next Worker boundary; the click moves nothing.
    Step("A building Task's view", "GET", "/api/tasks/<building>",
         expect=expects.has_keys("stop"), needs="building"),
    Step("Stop a building Task", "POST", "/api/tasks/<building>/stop",
         body={"epoch": "<building_epoch>"},
         expect=expects.all_of(expects.true("ok"), expects.has_keys("request")),
         writes=True, needs="building_epoch"),
    # The merge queue: is this pull request proven on the default branch as it
    # is now? The click files a request the builder answers; it merges nothing.
    Step("Prove a reviewing Task on main", "POST", "/api/tasks/<reviewing>/prove",
         expect=expects.true("ok"), writes=True, needs="reviewing"),

    # planning
    # The panel's own chat over TPH: plain JSON and one SSE
    # stream, relayed by the panel's own `/tph/` proxy and session.
    # Starting a session and
    # sending a message are writes a deployed read-only pass skips and names,
    # exactly as the board's own actions are.
    Step("The planning sessions", "GET", "/tph/sessions",
         expect=expects.listed("sessions", required=False)),
    Step("Start a planning session", "POST", "/tph/sessions",
         body={"project": "<project>", "title": "a journey session"},
         expect=expects.has_keys("id"), writes=True),
    Step("Send a message", "POST", "/tph/sessions/<tph_session>/messages",
         body={"content": "hello"}, expect=expects.true("ok"), writes=True),
    Step("The session's events", "GET",
         "/tph/sessions/<tph_session>/events",
         expect=expects.non_empty_list("events")),
    Step("The session streams", "GET",
         "/tph/sessions/<tph_session>/stream",
         expect=expects.tph_stream()),
    # The Filed rail's read, and the human's own edit. The read is the
    # panel's (`GET /api/planning/sessions/<id>/tasks`, the Tasks this session
    # filed, newest first); the edit writes a parked Task through
    # `tomsquad_edit_parked`, so a deployed read-only pass skips and names it,
    # exactly as the board's own actions are skipped. The edit acts on the Task
    # the board taught as `<edit_task>` — the third parked one — because the
    # first two were released and cancelled before this step runs, and only a
    # Task still parked can be edited.
    Step("The Tasks this session filed", "GET",
         "/api/planning/sessions/<tph_session>/tasks",
         expect=expects.has_keys("session", "project", "tasks")),
    Step("Edit a parked Task", "POST", "/api/tasks/<edit_task>/edit",
         body={"title": "a journey edit"}, expect=expects.true("ok"),
         writes=True),
    # A plan — the Tasks one session filed — approved and released with one
    # action each. The rail's read of it shows every draft with its hash; the
    # approval names all of them back, and the release queues what is approved.
    Step("A plan's Tasks", "GET", "/api/planning/sessions/<plan_session>/tasks",
         expect=expects.has_keys("session", "project", "tasks"),
         needs="plan_session"),
    Step("Approve a plan", "POST", "/api/planning/sessions/<plan_session>/approve",
         body={"specs": "<plan_specs>"},
         expect=expects.all_of(expects.true("ok"), expects.has_keys("approved")),
         writes=True, needs="plan_specs"),
    Step("Release a plan", "POST", "/api/planning/sessions/<plan_session>/release",
         expect=expects.all_of(expects.true("ok"), expects.has_keys("released")),
         writes=True, needs="plan_specs"),
    # The owner's go: a second plan's drafts approved and all of its Tasks
    # released with one action, all or nothing. It merges nothing.
    Step("A plan to go", "GET", "/api/planning/sessions/<go_session>/tasks",
         expect=expects.has_keys("session", "project", "tasks"),
         needs="go_session"),
    Step("Go for a plan", "POST", "/api/planning/sessions/<go_session>/go",
         body={"specs": "<go_specs>"},
         expect=expects.all_of(expects.true("ok"),
                               expects.has_keys("approved", "released")),
         writes=True, needs="go_specs"),
    # A Blocking Relation unlinked from the Task view: the plan's second Task
    # no longer waits on its first. After the plan's own two actions, which
    # read the plan's order.
    Step("Unlink a Blocking Relation", "POST", "/api/tasks/<unlink_task>/unlink",
         body={"blocker": "<unlink_blocker>"},
         expect=expects.all_of(expects.true("ok"), expects.has_keys("workable")),
         writes=True, needs="unlink_task"),
    # The owner's end of a plan: a third plan's Tasks cancelled in one action,
    # a Task with a pull request named and left. A plan of its own, so the go's
    # plan above stays what its go made it.
    Step("Cancel a plan", "POST", "/api/planning/sessions/<cancel_session>/cancel",
         expect=expects.all_of(expects.true("ok"),
                               expects.has_keys("cancelled", "stopped", "left")),
         writes=True, needs="cancel_session"),

    # builder
    Step("The builder", "GET", "/api/builder",
         expect=expects.non_empty_list("projects")),
    Step("Pause the builder", "POST", "/api/builder/<project>/control",
         body={"desired": PAUSED},
         expect=expects.all_of(expects.true("ok"),
                               expects.value_is("desired", PAUSED)),
         writes=True),

    # skills
    Step("The suggestions", "GET", "/api/skills/suggestions",
         query={"project": "<project>"},
         expect=expects.has_keys("suggestions", "suppressions")),
    Step("The proposals", "GET", "/api/skills/proposals",
         query={"project": "<project>"},
         expect=expects.non_empty_list("proposals")),
    Step("Open a proposal", "GET", "/api/skills/proposals/<proposal>",
         expect=expects.has_keys("proposal", "evidence", "validation",
                                 "reserved", "existing", "diff",
                                 "current_version")),
    Step("The skills", "GET", "/api/skills",
         expect=expects.non_empty_list("skills")),
    Step("Approve the proposal", "POST",
         "/api/skills/proposals/<proposal>/approve",
         expect=expects.all_of(expects.true("ok"),
                               expects.has_keys("skill", "version")),
         writes=True),
    Step("Reject a proposal", "POST",
         "/api/skills/proposals/<reject_proposal>/reject",
         body={"reason": REJECTED_REASON}, expect=expects.true("ok"),
         writes=True),
    Step("Retire the skill", "POST", "/api/skills/<skill>/retire",
         body={"reason": RETIRED_REASON}, expect=expects.true("ok"),
         writes=True),
    Step("Dismiss the suggestion", "POST",
         "/api/skills/suggestions/<suggestion>/dismiss",
         body={"reason": DISMISSED_REASON}, expect=expects.true("ok"),
         writes=True),
    Step("Reopen what was suppressed", "POST", "/api/skills/reopen",
         body={"key": "<suppression_key>"}, expect=expects.true("ok"),
         writes=True),
    Step("Suggest from the Task", "POST", "/api/skills/suggest",
         body={"task": "<task>", "note": "a lesson the human wrote"},
         expect=expects.all_of(expects.true("ok"),
                               expects.has_keys("suggestion")),
         writes=True),

    # docs
    Step("The documentation units", "GET", "/api/docs/units",
         query={"project": "<project>"},
         expect=expects.has_keys("project", "enabled", "directory", "units")),
    # The two reads the reader pane and its search box call — the unit a
    # person opens, and the units a word appears in.
    Step("Read the unit", "GET", "/api/docs/page",
         query={"project": "<project>", "path": "<unit>"},
         expect=expects.has_keys("project", "path", "title", "blocks", "links",
                                 "backlinks", "status", "stamp", "truncated",
                                 "read_commit", "read_at", "updated_at")),
    # The word comes from the unit the page step just read, so a deployment with
    # no opted-in documentation — where that step is skipped — skips the search
    # too rather than failing it on the route's own honest 404.
    Step("Search the documentation", "GET", "/api/docs/search",
         query={"project": "<project>", "q": "<doc_word>"},
         expect=expects.has_keys("project", "q", "limit", "count", "results")),
    Step("Refresh the stale unit", "POST", "/api/docs/refresh",
         body={"project": "<project>", "units": ["<unit>"]},
         expect=expects.all_of(expects.true("ok"),
                               expects.value_is("state", "parked")),
         writes=True),
    Step("The architecture snapshot", "GET",
         "/api/projects/<project>/architecture",
         expect=expects.has_keys("enabled", "status", "commit", "created_at",
                                 "errors", "elements", "relationships",
                                 "mermaid")),
    # The computed model beside the human's — the Code graph section's
    # own read, clicked like every other route the Docs view calls.
    Step("The code-graph snapshot", "GET",
         "/api/projects/<project>/codegraph",
         expect=expects.has_keys("enabled", "status", "commit", "created_at",
                                 "errors", "elements", "relationships")),
    # The Decision Record the builder read at the default branch's head, its
    # link check and the Planner's proposals — the Docs view's fourth read.
    Step("The decision record", "GET",
         "/api/projects/<project>/decisions",
         expect=expects.has_keys("enabled", "path", "status", "commit",
                                 "entries", "broken", "unlinked",
                                 "proposals")),

    # stocktake
    Step("Take the stocktake", "GET", "/api/skills/stocktake",
         expect=expects.non_empty_list("skills")),
    Step("Record the verdict", "POST", "/api/skills/<stocktake_skill>/verdict",
         body={"verdict": KEPT_VERDICT, "note": VERDICT_NOTE},
         expect=expects.true("ok"), writes=True),

    # proposals
    Step("File your own proposal", "POST", "/api/skills/proposals/human",
         body={"project": "<project>", "audience": "worker",
               "name": HUMAN_PROPOSAL_NAME, "stages": ["implementation"],
               "body": HUMAN_PROPOSAL_BODY},
         expect=expects.all_of(expects.true("ok"),
                               expects.has_keys("proposal")),
         writes=True),

    # replay
    Step("The replay runs", "GET", "/api/replay",
         expect=expects.has_keys("sets", "candidates", "baseline", "runs",
                                 "cases", "thresholds")),
    Step("Promote the candidate", "POST", "/api/replay/promote",
         body={"sha256": "<replay_candidate>"}, expect=expects.true("ok"),
         writes=True),

    # workers
    # The review surface for worker bundles — every part with its outcome,
    # the diff against the nearest profile of its Stage type, and the human's two
    # decisions. The list is a shape check, because a throwaway's seed holds no
    # bundle; the detail and the two decisions need one and are skipped and named
    # when there is none, exactly as the release's rollback is. The
    # two decisions are writes, so a pass against a deployment skips them too.
    Step("The worker bundles", "GET", "/api/worker-proposals",
         expect=expects.has_keys("bundles")),
    Step("Open a worker bundle", "GET", "/api/worker-proposals/<bundle>",
         expect=expects.has_keys("bundle", "parts", "nearest", "diff",
                                 "history", "refusals"),
         needs="bundle"),
    Step("Approve the worker bundle", "POST",
         "/api/worker-proposals/<bundle>/approve",
         expect=expects.true("ok"), writes=True, needs="bundle"),
    Step("Reject the worker bundle", "POST",
         "/api/worker-proposals/<bundle>/reject",
         body={"reason": WORKER_REJECTION}, expect=expects.true("ok"),
         writes=True, needs="bundle"),
    # Deprecation is the softer recorded human act — keep the plans that
    # exist, refuse the new ones — and un-deprecating writes its own row. Both
    # are writes, so a pass against a deployment skips and names them, and both
    # need the approved bundle the walk does not have in a throwaway.
    Step("Deprecate the worker profile", "POST",
         "/api/worker-proposals/<bundle>/deprecate",
         body={"reason": WORKER_DEPRECATION}, expect=expects.true("ok"),
         writes=True, needs="bundle"),
    Step("Un-deprecate the worker profile", "POST",
         "/api/worker-proposals/<bundle>/undeprecate",
         body={"reason": WORKER_UNDEPRECATION}, expect=expects.true("ok"),
         writes=True, needs="bundle"),

    # metrics
    Step("The metrics", "GET", "/api/metrics", query={"project": "<project>"},
         expect=expects.has_keys("summary", "tasks")),
    # The Planner's own figures, the second read the Metrics tab makes.
    Step("The Planner's metrics", "GET", "/api/metrics/planner",
         query={"project": "<project>"},
         expect=expects.has_keys("project", "project_metrics", "projects",
                                 "total", "tokens", "sources", "no_sessions")),
    Step("The cost", "GET", "/api/cost",
         expect=expects.has_keys("days", "cost", "unpriced_tokens")),
    # The measures the records declare — Findings per rule and
    # the skill numbers, each rate with its n.
    Step("The measures", "GET", "/api/measures",
         expect=expects.has_keys("findings", "skills")),

    # events
    Step("The live events", "GET", "/api/events/stream",
         query={"project": "<project>"}, text=True,
         expect=expects.event_stream()),

    # debug
    # The Debug view's health board — every first-party claim and the
    # names reported not covered. A shape check, because a throwaway may have
    # claimed nothing yet; the route answers both keys all the same.
    Step("The health board", "GET", "/api/health",
         expect=expects.has_keys("claims", "not_covered")),
    Step("The executions", "GET", "/api/debug/executions",
         expect=expects.non_empty_list("executions")),
    Step("One execution's events", "GET",
         "/api/debug/executions/<debug_task>/<debug_epoch>",
         expect=expects.non_empty_list("events")),
    # Why an attempt failed, in one answer. A shape check: the execution the
    # journey read may have failed nothing, and the route says so with the
    # same two keys.
    Step("Why it failed", "GET", "/api/debug/why/<debug_task>",
         expect=expects.has_keys("task", "attempt")),
    Step("Read a blob", "GET", "/api/debug/blob", query={"path": "<blob>"},
         text=True, expect=expects.is_text()),
    # What that execution left to be checked. The list is a shape — an
    # execution older than the packages has none — and the two reads of one
    # package are made only when the list named a sealed one.
    Step("The evidence of a Task", "GET", "/api/evidence/<debug_task>",
         expect=expects.has_keys("packages", "verify")),
    Step("One package's manifest", "GET",
         "/api/evidence/<debug_task>/<evidence_epoch>/manifest",
         expect=expects.has_keys("chain", "outcome"), needs="evidence_epoch"),
    Step("Download the package", "GET",
         "/api/evidence/<debug_task>/<evidence_epoch>/package.tar.gz",
         text=True, expect=expects.is_text(), needs="evidence_epoch"),

    # lessons
    # The public-source pass's own records with their evidence. The
    # expect is a shape — a deployment may never have run a pass — and the
    # project narrows it to the lessons of the Tasks the board showed.
    Step("The lessons", "GET", "/api/lessons", query={"project": "<project>"},
         expect=expects.has_keys("lessons", "counts")),

    # mcp
    # The MCP servers the Planner has, and the snapshot statuses the
    # builder recorded. A shape check, because a deployment may have no project
    # opted into the Architecture Model at all.
    Step("The MCP servers", "GET", "/api/mcp",
         expect=expects.has_keys("servers", "projects")),

    # messages
    # The exchange with an External Client, read in order with its authors,
    # its times and the flags its own text raised, and the reach its endpoint is
    # published on — a shape check, because a deployment may never have been
    # talked to at all, and a state and never the credential's value.
    Step("The exchange", "GET", "/api/board-messages",
         expect=expects.has_keys("messages", "reach")),

    # settings
    # A project's settings with the layer each value came from, one
    # save that names the revision it read, and the human's decision on what an
    # agent proposed. Approving is the write; a deployment where nothing was
    # proposed skips the two decisions and says so.
    Step("The project's settings", "GET", "/api/projects/<project>/settings",
         expect=expects.all_of(
             expects.true("ok"),
             expects.has_keys("revision", "settings", "groups", "roles",
                              "proposals", "sacred_gates"))),
    Step("Save a setting", "PUT", "/api/projects/<project>/settings",
         body={"revision": "<settings_revision>",
               "changes": {"limits.acceptance_timeout": 900}},
         expect=expects.true("ok"), writes=True),
    Step("The settings proposals", "GET", "/api/settings/proposals",
         query={"project": "<project>"}, expect=expects.has_keys("proposals")),
    Step("Approve a settings proposal", "POST",
         "/api/settings/proposals/<setting_proposal>/approve", body={},
         expect=expects.true("ok"), writes=True, needs="setting_proposal"),
    Step("Reject a settings proposal", "POST",
         "/api/settings/proposals/<setting_rejected>/reject",
         body={"reason": "Not wanted: the walk rejects one to press the control."},
         expect=expects.true("ok"), writes=True, needs="setting_rejected"),

    # profiles
    Step("The profiles", "GET", "/api/profiles",
         expect=expects.non_empty_list("profiles")),
    Step("Open a profile", "GET", "/api/profiles/<profile>",
         expect=expects.has_keys("profile", "prompt_text")),
    Step("Save the profile", "PUT", "/api/profiles/<profile>",
         body="<profile_fields>", expect=expects.true("ok"), writes=True),
    # Retirement is a record and a refusal, never a deleted file, and the
    # two are the human's own functions. Both are writes, so a pass against a
    # deployment skips and names them; the second leaves the profile nameable
    # again, so the walk does not change what a later read can offer.
    Step("Retire the profile", "POST", "/api/profiles/<profile>/retire",
         body={"reason": PROFILE_RETIREMENT}, expect=expects.true("ok"),
         writes=True),
    Step("Un-retire the profile", "POST", "/api/profiles/<profile>/unretire",
         body={"reason": PROFILE_UNRETIREMENT}, expect=expects.true("ok"),
         writes=True),

    # endpoints
    Step("The endpoints", "GET", "/api/endpoints",
         expect=expects.has_keys("profiles", "planner", "providers", "levels",
                                 "key_names")),
    # The save is a request the panel files and the builder answers, so
    # it is the one Settings step a pass with no builder skips — and its body is
    # the settings the list returned, never a model id this module made up.
    Step("Save the endpoint", "PUT", "/api/endpoints/<endpoint_profile>",
         body="<endpoint_settings>", expect=expects.true("ok"), writes=True),
    Step("Reset the endpoint", "POST",
         "/api/endpoints/<endpoint_profile>/reset",
         expect=expects.true("ok"), writes=True),
    Step("Save the provider", "PUT", "/api/providers/<provider>",
         body="<provider_fields>", expect=expects.true("ok"), writes=True),

    # release
    # The Release view, in the Settings group after Endpoints. Its read
    # answers the four keys the view draws, and a deployment with no release
    # answers null for current and previous rather than an empty object.
    Step("The release", "GET", "/api/release",
         expect=expects.has_keys("current", "previous", "smoke", "can_rollback")),
    # The one control asks the builder for a rollback through the queue; it is a
    # write, so a pass against a deployment skips and names it.
    # It needs a manifest to ask for, and `The release` teaches one only when a
    # release exists: a throwaway with none, and a deployment that has never
    # released, skips this with its reason rather than failing on a hole.
    Step("Roll back", "POST", "/api/release/rollback",
         body={"to": "<manifest>"}, expect=expects.true("ok"), writes=True,
         needs="manifest"),

    # deploy
    # The Deploy view, after Release. Its read answers what the view draws
    # whether or not a runner ever published: `configured` says which.
    Step("The deploy targets", "GET", "/api/deploy",
         expect=expects.has_keys("configured", "targets", "refs", "waiting",
                                 "running", "history")),
    # Asking the runner files a request and deploys nothing; it is a write to
    # the deployment's folder all the same.
    Step("Ask the deploy runner", "POST", "/api/deploy/refresh",
         expect=expects.true("ok"), writes=True),
    # The request itself, read back, and withdrawn before any runner took it:
    # the walk leaves the folder as it found it. All three need a target that
    # is not protected, which only a host with a runner publishes.
    Step("Deploy", "POST", "/api/deploy",
         body={"target": "<deploy_target>", "ref": "<deploy_ref>"},
         expect=expects.true("ok"), writes=True, needs="deploy_ref"),
    Step("One deploy", "GET", "/api/deploy/jobs/<deploy_job>",
         expect=expects.has_keys("job", "waiting", "log", "can_cancel"),
         needs="deploy_job"),
    Step("Withdraw the deploy", "POST", "/api/deploy/jobs/<deploy_job>/cancel",
         expect=expects.true("ok"), writes=True, needs="deploy_job"),

    # session
    # The walk ends where it began, and the cookie goes with it — as the shell
    # does, and as a name that is no surface closes the group above.
    Step("Sign out", "POST", "/api/logout", expect=expects.true("ok")),
)


#: The three clicks every visit opens with, whatever it does next: sign in, is
#: the session good, which projects are there. A caller that needs a project
#: and nothing else runs these, by name — never "the first three steps".
OPENING = tuple(step for step in STEPS
                if step.name in ("Sign in", "Is this session good?", "The projects"))


def run_stack(base_url: str, password: str, *,
               timeout: float = 20) -> RunReport:
    """:data:`STEPS` against a deployed panel, with every step that would change
    the deployment's own state **skipped and named** in the report.
    The read half is the human's own walk, so nothing more is
    needed to learn whether the panel answers; a real board is not this test's
    to release, requeue, cancel or pause.

    A deployment has a builder beside it, so this pass asks for one —
    the step whose answer is the builder's is a write as well, so the write rule
    is what skips it here.

    The steps are judged as :func:`rows_optional` judges them, because a
    deployment is not the seeded throwaway the fast pass walks, and a step it
    has nothing to click is named as skipped rather than failed
    (:data:`NO_ROWS`) — a deployment may never have run a Worker at all.

    The Planning view is the
    panel's chat over TPH, and every click it makes is a step above.
    """
    driver = Journey(base_url, password, timeout=timeout)
    driver.permits_writes = False
    driver.asks_builder = True
    driver.may_have_nothing = True
    return driver.run(rows_optional(STEPS))
