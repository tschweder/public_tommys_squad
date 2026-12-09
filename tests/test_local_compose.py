"""tests/test_local_compose.py — the stack on one machine, with its own model.

``compose.local.yml`` is an overlay over ``docker-compose.yml`` for a single
machine: Forgejo, PostgreSQL, the panel and the builder as they are — the
stack never had nginx, certbot, Basic Auth or a subdomain in it, those are the
server's host — plus an optional model server, ``model``, started only with
``--profile model``. Its shape is asserted here with ``yaml.safe_load``; no
Docker daemon is needed and nothing is started.

The model server publishes nothing: the builder reaches it on the stack's own
network. Its image is named in ``.env`` and must be pinned by digest, its
CPUs and memory are bounded, its model files are mounted read-only, and it
serves tool calls through the model's own chat template (``--jinja``).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
OVERLAY = REPO / "compose.local.yml"
GUIDE = REPO / "docs" / "LOCAL.md"


def overlay() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))


def model() -> dict:
    return overlay()["services"]["model"]


def test_the_model_server_is_optional():
    assert model()["profiles"] == ["model"]


def test_the_model_server_publishes_nothing_and_joins_the_stack():
    assert "ports" not in model()
    assert model()["networks"] == ["tomsquad"]


def test_the_model_image_must_be_named_and_pinned():
    image = model()["image"]
    assert image.startswith("${LLAMA_CPP_IMAGE:?"), image
    assert "digest" in image


def test_the_model_server_is_bounded():
    limits = model()["deploy"]["resources"]["limits"]
    assert limits["cpus"].startswith("${MODEL_CPUS")
    assert limits["memory"].startswith("${MODEL_MEMORY")


def test_the_model_files_are_read_only():
    mounts = model()["volumes"]
    assert any(mount.endswith(":/models:ro") for mount in mounts), mounts


def test_the_server_speaks_tool_calls_with_its_window():
    command = " ".join(model()["command"])
    assert "--jinja" in command
    assert re.search(r"--ctx-size \$\{MODEL_CONTEXT:-\d+\}", command), command
    assert "--host 0.0.0.0" in command  # inside the stack's network only


def test_the_overlay_adds_no_edge_service():
    services = overlay()["services"]
    assert set(services) == {"model"}
    for word in ("nginx", "certbot", "traefik", "caddy"):
        for name, service in services.items():
            assert word not in name and word not in str(service.get("image")), name


def test_the_guide_says_how_without_starting_anything():
    text = GUIDE.read_text(encoding="utf-8")
    assert "docker compose -f docker-compose.yml -f compose.local.yml" in text
    assert "--profile model" in text
    for name in ("LLAMA_CPP_IMAGE", "MODEL_FILE", "MODEL_CONTEXT", "MODEL_CPUS",
                 "MODEL_MEMORY", "locality: local", "briefing: compact",
                 "sandbox.offline", "scripts/wheelhouse.py",
                 "scripts/briefing_budget.py"):
        assert name in text, name


def test_the_models_thinking_is_a_setting_and_left_on_by_default():
    """A reasoning model on a CPU spends minutes thinking before each tool
    call. `MODEL_REASONING_BUDGET=0` turns that off; unset, the server's own
    default (-1, unrestricted) stands."""
    command = [str(part) for part in model()["command"]]
    at = command.index("--reasoning-budget")
    assert command[at + 1] == "${MODEL_REASONING_BUDGET:--1}"
