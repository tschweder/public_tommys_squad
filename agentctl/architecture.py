"""agentctl/architecture.py — the Architecture Model's client, pre-screen and graph.

One module the builder, the board server and
the panel share, with four jobs and nothing else:

- **The pre-screen.** :func:`prescreen` is the only lock this repository holds.
  Structurizr DSL can run scripts and read files (measurement showed that the pinned
  image has those features switched off and that ``!script`` does not execute),
  so DSL text is treated as hostile data: anything over ``DSL_LIMIT`` bytes, or
  naming ``!script``, ``!plugin``, ``!include``, ``!docs``, ``!adrs`` or
  ``extends``, is refused **by name** before a byte leaves the process.
- **The client.** :class:`Client` speaks JSON-RPC 2.0 to the sealed
  ``structurizr`` service, with the standard library alone
  (``urllib.request`` and ``json``, AGENTS.md §6) — never a new dependency. The
  address comes from :func:`config.architecture_url` (``STRUCTURIZR_URL``,
  defaulting to the internal service address), never a literal here.
- **The normalisation.** :func:`parse` is the pre-screen, then the ``parse``
  tool, then :func:`normalise`: the parsed workspace becomes one flat
  :class:`Graph` of :class:`Element` and :class:`Relationship` values, with
  systems and containers flattened, each element's ``tomsquad.paths``
  property split into globs, and each relationship the parser implied — one
  the model's text does not declare — marked as such.
- **The pure functions.** :func:`covering`, :func:`uncovered` and
  :func:`neighbourhood` answer the questions later readers ask of that graph,
  and they decide nothing. :func:`missing` and :func:`added` compare two
  graphs: what of the first is not in the second unchanged, and what the
  second adds — the Model Worker's gate reads the first, its pull request the
  second. :func:`planned_against_built` sets what a Task stated it would add
  beside what the second adds, in three lists. An implied relationship is
  never something a Task added.
- **The excerpt.** :func:`excerpt` is the one capped, scanned block of text a
  Worker's Task Briefing carries from that graph: the elements whose
  paths meet the Worker's paths and their one-hop relationships in both
  directions, rendered without a model and changed by nothing else.

The transport and the tool shapes are **measured facts**, pinned in
``tests/test_architecture_facts.py``: stateless Streamable HTTP on ``POST /mcp``
with no ``Mcp-Session-Id`` and no ``initialize`` first, the DSL passed as
**text** (never a filename), and ``parse`` answering the whole workspace as a
JSON document — or, for invalid DSL, the parser's own message.

Every refusal, timeout and invalid parse is recorded through
``agentctl.debuglog`` with :data:`COMPONENT`; the full DSL goes to
:func:`emit_blob`, never inline; and an emit failure never raises into a caller
and never changes the outcome. This module calls no model,
runs no git and writes no file.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass

from agentctl import config, debuglog, gates, textscan

COMPONENT = "architecture"

#: The pre-screen's own cap, in bytes. The service was measured to accept a
#: 307,689-byte DSL with no cap of its own: this limit is this system's.
DSL_LIMIT = 262144
#: How far :func:`neighbourhood` may walk, in hops.
MAX_DEPTH = 3
#: The client's default read timeout, in seconds.
TIMEOUT = 20
#: The board tool's answer cap, in bytes.
ANSWER_LIMIT = 16384
#: The briefing excerpt's cap, in bytes.
EXCERPT_LIMIT = 6144

#: The lines :func:`excerpt` renders. They are module constants so the
#: tests and a later reader read the same words, and so nothing infers them from
#: a module path.
COVERING_HEADING = "Elements covering your paths:"
DEPENDS_ON_YOU_HEADING = "Depends on you:"
YOU_DEPEND_ON_HEADING = "You depend on:"
SUMMARY_HEADING = "Systems and containers in the model:"
EXCERPT_NOT_IN_MODEL = "Your paths are not in the architecture model."
EXCERPT_NO_SUMMARY = "(no system or container is mapped)"
EXCERPT_TRUNCATED = "[... excerpt truncated ...]"
EXCERPT_WITHHELD = "{} item{} withheld: the scan named a payload"

#: The excerpt's own sections, for a truncation that never leaves a dangling one.
EXCERPT_HEADINGS = (COVERING_HEADING, DEPENDS_ON_YOU_HEADING,
                    YOU_DEPEND_ON_HEADING, SUMMARY_HEADING)

#: The kinds the no-paths summary lists: a Target Project's systems and its
#: containers. Components and people appear through a path's covering elements.
EXCERPT_SUMMARY_KINDS = ("softwareSystem", "container")

#: Every directive the pre-screen refuses, whatever the server would do with it.
#: Multi-file workspaces are therefore unsupported.
REFUSED_DIRECTIVES = ("!script", "!plugin", "!include", "!docs", "!adrs", "extends")

#: The one DSL tool :func:`parse` calls. The service lists six;
#: this is the one that returns the whole workspace.
PARSE_TOOL = "parse"

#: The property an element maps its code with: comma-separated globs.
PATHS_PROPERTY = "tomsquad.paths"

_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
_EXTENDS = re.compile(r"(?<!\w)extends(?!\w)", re.IGNORECASE)


class ArchitectureRefused(ValueError):
    """The pre-screen refused the DSL, naming the directive or the size."""


class ArchitectureInvalid(ValueError):
    """The service refused the DSL; the message is the parser's own."""


class ArchitectureUnavailable(RuntimeError):
    """The service could not be reached; ``reason`` is ``timeout`` or ``unreachable``."""

    def __init__(self, reason: str, detail: str = ""):
        if reason not in ("timeout", "unreachable"):
            raise ValueError(f"unknown ArchitectureUnavailable reason {reason!r}")
        self.reason = reason
        self.detail = detail
        super().__init__(f"the architecture service is {reason}"
                         + (f": {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# Emission (it never changes the outcome)


def _emit(kind: str, **fields) -> None:
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass  # instrumentation never raises into its caller


def _emit_blob(kind: str, name: str, content: str, **fields) -> None:
    try:
        debuglog.emit_blob(COMPONENT, kind, name, content, **fields)
    except Exception:
        pass


def _refused(message: str, text: str, **fields) -> None:
    """One refusal: the event names what was refused, the blob holds the DSL."""
    _emit("architecture.refused", message=message, **fields)
    _emit_blob("architecture.dsl", "dsl", text, message=message)


def _invalid(message: str, text: str, **fields) -> None:
    _emit("architecture.invalid", message=message, **fields)
    _emit_blob("architecture.dsl", "dsl", text, message=message)


# ---------------------------------------------------------------------------
# The pre-screen


def prescreen(text: str) -> str:
    """Refuse hostile DSL by name before it can reach the service.

    Returns ``text`` unchanged when it is acceptable. Raises
    :class:`ArchitectureRefused` naming the size when the text is over
    :data:`DSL_LIMIT` bytes (UTF-8), or naming the directive when a line begins
    — after whitespace, case-insensitively — with one of the ``!`` directives,
    or when ``extends`` appears as a word outside a string literal (Structurizr
    spells it ``workspace extends ./base.dsl``, so it is never at a line start).

    A quoted string is text, not a directive: a description that mentions
    ``!include`` is not refused. A comment naming ``extends`` is refused, which
    is the safe direction — the lock fails closed.
    """
    size = len(text.encode("utf-8"))
    if size > DSL_LIMIT:
        message = f"the DSL is {size} bytes, over the DSL_LIMIT of {DSL_LIMIT} bytes"
        _refused(message, text, bytes=size, limit=DSL_LIMIT)
        raise ArchitectureRefused(message)

    bare = _QUOTED.sub('""', text)  # strings are data, not directives
    for line in bare.splitlines():
        stripped = line.strip().lower()
        for directive in REFUSED_DIRECTIVES:
            refused = (stripped.startswith(directive) if directive.startswith("!")
                       else bool(_EXTENDS.search(line)))
            if refused:
                message = f"{directive} is refused by the DSL pre-screen"
                _refused(message, text, directive=directive)
                raise ArchitectureRefused(message)
    return text


# ---------------------------------------------------------------------------
# The client


def _reply(raw: str):
    """The JSON-RPC message in one response body, or ``None``.

    The pinned image answers plain JSON; a stateless Streamable HTTP
    server may also frame its answer as one Server-Sent Event, so the last
    ``data:`` line is the fallback rather than a hard failure.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        if line.startswith("data:"):
            try:
                return json.loads(line[5:].strip())
            except ValueError:
                continue
    return None


def _error_message(reply: dict) -> str:
    """A JSON-RPC error's own message, which is what a caller must see."""
    error = reply.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    if isinstance(error, str) and error:
        return error
    return "the architecture service refused the request"


class Client:
    """A stdlib JSON-RPC 2.0 client for the sealed Structurizr service.

    ``base_url`` is the service's MCP endpoint — normally
    :func:`config.architecture_url`. Every call is one ``tools/call`` on
    ``POST /mcp``; no session header and no ``initialize`` are sent, because
    the pinned server was measured to be stateless and needs neither.
    """

    def __init__(self, base_url=None, timeout=TIMEOUT):
        self.base_url = str(base_url or config.architecture_url()).rstrip("/")
        self.timeout = TIMEOUT if timeout is None else timeout
        self._id = 1

    def call(self, tool: str, arguments: dict) -> dict:
        """Call one MCP tool; return its JSON-RPC ``result`` object.

        A timeout is :class:`ArchitectureUnavailable` ``timeout``, a refused
        connection ``unreachable``, and a JSON-RPC error object (or a body that
        is no JSON-RPC message at all) :class:`ArchitectureInvalid` carrying the
        message the service gave.
        """
        payload = {
            "jsonrpc": "2.0",
            "id": self._id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        self._id += 1
        request = urllib.request.Request(
            self.base_url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            # An HTTP error can still carry a JSON-RPC error object; when it
            # does, that message is the answer a caller needs.
            body = ""
            try:
                body = error.read().decode("utf-8", "replace")
            except Exception:
                pass
            reply = _reply(body)
            if isinstance(reply, dict) and "error" in reply:
                raise ArchitectureInvalid(_error_message(reply)) from error
            raise ArchitectureUnavailable(
                "unreachable",
                f"HTTP {error.code} from the architecture service") from error
        except TimeoutError as error:
            raise ArchitectureUnavailable("timeout", str(error)) from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise ArchitectureUnavailable("timeout", str(error.reason)) from error
            raise ArchitectureUnavailable("unreachable", str(error.reason)) from error
        except OSError as error:
            raise ArchitectureUnavailable("unreachable", str(error)) from error

        reply = _reply(raw)
        if not isinstance(reply, dict):
            raise ArchitectureInvalid(
                "the architecture service answered with no JSON-RPC message")
        if "error" in reply:
            raise ArchitectureInvalid(_error_message(reply))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# The normalised graph


@dataclass(frozen=True)
class Element:
    """One C4 element, flattened: systems and containers keep their parent's id."""

    id: object
    kind: str
    name: str
    technology: str
    description: str
    parent: object
    paths: tuple


@dataclass(frozen=True)
class Relationship:
    """One directed relationship, by the ids of its source and destination.

    ``implied`` marks an Implied Relationship: one the parser added that the
    model's text does not declare — for ``person -> container`` it adds
    ``person -> system`` too — and that it linked to the relationship it was
    implied from. A graph stored before the mark existed carries none, and
    every relationship in it reads as declared."""

    source: object
    destination: object
    description: str
    technology: str
    implied: bool = False


@dataclass(frozen=True)
class Graph:
    """The whole normalised workspace: flat elements and their relationships."""

    elements: tuple
    relationships: tuple

    def to_json(self) -> dict:
        """A JSON-ready document, the shape ``from_json`` reads back."""
        return {
            "elements": [
                {"id": element.id, "kind": element.kind, "name": element.name,
                 "technology": element.technology, "description": element.description,
                 "parent": element.parent, "paths": list(element.paths)}
                for element in self.elements
            ],
            # The mark is written only where it is true, so a graph without an
            # implied relationship is stored as it always was.
            "relationships": [
                {"source": relationship.source, "destination": relationship.destination,
                 "description": relationship.description,
                 "technology": relationship.technology,
                 **({"implied": True} if relationship.implied else {})}
                for relationship in self.relationships
            ],
        }

    @classmethod
    def from_json(cls, data) -> "Graph":
        """Read ``to_json``'s document back — a dict, or the JSON text of one."""
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            data = {}
        elements = tuple(
            Element(id=item.get("id"), kind=str(item.get("kind") or ""),
                    name=str(item.get("name") or ""),
                    technology=str(item.get("technology") or ""),
                    description=str(item.get("description") or ""),
                    parent=item.get("parent"),
                    paths=tuple(str(path) for path in item.get("paths") or ()))
            for item in data.get("elements") or () if isinstance(item, dict)
        )
        relationships = tuple(
            Relationship(source=item.get("source"), destination=item.get("destination"),
                         description=str(item.get("description") or ""),
                         technology=str(item.get("technology") or ""),
                         implied=item.get("implied") is True)
            for item in data.get("relationships") or () if isinstance(item, dict)
        )
        return cls(elements, relationships)


#: Which child collection belongs under which parent kind.
_CHILDREN = {"softwareSystem": ("containers", "container"),
             "container": ("components", "component")}


def _paths(item: dict) -> tuple:
    """``tomsquad.paths``, comma-separated, stripped, with empties dropped."""
    properties = item.get("properties")
    raw = properties.get(PATHS_PROPERTY) if isinstance(properties, dict) else None
    if not isinstance(raw, str):
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _level(items, kind: str, parent, elements: list, relationships: list) -> None:
    """Add one level, flattening its children with ``parent`` set to this id."""
    for item in items or ():
        if not isinstance(item, dict):
            continue
        elements.append(Element(
            id=item.get("id"), kind=kind, name=str(item.get("name") or ""),
            technology=str(item.get("technology") or ""),
            description=str(item.get("description") or ""),
            parent=parent, paths=_paths(item)))
        for relationship in item.get("relationships") or ():
            _relationship(relationship, relationships)
        child = _CHILDREN.get(kind)
        if child is not None:
            _level(item.get(child[0]), child[1], item.get("id"), elements, relationships)


#: The key the parser links an implied relationship to the one it was implied
#: from with; a relationship the model's text declares carries none.
LINKED = "linkedRelationshipId"


def _relationship(item, relationships: list) -> None:
    if not isinstance(item, dict):
        return
    relationships.append(Relationship(
        source=item.get("sourceId"), destination=item.get("destinationId"),
        description=str(item.get("description") or ""),
        technology=str(item.get("technology") or ""),
        implied=item.get(LINKED) not in (None, "")))


def normalise(document: dict) -> Graph:
    """Flatten one parsed workspace into a :class:`Graph`.

    People and software systems are the top level; containers and components are
    flattened with ``parent`` set to the id of what contains them. Relationships
    are read from the element that owns them, and any the document lists at the
    top of ``model`` too; duplicates are dropped, first one wins. A
    relationship the parser implied — it links it to the one it was implied
    from (:data:`LINKED`) — is marked ``implied``. The parser never gives an
    implied relationship beside a declared one with the same ends, description
    and technology: it refuses such a declaration, so no duplicate dropped here
    takes a mark with it.
    """
    model = (document or {}).get("model") or {}
    elements: list = []
    relationships: list = []
    _level(model.get("people"), "person", None, elements, relationships)
    _level(model.get("softwareSystems"), "softwareSystem", None, elements, relationships)
    for item in model.get("relationships") or ():
        _relationship(item, relationships)

    seen = set()
    unique = []
    for relationship in relationships:
        key = (relationship.source, relationship.destination,
               relationship.description, relationship.technology)
        if key in seen:
            continue
        seen.add(key)
        unique.append(relationship)
    return Graph(tuple(elements), tuple(unique))


# ---------------------------------------------------------------------------
# Parse (the pre-screen, the tool, the normalisation)


def _content_text(result: dict) -> str:
    """The text of a ``tools/call`` answer's first content item."""
    content = result.get("content")
    for item in content if isinstance(content, list) else ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            return item["text"]
    return ""


def parse(text: str, client: Client) -> Graph:
    """Pre-screen ``text``, parse it through ``client``, and flatten the result.

    Raises :class:`ArchitectureRefused` before the call when the pre-screen
    refuses the text, :class:`ArchitectureUnavailable` when the service cannot
    be reached, and :class:`ArchitectureInvalid` when the service answers the
    parser's own refusal rather than a workspace document.
    """
    prescreen(text)
    size = len(text.encode("utf-8"))
    try:
        result = client.call(PARSE_TOOL, {"dsl": text})
    except ArchitectureUnavailable as error:
        _emit("architecture.unavailable", reason=error.reason, detail=str(error))
        _emit_blob("architecture.dsl", "dsl", text, reason=error.reason)
        raise
    except ArchitectureInvalid as error:
        _invalid(str(error), text)
        raise

    message = _content_text(result)
    try:
        document = json.loads(message)
    except ValueError:
        document = None
    if result.get("isError") or not isinstance(document, dict):
        _invalid(message, text)
        raise ArchitectureInvalid(message)

    graph = normalise(document)
    _emit("architecture.parsed", elements=len(graph.elements),
          relationships=len(graph.relationships), bytes=size)
    return graph


# ---------------------------------------------------------------------------
# The pure functions over the graph


def covering(graph: Graph, path: str) -> list:
    """Every element whose ``tomsquad.paths`` matches ``path``, in graph order.

    Matched with :func:`agentctl.gates.matches`, the same rule a Worker's paths
    are matched with.
    """
    return [element for element in graph.elements
            if any(gates.matches(path, pattern) for pattern in element.paths)]


def uncovered(graph: Graph, paths) -> list:
    """The paths of ``paths`` that no element of ``graph`` covers, in their order."""
    return [path for path in paths or () if not covering(graph, path)]


# ---------------------------------------------------------------------------
# Two models compared: what was there, and what was added
#
# The Worker that adds what a Task built to the model may only add. Whether it
# did is decided here, on the two normalised graphs and with no model: every
# element, path glob and declared relationship of the model it started from is
# in the model it left, unchanged. An element is known by where it stands — its kind
# and name, and those of every element that contains it — and never by the
# number the parser gave it, because a new element written above an old one
# renumbers every element after it. A relationship is known by its two ends,
# its description and its technology. What is held is what the model it
# started from declares: a relationship the parser implied there follows from
# the declared ones, so one that a relationship the Worker declared changed or
# took away was neither removed nor altered by it.


def _keys(graph: Graph) -> dict:
    """Each element's id, as text, to where it stands: ``((kind, name), …)``,
    outermost first. A parent the graph does not hold ends the chain, and so
    does a cycle."""
    by_id = {str(element.id): element for element in graph.elements}
    keys = {}
    for element in graph.elements:
        chain, seen, current = [], set(), element
        while current is not None and str(current.id) not in seen:
            seen.add(str(current.id))
            chain.append((current.kind, current.name))
            current = (None if current.parent is None
                       else by_id.get(str(current.parent)))
        keys[str(element.id)] = tuple(reversed(chain))
    return keys


def _where(key) -> str:
    """An element's place as a reader names it: ``System / Container``."""
    return " / ".join(name for _kind, name in key)


def _relationships(graph: Graph, keys: dict, *, declared: bool = False) -> list:
    """Each relationship as ``(source key, destination key, description,
    technology)``, in the graph's order; one whose end the graph does not hold
    keeps that end's id. ``declared`` leaves out the ones the parser implied:
    what a model's text declares, which is all a Worker can have written."""
    return [(keys.get(str(item.source), (("", str(item.source)),)),
             keys.get(str(item.destination), (("", str(item.destination)),)),
             item.description, item.technology)
            for item in graph.relationships if not (declared and item.implied)]


def missing(base: Graph, head: Graph) -> list:
    """What of ``base`` is not in ``head`` unchanged, one sentence each.

    An element of ``base`` is in ``head`` when an element stands at the same
    place there with the same technology and description, and its path globs
    include every glob it had — a glob added to an element is an addition. A
    relationship ``base`` declares is in ``head`` when one with the same two
    ends, description and technology is; one ``base`` holds as implied is not
    looked for, and a graph stored before the mark declares every one it
    holds. ``[]`` when ``head`` only adds to ``base``.
    """
    base_keys, head_keys = _keys(base), _keys(head)
    at = {}
    for element in head.elements:
        at.setdefault(head_keys[str(element.id)], []).append(element)
    found = []
    for element in base.elements:
        key = base_keys[str(element.id)]
        named = f"the element {_where(key)} ({element.kind})"
        candidates = at.get(key) or []
        if not candidates:
            found.append(f"{named} is removed, renamed or moved")
            continue
        same = [other for other in candidates
                if (other.technology, other.description)
                == (element.technology, element.description)]
        if not same:
            found.append(f"{named} is altered: its technology or its description"
                         f" changed")
            continue
        if not any(set(element.paths) <= set(other.paths) for other in same):
            lost = sorted(set(element.paths) - set().union(
                *(set(other.paths) for other in same)))
            found.append(f"{named} is altered: its path globs no longer include "
                         + ", ".join(f"`{glob}`" for glob in lost))
    # Counted, not a set: of two identical relationships, removing one is a
    # removal. Looked for among everything ``head`` holds, as before the mark.
    held = Counter(_relationships(head, head_keys))
    for source, destination, description, technology in _relationships(
            base, base_keys, declared=True):
        if held[(source, destination, description, technology)] > 0:
            held[(source, destination, description, technology)] -= 1
            continue
        said = ", ".join(part for part in (description, technology) if part)
        found.append(f"the relationship {_where(source)} -> {_where(destination)}"
                     + (f" ({said})" if said else "") + " is removed or altered")
    return found


def added(base: Graph, head: Graph) -> dict:
    """What ``head`` holds beyond ``base``: the elements at a place ``base`` has
    none, as ``Place (kind)``, and the relationships ``head`` declares that
    ``base`` does not, as ``From -> To: description``, each in ``head``'s
    order. Implied relationships take no part, on either side: one the parser
    implied is no addition, because the model's text does not declare it, and
    one ``base`` held only as implied that ``head`` declares is one, because
    the text now does. A graph stored before the mark declares all it holds."""
    base_keys, head_keys = _keys(base), _keys(head)
    places = set(base_keys.values())
    elements = [f"{_where(head_keys[str(element.id)])} ({element.kind})"
                for element in head.elements
                if head_keys[str(element.id)] not in places]
    before = set(_relationships(base, base_keys, declared=True))
    relationships = [
        f"{_where(source)} -> {_where(destination)}"
        + (f": {description}" if description else "")
        for source, destination, description, technology
        in _relationships(head, head_keys, declared=True)
        if (source, destination, description, technology) not in before]
    return {"elements": elements, "relationships": relationships}


# ---------------------------------------------------------------------------
# Planned against built
#
# A code Task may state the elements and relationships it is meant to add
# (``stages.validate_intended``). What it built is what the model after it
# declares beyond what the model before it declared. The two are compared here,
# with no model:
# an element by its identifier — the name it has in the model — and a
# relationship by the identifiers of its two ends. Three lists come out:
# planned and built, built but not planned, planned but not built. A Task that
# states nothing planned nothing, so everything it added is built but not
# planned. A relationship the parser implied takes no part in the lists: the
# model's text does not declare it, so no Worker built it, and one the model
# before held only as implied that the model after declares was built, because
# a Worker wrote it. The lists are data: they decide nothing.

#: The three lists, in the order a reader reads them.
PLANNED_LISTS = ("planned_and_built", "built_not_planned", "planned_not_built")


def _built(base: Graph, head: Graph) -> tuple:
    """What ``head`` holds beyond ``base``: the names of the elements at a place
    ``base`` has none, and the ``(from, to)`` names of the relationships
    ``head`` declares and ``base`` does not, counted, each in ``head``'s
    order."""
    base_keys, head_keys = _keys(base), _keys(head)
    places = set(base_keys.values())
    elements = [head_keys[str(element.id)][-1][1] for element in head.elements
                if head_keys[str(element.id)] not in places]
    held = Counter(_relationships(base, base_keys, declared=True))
    relationships = []
    for item in _relationships(head, head_keys, declared=True):
        if held[item] > 0:
            held[item] -= 1
            continue
        relationships.append((item[0][-1][1] if item[0] else "",
                              item[1][-1][1] if item[1] else ""))
    return elements, relationships


def planned_against_built(statement, base: Graph, head: Graph) -> dict:
    """The three lists of planned against built, for a Task's statement and
    the model before (``base``) and after (``head``) it.

    ``statement`` is a normalised statement (``stages.validate_intended`` or
    ``stages.intended_of``); ``None`` states nothing. Each list holds
    ``elements`` — identifiers — and ``relationships`` — ``From -> To`` — the
    planned ones in the statement's order, the built ones in ``head``'s.
    """
    statement = statement or {}
    planned_elements = [element["identifier"]
                        for element in statement.get("elements") or ()]
    planned_pairs = [(item["from"], item["to"])
                     for item in statement.get("relationships") or ()]
    built_elements, built_pairs = _built(base, head)

    def unique(items) -> list:
        return list(dict.fromkeys(items))

    def arrow(pair) -> str:
        return f"{pair[0]} -> {pair[1]}"
    return {
        "planned_and_built": {
            "elements": [name for name in planned_elements if name in built_elements],
            "relationships": [arrow(pair) for pair in planned_pairs
                              if pair in built_pairs]},
        "built_not_planned": {
            "elements": unique(name for name in built_elements
                               if name not in planned_elements),
            "relationships": unique(arrow(pair) for pair in built_pairs
                                    if pair not in planned_pairs)},
        "planned_not_built": {
            "elements": [name for name in planned_elements
                         if name not in built_elements],
            "relationships": [arrow(pair) for pair in planned_pairs
                              if pair not in built_pairs]},
    }


def neighbourhood(graph: Graph, element_ids, depth: int = 1):
    """The elements and relationships reachable from ``element_ids``, both ways.

    The named elements are included at hop 0; a relationship is returned when
    its nearer end is within ``depth - 1`` hops, so one hop out is the named
    elements and their own relationships, nothing further. Order is the graph's
    order, and ``depth`` is capped at :data:`MAX_DEPTH`.
    """
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        depth = 1
    depth = max(0, min(depth, MAX_DEPTH))

    ids = [element_ids] if isinstance(element_ids, (str, int)) else list(element_ids or ())
    by_id = {str(element.id): element for element in graph.elements}

    hop: dict = {}
    frontier: list = []
    for element_id in ids:
        element = by_id.get(str(element_id))
        if element is not None and str(element.id) not in hop:
            hop[str(element.id)] = 0
            frontier.append(element)

    for _ in range(depth):
        following: list = []
        for element in frontier:
            for relationship in graph.relationships:
                for near, far in ((relationship.source, relationship.destination),
                                  (relationship.destination, relationship.source)):
                    if str(near) != str(element.id):
                        continue
                    other = by_id.get(str(far))
                    if other is None or str(other.id) in hop:
                        continue
                    hop[str(other.id)] = hop[str(element.id)] + 1
                    following.append(other)
        frontier = following

    elements = [element for element in graph.elements if str(element.id) in hop]
    relationships = [
        relationship for relationship in graph.relationships
        if str(relationship.source) in hop and str(relationship.destination) in hop
        and min(hop[str(relationship.source)], hop[str(relationship.destination)]) < depth
    ]
    return elements, relationships


# ---------------------------------------------------------------------------
# The briefing excerpt
#
# The way a Worker receives the model: one capped, scanned block of plain text
# that the briefing places after the repository map. It is rendered here,
# without a model, from the graph the Architecture Snapshot recorded — never from the
# service, a repository or a database. It is a fact below the binding rules: it
# grants nothing, changes no path, tool, gate or Acceptance Command, and is the
# same shape as the repository map (deterministic, capped, cut between whole
# elements). Every free-text field is scanned first: what a Worker
# reads is the scan's clean text, and an item whose scan names a payload is withheld
# and counted rather than passed through.


def _scanned(value) -> tuple:
    """``(clean text, flagged)`` for one free-text field."""
    clean, flags = textscan.scan(str(value if value is not None else ""))
    return clean, bool(flags)


def _item_line(element, description, technology="") -> tuple:
    """One element or relationship as a plain line: ``(line, flagged)``.

    The line carries the element's name, its kind and its technology, and then
    the relationship's description — the four facts the excerpt is for. A field
    the scan names a payload in withholds the whole item: the payload is removed
    and the count is what the excerpt reports.
    """
    name, name_flagged = _scanned(element.name)
    kind, kind_flagged = _scanned(element.kind)
    element_technology, element_flagged = _scanned(element.technology)
    text, text_flagged = _scanned(description)
    relation_technology, relation_flagged = _scanned(technology)

    parts = [part for part in (kind, element_technology) if part]
    line = f"- {name}" + (f" ({', '.join(parts)})" if parts else "")
    if text:
        line += f": {text}"
        if relation_technology:
            line += f" ({relation_technology})"
    flagged = any((name_flagged, kind_flagged, element_flagged, text_flagged,
                   relation_flagged))
    return line, flagged


def _withheld_line(count: int) -> str:
    """The one line that says how many items the scan withheld."""
    return "[" + EXCERPT_WITHHELD.format(count, "" if count == 1 else "s") + "]"


def _excerpt_text(lines, withheld: int, truncated: bool) -> str:
    """The excerpt's lines, the withheld count and the truncation marker."""
    body = list(lines)
    if withheld:
        body.append(_withheld_line(withheld))
    if truncated:
        body.append(EXCERPT_TRUNCATED)
    return "\n".join(body)


def _excerpt_capped(lines, withheld: int) -> str:
    """``lines`` capped at :data:`EXCERPT_LIMIT` bytes, cut between elements.

    Whole lines are kept from the front — an element is never half-rendered —
    with the withheld line and the truncation marker's own bytes reserved, and a
    section heading is never left dangling at the end.
    """
    whole = _excerpt_text(lines, withheld, truncated=False)
    if len(whole.encode("utf-8")) <= EXCERPT_LIMIT:
        return whole

    kept = list(lines)
    while kept and len(_excerpt_text(kept, withheld, True).encode("utf-8")) > EXCERPT_LIMIT:
        kept.pop()
    while kept and kept[-1] in EXCERPT_HEADINGS:
        kept.pop()
    text = _excerpt_text(kept, withheld, True)
    if len(text.encode("utf-8")) > EXCERPT_LIMIT:
        return EXCERPT_TRUNCATED
    return text


def excerpt(graph: Graph, own_paths) -> str:
    """The Architecture Excerpt one Worker's own paths receive.

    The elements whose ``tomsquad.paths`` cover any of ``own_paths`` — matched
    with :func:`covering`, so with :func:`agentctl.gates.matches` — then their
    one-hop relationships in both directions: what depends on those elements
    (``Depends on you:``) and what they depend on (``You depend on:``). Order is
    the graph's, so the text is deterministic.

    A Worker with no paths (the report Stage) gets the system and container
    summary instead. A Worker whose paths no element covers is told so in one
    line. Every free-text field passes through :func:`agentctl.textscan.scan`;
    an item the scan names a payload in is withheld and the excerpt says how
    many. The whole text is capped at :data:`EXCERPT_LIMIT` bytes, cut between
    elements, with a trailing truncation line.

    No model, service or repository is involved: this renders the graph the Architecture
    Snapshot recorded, and it changes nothing outside the text it returns.
    """
    own = tuple(str(path) for path in (own_paths or ()))
    withheld = 0
    lines: list = []

    if not own:
        lines.append(SUMMARY_HEADING)
        for element in graph.elements:
            if element.kind not in EXCERPT_SUMMARY_KINDS:
                continue
            line, flagged = _item_line(element, element.description)
            if flagged:
                withheld += 1
                continue
            lines.append(line)
        if len(lines) == 1:
            lines.append(EXCERPT_NO_SUMMARY)
        return _excerpt_capped(lines, withheld)

    covered_ids: set = set()
    for path in own:
        for element in covering(graph, path):
            covered_ids.add(str(element.id))
    # Graph order, never the order the Worker's paths came in: a set of paths
    # must render the same excerpt whatever order it is written in.
    covered = [element for element in graph.elements
               if str(element.id) in covered_ids]
    if not covered:
        return EXCERPT_NOT_IN_MODEL

    ids = {str(element.id) for element in covered}
    by_id = {str(element.id): element for element in graph.elements}
    depends_on_you: list = []
    you_depend_on: list = []

    lines.append(COVERING_HEADING)
    for element in covered:
        line, flagged = _item_line(element, element.description)
        if flagged:
            withheld += 1
            continue
        lines.append(line)

    for relationship in graph.relationships:
        if str(relationship.destination) in ids:
            other = by_id.get(str(relationship.source))
            if other is not None:
                line, flagged = _item_line(other, relationship.description,
                                           relationship.technology)
                depends_on_you.append((line, flagged))
        if str(relationship.source) in ids:
            other = by_id.get(str(relationship.destination))
            if other is not None:
                line, flagged = _item_line(other, relationship.description,
                                           relationship.technology)
                you_depend_on.append((line, flagged))

    for heading, group in ((DEPENDS_ON_YOU_HEADING, _unique(depends_on_you)),
                           (YOU_DEPEND_ON_HEADING, _unique(you_depend_on))):
        kept: list = []
        for line, flagged in group:
            if flagged:
                withheld += 1
                continue
            kept.append(line)
        if kept:
            lines.append(heading)
            lines.extend(kept)

    return _excerpt_capped(lines, withheld)


def _unique(items) -> list:
    """The same line once, first occurrence first — the graph's own order."""
    found: list = []
    seen: set = set()
    for line, flagged in items:
        if line in seen:
            continue
        seen.add(line)
        found.append((line, flagged))
    return found
