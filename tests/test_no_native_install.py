"""tests/test_no_native_install.py — no native install path.

The native install path, the CUDA model containers, llama-swap and the
claude-code harness are deleted, with no replacement and no shim: the
stack starts on a machine without a GPU. The
label-based harness registry is deleted outright, so the claude-code harness is gone
with it.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

REPO = Path(__file__).resolve().parent.parent

DELETED = [
    "entrypoint.sh",
    "start.sh",
    "scripts/forgejo.sh",
    "scripts/forgejo.md",
    "scripts/llama-swap.sh",
    "llama-swap",
    "config/llama-swap.yaml",
    "agentctl/harnesses",
    "tests/test_claude_code_harness.py",
    "tests/test_llama_swap.py",
]

FORBIDDEN_COMPOSE_TEXT = ("nvidia", "llama-swap", "8081")


def test_no_deleted_path_exists():
    for path in DELETED:
        assert not (REPO / path).exists(), f"{path} should be deleted"


def test_compose_has_no_model_services():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    for name in ("model-7b", "model-1.5b", "llama-swap"):
        assert name not in services
    text = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    for needle in FORBIDDEN_COMPOSE_TEXT:
        assert needle not in text


def test_the_harness_registry_is_gone_with_the_label_based_engine():
    """No harness module is selectable, and ``tests/test_no_old_engine.py`` keeps it that way."""
    assert not (REPO / "agentctl" / "harnesses").exists()
    offenders = [path.name for path in (REPO / "agentctl").rglob("*")
                 if "harness" in path.name.lower()]
    assert offenders == []


def test_readme_tells_the_reader_to_compose_up():
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert "docker compose up -d" in text
    assert "previous deployment shape" not in text