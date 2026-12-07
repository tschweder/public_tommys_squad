# debug: exempt — a declarative registry of the MCP servers the Planner has; it
# decides nothing, reads nothing, writes nothing and emits nothing.

"""agentctl/mcp_servers.py — the MCP servers the Planner has.

A declarative registry: what each server is, how it is reached, what it
may do, and — for the sealed ``structurizr`` service — the measured pin,
its flags, the six tools the running image lists, and the
pre-screen that bounds the text it parses.

**The panel reads this to describe the seam; it never becomes a client of it.**
``tomsquad-arch`` is internal and is shared only with ``builder`` and ``tph``
(TPH dispatches its own Structurizr tools through the
same sealed service; ``tests/
test_architecture_service.py`` enforces the network's own membership), and the
endpoint below is
:func:`agentctl.config.architecture_url` — the one place an address may live —
so this module holds no address of its own and opens no connection.

Three values here are a measurement written down for the panel: the image,
the flags and the six tool names. ``tests/test_mcp_view.py`` binds each of them
to ``tests/test_architecture_facts.py``, which is the authority on the pin, so
the description and the measurement cannot drift apart silently.
The board server's tools are not written down at all: they are
:data:`agentctl.board_mcp.TOOL_NAMES`, imported, and the ones that write are
every one of them that :data:`BOARD_READS` does not name.
"""

from __future__ import annotations

from . import architecture, board_mcp, config

#: How each server is reached. The board server runs as a command and speaks
#: JSON-RPC 2.0 on its stdio; the Structurizr service is reached over its
#: own HTTP endpoint.
BOARD_COMMAND = "python3 -m agentctl.board_mcp"
STRUCTURIZR_TRANSPORT = "streamable-http"
STRUCTURIZR_CLIENT = "agentctl.structurizr_client.StructurizrClient"

#: The board tools that only read. Every other name in
#: :data:`agentctl.board_mcp.TOOL_NAMES` is described as a tool that writes —
#: it creates, changes or withdraws a parked Task, links two Tasks, files a
#: proposal or appends a Board Message — so the list of writers is derived and
#: a tool nobody has classified is never described as one that cannot write.
#: ``tests/test_mcp_view.py`` reads the tool functions themselves and fails
#: when this tuple and the code disagree. ``read_file`` and
#: ``probe_acceptance`` are reads: each files one request row that only the
#: builder answers, and changes no Task, link, proposal or message.
BOARD_READS = ("preview_task", "board_status", "skill_suggestions",
               "architecture", "code_graph", "lessons", "list_projects",
               "get_task", "project_outline", "read_file", "probe_acceptance",
               "board_messages")

#: The measured pin, its flags, and the six tools the pinned image listed, in the
#: order ``tools/list`` returned them. Bound to the authority by a test.
STRUCTURIZR_IMAGE = ("structurizr/mcp@sha256:"
                     "fc4ef98b7da925d62b08c71a90eb995a527fae30e2c04b39e3041f253c135539")
STRUCTURIZR_FLAGS = ("-dsl", "-mermaid", "-plantuml")
STRUCTURIZR_TOOLS = ("inspect", "parse", "validate", "export-mermaid",
                     "export-c4plantuml", "export-plantuml")

#: What the surface says about the seal. Every value is asserted against
#: ``docker-compose.yml`` by ``tests/test_mcp_view.py``: a claim about the
#: deployment that the deployment does not hold is worse than no claim.
SEAL = {"network": "tomsquad-arch", "internal": True,
        "reachable_by": ("builder", "tph"), "published_ports": False,
        "volumes": False, "credentials": False, "read_only": True}

BOARD_NOTE = (
    "The board's own tools: the Planner's whole vocabulary for the Queue. TPH, "
    "the Planner's harness, calls them in-process, and the command above "
    "serves the same tools on stdio to any other MCP client; either way they "
    "run with the Planner's role, which bounds what the tools can do whatever "
    "they say. A tool that writes creates, changes or withdraws a parked Task, "
    "links two Tasks, files a proposal or sends a Board Message; none "
    "releases, approves or merges. `read_file` and `probe_acceptance` count as "
    "reads: each asks the builder for one answer and changes nothing on the "
    "board. Two of the reads are the two models of a project, and they are "
    "not the same thing: `architecture` reads the model a person wrote, and "
    "`code_graph` reads the graph computed from the code; neither creates "
    "anything.")

STRUCTURIZR_NOTE = (
    "The sealed parser, reached over its own HTTP endpoint by TPH's own client: "
    "the handshake was measured to complete from Python. The service "
    "publishes no port, joins no other network and holds no credential, and the "
    "panel never reaches it.")


def board_writes() -> list[str]:
    """The board tools that write, in the board's own order: every tool
    :data:`BOARD_READS` does not name."""
    return [name for name in board_mcp.TOOL_NAMES if name not in BOARD_READS]


def board() -> dict:
    """The board MCP server, described from its own module."""
    return {"name": "board", "title": "Board", "transport": "stdio",
            "command": BOARD_COMMAND, "connects_as": board_mcp.ACTOR,
            "tools": list(board_mcp.TOOL_NAMES),
            "writes": board_writes(),
            "endpoint": None, "image": None, "flags": [],
            "refused_directives": [], "limits": {}, "seal": {}, "note": BOARD_NOTE}


def structurizr() -> dict:
    """The sealed Structurizr MCP server: the pin, the tools, the pre-screen.

    The endpoint is :func:`agentctl.config.architecture_url` at call time, so a
    deployment that overrides ``STRUCTURIZR_URL`` is described as it really is.
    """
    return {"name": "structurizr", "title": "Structurizr",
            "transport": STRUCTURIZR_TRANSPORT,
            "command": STRUCTURIZR_CLIENT, "connects_as": None,
            "tools": list(STRUCTURIZR_TOOLS),
            "writes": [],
            "endpoint": config.architecture_url(),
            "image": STRUCTURIZR_IMAGE,
            "flags": list(STRUCTURIZR_FLAGS),
            "refused_directives": list(architecture.REFUSED_DIRECTIVES),
            "limits": {"dsl_bytes": architecture.DSL_LIMIT,
                       "depth": architecture.MAX_DEPTH,
                       "timeout_s": architecture.TIMEOUT},
            "seal": dict(SEAL), "note": STRUCTURIZR_NOTE}


def servers() -> list[dict]:
    """Both servers, in the order the panel shows them."""
    return [board(), structurizr()]
