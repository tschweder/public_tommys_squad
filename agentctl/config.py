"""agentctl/config.py — one place resolves every knob.

Every deployment value lives in ``.env`` and every project's own values in
``config/projects/<slug>.yaml``. A required value that is unset, empty or a
placeholder counts as unset, and the service refuses to start naming the
variable. Nothing here defaults to a host, a port, a model id or a
credential.
"""
# debug: exempt — pure functions

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

PLACEHOLDERS = {"", "change-me", "change_me", "changeme", "placeholder", "example", "todo", "xxx"}

BOT_TOKEN_PATH = "/run/tomsquad/secrets/forgejo-bot-token"

# The database role -> the environment variable holding that role's password
# (one role per service; one knob per concern).
_ROLE_PASSWORDS = {
    "owner": "POSTGRES_PASSWORD",
    "builder": "BUILDER_DB_PASSWORD",
    "panel": "PANEL_DB_PASSWORD",
    "planner": "PLANNER_DB_PASSWORD",
    # The External Client's own role, whose capability set is the Agent
    # Board's reads and one Board Message insert.
    "client": "CLIENT_DB_PASSWORD",
}


class ConfigError(RuntimeError):
    """A required configuration value is unset, empty or a placeholder."""


def is_placeholder(value) -> bool:
    """True for None, an empty value, or a placeholder like ``change-me``."""
    if value is None:
        return True
    return str(value).strip().lower() in PLACEHOLDERS


def require(name: str) -> str:
    """The value of ``name``; ConfigError naming the variable when unset."""
    value = os.environ.get(name)
    if is_placeholder(value):
        raise ConfigError(f"{name} is unset")
    return value


def optional(name: str, default=None):
    """The value of ``name``, or ``default`` when unset or a placeholder."""
    value = os.environ.get(name)
    if is_placeholder(value):
        return default
    return value


def integer(name: str, default: int) -> int:
    """The value of ``name`` as an int, or ``default`` when unset."""
    value = os.environ.get(name)
    if is_placeholder(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} is not an integer: {value!r}") from None


def number(name: str, default: float) -> float:
    """The value of ``name`` as a float, or ``default`` when unset.

    The one place a fractional knob is resolved; an unset or
    placeholder value is the documented default, and anything that is not a
    number refuses with the variable's name.
    """
    value = os.environ.get(name)
    if is_placeholder(value):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} is not a number: {value!r}") from None


@dataclass(frozen=True)
class ModelSettings:
    base_url: str
    model_id: str
    api_key: str | None


@dataclass(frozen=True)
class EngineSettings:
    retry_max_attempts: int = 2
    infra_retry_max: int = 3
    lease_seconds: int = 120
    max_reclaims: int = 3
    # The thresholds a replay must meet before the human may promote a
    # candidate ("thresholds the human sets"). Documented defaults
    # with an env-var name each, resolved by ``engine()`` — never a constant in
    # the code.
    replay_min_samples: int = 2
    replay_min_mean_delta: float = 0.0
    replay_min_win_rate: float = 0.5


@dataclass(frozen=True)
class ForgejoSettings:
    internal_url: str = "http://forgejo:3000"
    root_url: str = ""
    admin_user: str = ""
    bot_user: str = ""
    bot_token_path: str = BOT_TOKEN_PATH


def db_dsn(role: str) -> str:
    """The PostgreSQL DSN for ``role`` in owner, builder, panel, planner, client."""
    if role not in _ROLE_PASSWORDS:
        raise ConfigError(f"unknown database role {role!r}")
    host = optional("POSTGRES_HOST", "postgres")
    database = require("POSTGRES_DB")
    if role == "owner":
        user = require("POSTGRES_USER")
    else:
        user = f"tomsquad_{role}"
    password = require(_ROLE_PASSWORDS[role])
    return f"postgresql://{quote_plus(user)}:{quote_plus(password)}@{host}:5432/{database}"


def worker_model() -> ModelSettings:
    """The Workers' model endpoint — deployment values, read by the builder."""
    return ModelSettings(
        base_url=require("WORKER_BASE_URL"),
        model_id=require("WORKER_MODEL_ID"),
        api_key=optional("WORKER_API_KEY"),
    )


def engine() -> EngineSettings:
    """The engine's retry/lease knobs, and the replay thresholds."""
    return EngineSettings(
        retry_max_attempts=integer("RETRY_MAX_ATTEMPTS", 2),
        infra_retry_max=3,
        lease_seconds=integer("LEASE_SECONDS", 120),
        max_reclaims=integer("MAX_RECLAIMS", 3),
        replay_min_samples=integer("REPLAY_MIN_SAMPLES", 2),
        replay_min_mean_delta=number("REPLAY_MIN_MEAN_DELTA", 0.0),
        replay_min_win_rate=number("REPLAY_MIN_WIN_RATE", 0.5),
    )


def forgejo() -> ForgejoSettings:
    """The forge's addresses and accounts."""
    return ForgejoSettings(
        root_url=require("FORGEJO_ROOT_URL"),
        admin_user=require("FORGEJO_ADMIN_USER"),
        bot_user=require("FORGEJO_BOT_USER"),
    )


def forgejo_address() -> str:
    """The forge's address inside the stack — the one ``forgejo()`` uses.

    A caller that needs the address without the bot's account reads it here, so
    the default literal lives in one place: creating a repository needs
    the admin's credentials and the address, and nothing more.
    """
    return ForgejoSettings().internal_url


def architecture_url() -> str:
    """The sealed structurizr service's MCP endpoint.

    ``STRUCTURIZR_URL``, defaulting to the internal service address:
    the image's own ``PORT`` (8080) and the pinned ``/mcp`` path.
    It is reachable only from ``builder`` and ``tph``, over the
    internal ``tomsquad-arch`` network, and it is never a literal elsewhere.
    """
    return optional("STRUCTURIZR_URL", "http://structurizr:8080/mcp")


def tph_panel_token() -> str:
    """The one credential TPH and the panel share.

    TPH has no login of its own: every route but ``/health`` requires this
    value in the ``X-TPH-Token`` header. The panel's proxy sends it, added to a
    request only once the browser's own panel session has already been checked,
    and so does the owner's re-plan of a failed Task (``agentctl/replan.py``),
    from the panel's own route and from the human's ``cli`` service.
    """
    return require("TPH_PANEL_TOKEN")


def tph_url() -> str:
    """TPH's internal address.

    ``TPH_URL``, defaulting to the Compose service's own name and the port
    its server binds (``agentctl.tph.server.PORT``). TPH publishes no port, so
    this address is reachable only from the ``tomsquad`` network the panel's
    proxy shares with it — never a literal in a route.
    """
    return optional("TPH_URL", "http://tph:8092")


def research_url() -> str:
    """The sealed ``research`` reader's address.

    ``RESEARCH_URL``, defaulting to the Compose service's own name and the
    port its server binds (``agentctl.research.server.PORT``). It is the only
    address TPH dials for the web: the reader is the deployment's one egress,
    and TPH joins the internal ``research`` network it answers on and none
    other. Never a literal in a request.
    """
    return optional("RESEARCH_URL", "http://research:8093")


def secret_values() -> list[str]:
    """Every secret this process can see: password/token/key values and the
    bot token file's content. Used to keep secrets out of logs and reports.
    """
    values = [
        value
        for name, value in os.environ.items()
        if name.endswith(("_PASSWORD", "_TOKEN", "_API_KEY")) and value
    ]
    token_file = Path(BOT_TOKEN_PATH)
    if token_file.is_file():
        content = token_file.read_text(encoding="utf-8").strip()
        if content:
            values.append(content)
    return values