"""agentctl/structurizr_client.py — Structurizr over HTTP from Python, measured.

A stdio relay existed because
the erased harness's bundled MCP client could not complete its own
era-negotiation handshake against the pinned ``structurizr/mcp`` image over
HTTP (see ``tests/test_architecture_facts.py``'s docstring, "THE
DELETED HARNESS'S MCP TRANSPORTS"): it probes ``server/discover`` first, the
image answers that probe with HTTP 500, and the bundled SDK maps any probe
status ``>= 500`` to a hard failure with no fallback. **That failure was that
SDK's, not Python's.** TPH is this repository's own harness, written in
Python, and never carries that SDK or its ``server/discover`` probe. The relay
was deleted with the harness.

This module is the measurement required
before TPH is allowed to call the service directly: :class:`StructurizrClient`
performs the ordinary MCP handshake — ``initialize``, then ``tools/list`` and
``tools/call`` — with nothing but the standard library, against ``POST /mcp``.
The Docker-tier test in ``tests/test_architecture_facts.py``
runs it against the pinned image on a throwaway network and pins what it
found: the handshake **completes**, on the first protocol version tried, so
TPH may call the service directly — which it does (``agentctl/tph/tools.py``).

:data:`CURRENT_PROTOCOL_VERSION` is tried first — a measured probe completed
``initialize`` with it, and ``agentctl.board_mcp.DEFAULT_PROTOCOL_VERSION``
answers the same value by default. :data:`OLDER_PROTOCOL_VERSION` is tried
only when the first is refused: the oldest version this repository's own
board transport still answers
(``agentctl.board_mcp.SUPPORTED_PROTOCOL_VERSIONS[0]``). Which one the pinned
image actually completed with is recorded in the Docker-tier test's own
docstring.

The exception vocabulary and the endpoint are :mod:`agentctl.architecture`'s
and :mod:`agentctl.config`'s, exactly as ``structurizr_relay.py`` reuses them
rather than restating them — this client needs its own small HTTP transport
for the same reason the relay does: :class:`agentctl.architecture.Client`'s
contract fixes its signature to ``call(tool, arguments)``, one ``tools/call``,
while this module must also send ``initialize`` and ``tools/list``. This
module calls no model, runs no git and writes no file, and every refusal,
timeout and unreachable service is recorded through ``agentctl.debuglog``
with :data:`COMPONENT` — an emit failure never raises into a caller and never
changes what a method returns.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from agentctl import architecture, config, debuglog

COMPONENT = "architecture.client"

#: Tried first: the version the pinned image was measured to complete
#: ``initialize`` with, and ``agentctl.board_mcp.DEFAULT_PROTOCOL_VERSION``
#: answers by default too.
CURRENT_PROTOCOL_VERSION = "2025-06-18"
#: Tried second, only when the first is refused: the oldest version this
#: repository's own board transport still answers
#: (``agentctl.board_mcp.SUPPORTED_PROTOCOL_VERSIONS[0]``).
OLDER_PROTOCOL_VERSION = "2024-11-05"

#: What this client calls itself in ``initialize``'s ``clientInfo`` —
#: informative only; the pinned image was measured not to act on it.
CLIENT_NAME = "tomsquad-tph"
CLIENT_VERSION = "1"


# ---------------------------------------------------------------------------
# Emission (it never changes the outcome)


def _emit(kind: str, **fields) -> None:
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass  # instrumentation never raises into its caller


# ---------------------------------------------------------------------------
# The JSON-RPC envelope (the same tolerance architecture._reply and the
# relay's own _parse give the same service's answers)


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


class StructurizrClient:
    """A stdlib MCP client for the sealed Structurizr service, over HTTP.

    ``url`` is the service's MCP endpoint — normally
    :func:`agentctl.config.architecture_url`. Unlike
    :class:`agentctl.architecture.Client`, which only ever sends ``tools/call``
    because the pinned server was measured to need no ``initialize``
    first, this class completes the ordinary MCP handshake: the first call to
    :meth:`list_tools` or :meth:`call` sends ``initialize`` and caches the
    negotiated :attr:`protocol_version` for every call after it. Completing
    that handshake from Python is the fact this module exists to measure:
    the erased harness's bundled MCP client could not complete it
    over HTTP,
    and this one does.
    """

    def __init__(self, url=None, timeout=None):
        self.base_url = str(url or config.architecture_url()).rstrip("/")
        self.timeout = architecture.TIMEOUT if timeout is None else timeout
        self._id = 1
        #: Set once :meth:`list_tools` or :meth:`call` first completes
        #: ``initialize``; ``None`` until then.
        self.protocol_version = None

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        """One JSON-RPC 2.0 request to the service; its ``result`` object.

        A timeout is :class:`agentctl.architecture.ArchitectureUnavailable`
        ``timeout``, a refused connection ``unreachable``, and a JSON-RPC
        error (or a body that is no JSON-RPC message at all)
        :class:`agentctl.architecture.ArchitectureInvalid` carrying the
        service's own message — the same vocabulary
        :class:`agentctl.architecture.Client` and the relay answer in.
        """
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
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
            body = ""
            try:
                body = error.read().decode("utf-8", "replace")
            except Exception:
                pass
            reply = _reply(body)
            if isinstance(reply, dict) and "error" in reply:
                raise architecture.ArchitectureInvalid(_error_message(reply)) from error
            raise architecture.ArchitectureUnavailable(
                "unreachable",
                f"HTTP {error.code} from the architecture service") from error
        except TimeoutError as error:
            raise architecture.ArchitectureUnavailable("timeout", str(error)) from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise architecture.ArchitectureUnavailable(
                    "timeout", str(error.reason)) from error
            raise architecture.ArchitectureUnavailable(
                "unreachable", str(error.reason)) from error
        except OSError as error:
            raise architecture.ArchitectureUnavailable("unreachable", str(error)) from error

        reply = _reply(raw)
        if not isinstance(reply, dict):
            raise architecture.ArchitectureInvalid(
                "the architecture service answered with no JSON-RPC message")
        if "error" in reply:
            raise architecture.ArchitectureInvalid(_error_message(reply))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def _ensure_initialized(self) -> str:
        """Complete ``initialize`` once; cache and return the negotiated version.

        Tries :data:`CURRENT_PROTOCOL_VERSION` first and
        :data:`OLDER_PROTOCOL_VERSION` second: a refusal
        (:class:`agentctl.architecture.ArchitectureInvalid`, a JSON-RPC error
        naming the version) tries the next one, while an unreachable or timed
        out service (:class:`agentctl.architecture.ArchitectureUnavailable`)
        is never retried with a different version — that failure has nothing
        to do with which version was asked for.
        """
        if self.protocol_version is not None:
            return self.protocol_version
        refusal: architecture.ArchitectureInvalid | None = None
        for version in (CURRENT_PROTOCOL_VERSION, OLDER_PROTOCOL_VERSION):
            try:
                result = self._rpc("initialize", {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
                })
            except architecture.ArchitectureInvalid as error:
                refusal = error
                continue
            negotiated = result.get("protocolVersion")
            self.protocol_version = negotiated if isinstance(negotiated, str) else version
            _emit("architecture.client.initialized",
                  requested=version, protocol_version=self.protocol_version)
            return self.protocol_version
        _emit("architecture.client.handshake_refused", detail=str(refusal) if refusal else "")
        raise refusal

    def list_tools(self) -> list:
        """Complete ``initialize``, then return ``tools/list``'s own tool objects."""
        self._ensure_initialized()
        result = self._rpc("tools/list", {})
        tools = result.get("tools")
        return tools if isinstance(tools, list) else []

    def call(self, name: str, arguments: dict) -> dict:
        """Complete ``initialize``, then return one ``tools/call``'s own ``result``.

        A tool name the service does not know, or a DSL argument it refuses,
        comes back as :class:`agentctl.architecture.ArchitectureInvalid`
        carrying the service's own message, exactly as
        :meth:`agentctl.architecture.Client.call` answers it.
        """
        self._ensure_initialized()
        return self._rpc("tools/call", {"name": name, "arguments": arguments})
