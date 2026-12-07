"""board_mcp.py — the board MCP server: one door over the tool functions.

The Planner reaches the Agent Board through its tools and its own database role,
and this is the door an MCP client comes through: newline-delimited JSON-RPC 2.0
on stdin and stdout, `initialize`, `ping`, `tools/list` and `tools/call`. The
tools themselves are not here — they are ``agentctl/planner_tools.py``'s
functions, and this module only serves them:
``tools/list`` answers :func:`agentctl.planner_tools.definitions` and
``tools/call`` dispatches through :data:`agentctl.planner_tools.TOOLS`, so a
tool has one implementation however many doors reach it. TPH
calls those same functions in-process.

The server has two **profiles**, because the same tools have two doors.
The Planner's profile is the whole board; the External Client's profile — served
over HTTP by ``agentctl/board_http.py`` — holds the reads and no tool that writes
the Queue, because creating, linking and proposing are not granted to the
client's role either. ``handle`` checks a call against the
profile's own list before anything else looks at it, and the connection's role
decides what the tool may then do. The exchange's two tools are in both,
and the profile is what decides the side: ``send_message`` appends under the
door's own author, and takes no argument that could name the other side.

The connection opens lazily on the first ``tools/call``, so ``initialize``,
``ping`` and ``tools/list`` need no database. Stdout carries nothing but
JSON-RPC; logs go to stderr. Any MCP client may run it:
``python3 -m agentctl.board_mcp``.

What this server records is its own traffic — one ``mcp.request`` per request and
one ``mcp.error`` per refused call, under the component ``board_mcp``. What a
tool *did* is the tool's event, under ``planner.tools``: the two are different
facts, and the benchmark counts refusals from the first.
"""

from __future__ import annotations

import json
import sys

from . import config, db, debuglog, planner_tools
from .planner_tools import (ACTOR, PROFILES, PROFILE_TOOLS, TOOL_NAMES, TOOLS,
                            ToolContext, ToolError, _error, _one_line,
                            _tool_result_text, definitions, tool_names)

COMPONENT = "board_mcp"

SERVER_NAME = "tomsquad-board"
SERVER_VERSION = "0"

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

# ``planner_tools`` is imported whole as well as by name: a caller that reads the
# tool layer through the board — ``agentctl/mcp_servers.py`` reads
# ``board_mcp.TOOL_NAMES`` and ``board_mcp.ACTOR`` — finds it here, and nothing else in this module reaches a tool
# directly. ``TOOL_NAMES``, ``PROFILES``, ``PROFILE_TOOLS`` and ``ACTOR`` are the
# tool layer's own definitions, re-exported so the board presents one vocabulary.


# ---------------------------------------------------------------------------
# The testable core


def handle(msg: dict, conn_factory, profile: str = "planner") -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications).

    ``conn_factory()`` returns the connection a ``tools/call`` needs — the
    Planner's when this is the harness's stdio door, the External Client's when
    it is the HTTP one — and it is never called for ``initialize``,
    ``ping`` or ``tools/list``. ``profile`` is the door: the tools a call may
    name are the profile's own, so a tool the client's profile does not hold is
    an unknown tool rather than a refusal it has to understand.
    """
    if not isinstance(msg, dict) or "id" not in msg:
        return None  # a notification — nothing to answer
    mid = msg["id"]
    method = msg.get("method")
    names = tool_names(profile)

    if method == "initialize":
        params = msg.get("params") or {}
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS \
            else DEFAULT_PROTOCOL_VERSION
        debuglog.emit(COMPONENT, "mcp.request", method=method, tool=None,
                      profile=profile)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": version,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "capabilities": {"tools": {}},
        }}

    if method == "ping":
        debuglog.emit(COMPONENT, "mcp.request", method=method, tool=None,
                      profile=profile)
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if method == "tools/list":
        debuglog.emit(COMPONENT, "mcp.request", method=method, tool=None,
                      profile=profile)
        return {"jsonrpc": "2.0", "id": mid,
                "result": {"tools": definitions(profile)}}

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        debuglog.emit(COMPONENT, "mcp.request", method=method, tool=name,
                      profile=profile)

        conn = None
        try:
            if not isinstance(args, dict):
                raise ToolError("`arguments` must be an object")
            if name not in names:
                raise ToolError(
                    f"unknown tool: {name!r} — available: {', '.join(names)}")
            tool = TOOLS[name]
            conn = conn_factory()
            result = tool.fn(args, conn, ctx=ToolContext(ACTOR, profile=profile))
        except Exception as error:  # every failure is a one-line tool error
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            result = _error(_one_line(error))
        if result["isError"]:
            debuglog.emit(COMPONENT, "mcp.error", tool=name, profile=profile,
                          message=_tool_result_text(result))
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    debuglog.emit(COMPONENT, "mcp.error", tool=None,
                  message=f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


# ---------------------------------------------------------------------------
# The transport


def main() -> int:
    """Serve newline-delimited JSON-RPC on stdin until it closes."""
    try:
        debuglog.configure_db(config.db_dsn("planner"))
    except config.ConfigError as error:
        print(f"board_mcp: event sink disabled — {error}", file=sys.stderr)

    connection = None

    def conn_factory():
        nonlocal connection
        if connection is None or connection.closed:
            connection = db.connect("planner")
        return connection

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as error:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": f"parse error: {error}"}}
        else:
            response = handle(msg, conn_factory)
        if response is not None:
            print(json.dumps(response), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
