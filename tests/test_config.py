"""tests/test_config.py — one .env plus one file per project.

Covers the Configuration and Projects contracts: placeholders count as
unset, require() names the variable, each database role sources its user
and password as documented, model/engine/forgejo settings resolve from the
environment, secrets never leak into the templates, and project files are
validated.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import projects  # noqa: E402
from agentctl import config  # noqa: E402
from agentctl.config import (  # noqa: E402
    ConfigError,
    db_dsn,
    engine,
    forgejo,
    is_placeholder,
    require,
    secret_values,
    worker_model,
)

ENV_EXAMPLE_KEYS = [
    "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
    "BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD",
    "FORGEJO_ROOT_URL", "FORGEJO_DOMAIN", "FORGEJO_PUBLISH",
    "FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD", "FORGEJO_ADMIN_EMAIL",
    "FORGEJO_BOT_USER",
    "WORKER_BASE_URL", "WORKER_MODEL_ID", "WORKER_API_KEY",
    "PLANNER_BASE_URL", "PLANNER_MODEL_ID", "PLANNER_API_KEY",
    "PANEL_PUBLISH", "PANEL_PORT", "PANEL_PASSWORD",
    "RETRY_MAX_ATTEMPTS", "LEASE_SECONDS", "MAX_RECLAIMS",
    "AGENTCTL_DEBUG",
]

VALID_PROJECT = """\
slug: example
owner: tommy
repo: target-repo
default_branch: main
concurrency_limit: 2
"""


def write_project_file(tmp_path, text, name="proj.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# --- placeholders ------------------------------------------------------------


def test_is_placeholder():
    assert is_placeholder("") is True
    assert is_placeholder("  CHANGE-ME ") is True
    assert is_placeholder(None) is True
    assert is_placeholder("a-real-value") is False


def test_require_raises_for_unset_and_names_the_variable(monkeypatch):
    monkeypatch.delenv("C05_TEST_VAR", raising=False)
    with pytest.raises(ConfigError) as excinfo:
        require("C05_TEST_VAR")
    assert "C05_TEST_VAR" in str(excinfo.value)


def test_require_raises_for_placeholder_and_names_the_variable(monkeypatch):
    monkeypatch.setenv("C05_TEST_VAR", "change-me")
    with pytest.raises(ConfigError) as excinfo:
        require("C05_TEST_VAR")
    assert "C05_TEST_VAR" in str(excinfo.value)


def test_require_returns_the_value(monkeypatch):
    monkeypatch.setenv("C05_TEST_VAR", "real-value")
    assert require("C05_TEST_VAR") == "real-value"


# --- db_dsn ------------------------------------------------------------------


def test_db_dsn_owner_uses_postgres_user_and_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_USER", "tom")
    monkeypatch.setenv("POSTGRES_PASSWORD", "pw-owner")
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    assert "tom:pw-owner@postgres:5432/tomsquad" in db_dsn("owner")


def test_db_dsn_roles_source_their_own_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "pw-builder")
    monkeypatch.setenv("PANEL_DB_PASSWORD", "pw-panel")
    monkeypatch.setenv("PLANNER_DB_PASSWORD", "pw-planner")
    assert "tomsquad_builder:pw-builder@postgres:5432/tomsquad" in db_dsn("builder")
    assert "tomsquad_panel:pw-panel@postgres:5432/tomsquad" in db_dsn("panel")
    assert "tomsquad_planner:pw-planner@postgres:5432/tomsquad" in db_dsn("planner")


def test_db_dsn_honours_postgres_host(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    monkeypatch.setenv("POSTGRES_HOST", "db1")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "pw")
    assert "@db1:5432/" in db_dsn("builder")


def test_db_dsn_names_the_missing_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    monkeypatch.delenv("BUILDER_DB_PASSWORD", raising=False)
    with pytest.raises(ConfigError) as excinfo:
        db_dsn("builder")
    assert "BUILDER_DB_PASSWORD" in str(excinfo.value)


# --- worker_model / engine / forgejo -----------------------------------------


def test_worker_model_without_api_key(monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "http://llama-swap:8081/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "qwen2.5-coder:7b")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    settings = worker_model()
    assert settings.base_url == "http://llama-swap:8081/v1"
    assert settings.model_id == "qwen2.5-coder:7b"
    assert settings.api_key is None


def test_worker_model_with_api_key(monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "http://llama-swap:8081/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "qwen2.5-coder:7b")
    monkeypatch.setenv("WORKER_API_KEY", "sk-key")
    assert worker_model().api_key == "sk-key"


def test_worker_model_placeholder_api_key_counts_as_none(monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "http://llama-swap:8081/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "qwen2.5-coder:7b")
    monkeypatch.setenv("WORKER_API_KEY", "  change-me ")
    assert worker_model().api_key is None


def test_worker_model_requires_base_url_and_names_it(monkeypatch):
    monkeypatch.delenv("WORKER_BASE_URL", raising=False)
    monkeypatch.delenv("WORKER_MODEL_ID", raising=False)
    with pytest.raises(ConfigError) as excinfo:
        worker_model()
    assert "WORKER_BASE_URL" in str(excinfo.value)


def test_engine_defaults(monkeypatch):
    for name in ("RETRY_MAX_ATTEMPTS", "LEASE_SECONDS", "MAX_RECLAIMS"):
        monkeypatch.delenv(name, raising=False)
    settings = engine()
    assert settings.retry_max_attempts == 2
    assert settings.infra_retry_max == 3
    assert settings.lease_seconds == 120
    assert settings.max_reclaims == 3


def test_engine_overrides(monkeypatch):
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LEASE_SECONDS", "300")
    monkeypatch.setenv("MAX_RECLAIMS", "7")
    settings = engine()
    assert settings.retry_max_attempts == 5
    assert settings.lease_seconds == 300
    assert settings.max_reclaims == 7


def test_forgejo_settings(monkeypatch):
    monkeypatch.setenv("FORGEJO_ROOT_URL", "http://127.0.0.1:3000/")
    monkeypatch.setenv("FORGEJO_ADMIN_USER", "tommy")
    monkeypatch.setenv("FORGEJO_BOT_USER", "tomsquad-bot")
    settings = forgejo()
    assert settings.internal_url == "http://forgejo:3000"
    assert settings.root_url == "http://127.0.0.1:3000/"
    assert settings.admin_user == "tommy"
    assert settings.bot_user == "tomsquad-bot"
    assert settings.bot_token_path == "/run/tomsquad/secrets/forgejo-bot-token"


# --- secret_values -----------------------------------------------------------


def test_secret_values_collects_passwords_keys_and_token_file(monkeypatch, tmp_path):
    monkeypatch.setenv("PANEL_PASSWORD", "panel-secret")
    monkeypatch.setenv("WORKER_API_KEY", "worker-key")
    monkeypatch.setenv("FORGEJO_ROOT_URL", "http://127.0.0.1:3000/")
    token_file = tmp_path / "forgejo-bot-token"
    token_file.write_text("bot-token-content", encoding="utf-8")
    monkeypatch.setattr(config, "BOT_TOKEN_PATH", str(token_file))
    secrets = secret_values()
    assert "panel-secret" in secrets
    assert "worker-key" in secrets
    assert "bot-token-content" in secrets
    assert "http://127.0.0.1:3000/" not in secrets


def test_secret_values_skips_empty_values(monkeypatch, tmp_path):
    monkeypatch.setenv("PANEL_PASSWORD", "")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    missing = tmp_path / "absent-token"
    monkeypatch.setattr(config, "BOT_TOKEN_PATH", str(missing))
    assert "" not in secret_values()


# --- the committed templates --------------------------------------------------


def test_env_example_contains_every_key_with_secrets_empty():
    repo = Path(__file__).resolve().parent.parent
    text = (repo / ".env.example").read_text(encoding="utf-8")
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value
    for key in ENV_EXAMPLE_KEYS:
        assert key in values, f".env.example is missing {key}"
    for key in values:
        if key.endswith("_PASSWORD") or key.endswith("_API_KEY") or key == "FORGEJO_ADMIN_USER":
            assert values[key] == "", f"{key} must be empty in .env.example, got {values[key]!r}"


def test_no_http_in_profiles():
    repo = Path(__file__).resolve().parent.parent
    for path in sorted((repo / "profiles").glob("*.yaml")):
        assert "http://" not in path.read_text(encoding="utf-8"), f"{path.name} hardcodes a host"


# --- projects -----------------------------------------------------------------


def test_load_project_returns_exactly_the_declared_keys(tmp_path):
    path = write_project_file(tmp_path, VALID_PROJECT)
    project = projects.load_project(path)
    assert set(project) == set(projects.PROJECT_KEYS)
    assert project["slug"] == "example"
    assert project["owner"] == "tommy"
    assert project["repo"] == "target-repo"
    assert project["default_branch"] == "main"
    assert project["concurrency_limit"] == 2
    assert project["worker_image"] is None
    assert project["protected_paths"] == []


def test_load_project_rejects_a_missing_key(tmp_path):
    path = write_project_file(tmp_path, "slug: example\nconcurrency_limit: 1\n")
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(path)
    assert "owner" in str(excinfo.value)


def test_load_project_rejects_concurrency_limit_zero(tmp_path):
    path = write_project_file(tmp_path, VALID_PROJECT.replace("concurrency_limit: 2", "concurrency_limit: 0"))
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(path)
    assert "concurrency_limit" in str(excinfo.value)


def test_load_project_rejects_a_placeholder_owner(tmp_path):
    path = write_project_file(tmp_path, VALID_PROJECT.replace("owner: tommy", "owner: change-me"))
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(path)
    assert "owner" in str(excinfo.value)


def test_load_project_rejects_an_invalid_slug(tmp_path):
    path = write_project_file(tmp_path, VALID_PROJECT.replace("slug: example", "slug: Bad_Slug"))
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(path)
    assert "slug" in str(excinfo.value)


def test_load_all_skips_templates_and_sorts_by_name(tmp_path):
    write_project_file(tmp_path, VALID_PROJECT.replace("slug: example", "slug: bravo"), name="_example.yaml")
    write_project_file(tmp_path, VALID_PROJECT.replace("slug: example", "slug: charlie"), name="c.yaml")
    write_project_file(tmp_path, VALID_PROJECT.replace("slug: example", "slug: alpha"), name="a.yaml")
    loaded = projects.load_all(tmp_path)
    assert [p["slug"] for p in loaded] == ["alpha", "charlie"]  # sorted by file name: a.yaml, c.yaml


def test_load_all_rejects_a_duplicate_slug(tmp_path):
    write_project_file(tmp_path, VALID_PROJECT, name="a.yaml")
    write_project_file(tmp_path, VALID_PROJECT, name="b.yaml")
    with pytest.raises(ValueError) as excinfo:
        projects.load_all(tmp_path)
    assert "example" in str(excinfo.value)


def test_protected_paths_merges_without_duplicates():
    project = {"protected_paths": ["Makefile", "custom/**"]}
    merged = projects.protected_paths(project)
    assert merged[0] == projects.DEFAULT_PROTECTED_PATHS[0]
    assert "Makefile" in merged
    assert merged.count("Makefile") == 1
    assert "custom/**" in merged
    assert len(merged) == len(projects.DEFAULT_PROTECTED_PATHS) + 1