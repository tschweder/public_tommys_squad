# Reaching the board from outside this deployment

The board is the queue of Tasks that tommy's squad works from (see `CONTEXT.md`
at the repository root for the terms). The Planner reaches it through a set of
tool functions served as an MCP server. The `board-mcp` service is a second door
to the same functions: a reduced set of them, served over one HTTP endpoint to
**any MCP client**, so a model outside this deployment can read the board. This page is the reach — what
publishing it exposes, what protects it, and how you set and rotate the one
credential. Read it before you publish it, not after.

## What is served

One `POST` endpoint at `/mcp` speaking JSON-RPC 2.0, on the `board-mcp` service.
It serves the **External Client's tool profile and nothing else**: the board's
reads — `board_status`, `get_task`, `list_projects`, `architecture`, `lessons`,
`skill_suggestions` — and the two tools of the message exchange with the
Planner, `board_messages` and `send_message`. Appending a message is the only
thing it can write, and a message starts nothing: the Planner reads it inside a
session a human started. Creating, linking, releasing, requeueing, cancelling
and updating a Task do not exist for it at either layer: the profile does not
list them, and its database role (`tomsquad_client`) is not granted them, so a
call that got past the profile would still be refused by PostgreSQL.

The Planner's own access is separate and unchanged: it uses the full tool set
with the Planner's database role, and does not go through this service.

## What publishing it exposes

**Target Project source.** Everything the read tools answer with is what the
queue holds, and the queue holds the board's own text: **Task titles and
bodies**, the failure reasons, the architecture snapshots, the lessons, the
skill queues and the messages exchanged. A model on the network you publish it to can read all of it.

**This stack terminates no TLS.** The endpoint is ordinary HTTP. There is no
certificate, no redirect to one and nothing to configure: the network you
publish it on decides who can read the bytes on the wire, and the token below is
the only credential in front of them. Publish it on a network you would trust
with the board's contents, or put a TLS-terminating proxy you control in front
of it.

## The default: nothing new is reachable

`BOARD_MCP_PUBLISH` defaults to the host's **loopback**, so a fresh
`docker compose up -d` publishes the service on `127.0.0.1` only and nothing
outside the host can reach it. That one value **is** the reach — it is the
address Compose publishes, and there is no second knob. Inside its container the
service listens on all interfaces, exactly as the panel does, because a
container's loopback is unreachable from the host.

| knob | default | what it does |
|---|---|---|
| `BOARD_MCP_PUBLISH` | `127.0.0.1` | the host address the endpoint is published on |
| `BOARD_MCP_PORT` | `8091` | the port, on the host and in the container |
| `BOARD_MCP_TOKEN` | *(empty)* | the one credential; **empty or a placeholder counts as unset and the service refuses to start** |

To expose it on every host interface, set the address to `0.0.0.0` and restart
the service:

```bash
docker compose up -d board-mcp
```

## The credential

The client sends **one request header**:

```
X-Board-Token: <the value of BOARD_MCP_TOKEN>
```

A value in the query string is **not** a credential and is refused: a credential
in a URL ends up in logs, in history and in someone's clipboard. A request
without the header, or with the wrong value, is answered `401` with an empty
body — which is the shape a client reads as an authorization refusal rather than
a protocol error.

The token never reaches an event: the service does not write it anywhere, and
the debug sink's own redaction is the second line of that defence.

### Setting it

Put a value in `.env` — a long random string, and one this deployment uses for
nothing else:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

then set `BOARD_MCP_TOKEN` to it, `BOARD_MCP_PUBLISH` to the address you have
decided to expose, and restart the service:

```bash
docker compose up -d board-mcp
```

`.env` is never committed. The example file ships the knob with an empty value
on purpose, so a copied template cannot start with a guessable token.

### Rotating it

1. Generate a new value and put it in `.env`.
2. `docker compose up -d board-mcp` — the service restarts with the new token.
3. Give the new value to the client, in its own `X-Board-Token` header.
4. The old value stops working the moment the service restarts; there is no
   second token and no grace period, so a client that has not been updated
   simply gets `401`.

Rotate it whenever the value may have been read by someone who should not have
it — a screen share, a shell history, a chat message. Treat it like the panel's
password and Forgejo's admin password: a deployment value, not a document.

## Checking that it is off

With the defaults, nothing is published beyond the host:

```bash
docker compose port board-mcp 8091
```

prints the host address the port is published on — `127.0.0.1` unless you
changed `BOARD_MCP_PUBLISH`. `docker compose ps board-mcp` shows the published
port in the same way. If either names an address you did not choose, something
other than this deployment set it.
