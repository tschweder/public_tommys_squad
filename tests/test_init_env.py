"""tests/test_init_env.py — the first .env, made by ``scripts/init_env.py``.

The script turns ``.env.example`` into a deployment's ``.env``: it makes every
secret, asks only for the model, and leaves empty what is empty on purpose.
Its rules are proved here without Docker and without a terminal:

- **Every value the compose file requires is set** after one non-interactive
  run, and every comment of the template is still there.
- **An existing file is never replaced.** Without ``--force`` the run refuses;
  with it, only empty or placeholder values are filled — a set database
  password stays, because the ``postgres`` volume keeps the old one.
- **The file is private** (mode 0600), and the summary names keys, never values.
- **Every empty key of the template has a class**, so a key added later is
  either classified or fails here.
"""

from __future__ import annotations

import importlib.util
import os
import re
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("init_env", ROOT / "scripts" / "init_env.py")
init_env = importlib.util.module_from_spec(spec)
sys.modules["init_env"] = init_env
spec.loader.exec_module(init_env)

from agentctl.config import is_placeholder  # noqa: E402

EXAMPLE = ROOT / ".env.example"
MODEL = ["--set", "WORKER_BASE_URL=https://your-model-endpoint/v1",
         "--set", "WORKER_MODEL_ID=your-model"]
ASKED_FROM_ENV = [*init_env.REQUIRED, *init_env.OPTIONAL, *init_env.DEFAULTS]


@pytest.fixture(autouse=True)
def _no_values_from_the_shell(monkeypatch):
    for key in ASKED_FROM_ENV:
        monkeypatch.delenv(key, raising=False)


def make(target: Path, *extra: str, interactive=False, ask=None, out=None) -> int:
    args = init_env._arguments([str(target), "--non-interactive", *extra])
    kwargs = {"ask": ask} if ask else {}
    if out is not None:
        kwargs["out"] = out
    return init_env.run(args, interactive, **kwargs)


def required_by_compose() -> set[str]:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    return set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*):\?", text)) - {"PWD"}


def test_one_non_interactive_run_sets_every_value_the_compose_file_requires(tmp_path):
    target = tmp_path / "deploy" / ".env"
    assert make(target, *MODEL) == 0
    values = init_env.parse(target.read_text(encoding="utf-8"))
    unset = sorted(key for key in required_by_compose() if is_placeholder(values.get(key)))
    assert unset == []
    for key in init_env.GENERATED:
        assert len(values[key]) >= 32, key
    assert len({values[key] for key in init_env.GENERATED}) == len(init_env.GENERATED)
    assert values["POSTGRES_USER"] == "tomsquad"
    assert values["FORGEJO_ADMIN_USER"] == "owner"
    assert values["FORGEJO_ADMIN_EMAIL"] == "owner@example.invalid"


def test_what_is_empty_on_purpose_stays_empty(tmp_path):
    target = tmp_path / ".env"
    make(target, *MODEL)
    values = init_env.parse(target.read_text(encoding="utf-8"))
    for key in init_env.LEFT_EMPTY:
        assert values[key] == "", key
    for key in ("WORKER_API_KEY", "PLANNER_BASE_URL", "PLANNER_MODEL_ID",
                "PLANNER_API_KEY", "PANEL_PUBLIC_URL"):
        assert values[key] == "", key


def test_every_comment_and_every_preset_value_of_the_template_is_kept(tmp_path):
    target = tmp_path / ".env"
    make(target, *MODEL)
    written = target.read_text(encoding="utf-8").splitlines()
    template = EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert len(written) == len(template)
    for mine, theirs in zip(written, template):
        match = init_env.LINE.match(theirs)
        if not match or match.group(2):    # a comment, a blank line or a preset value
            assert mine == theirs


def test_the_file_is_private(tmp_path):
    target = tmp_path / ".env"
    os.umask(0o022)
    make(target, *MODEL)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_an_existing_file_is_refused_without_force(tmp_path):
    target = tmp_path / ".env"
    target.write_text("POSTGRES_PASSWORD=\n", encoding="utf-8")
    with pytest.raises(init_env.Refused):
        make(target, *MODEL)
    assert target.read_text(encoding="utf-8") == "POSTGRES_PASSWORD=\n"


def test_main_says_refused_with_exit_code_1(tmp_path, capsys):
    target = tmp_path / ".env"
    target.write_text("X=1\n", encoding="utf-8")
    assert init_env.main([str(target), "--non-interactive", *MODEL]) == 1
    assert "--force" in capsys.readouterr().err


def test_force_fills_only_what_is_empty_and_keeps_every_set_value(tmp_path):
    target = tmp_path / ".env"
    make(target, *MODEL)
    first = init_env.parse(target.read_text(encoding="utf-8"))
    text = target.read_text(encoding="utf-8")
    text = text.replace(f"PANEL_PASSWORD={first['PANEL_PASSWORD']}", "PANEL_PASSWORD=")
    text = text.replace(f"BOARD_MCP_TOKEN={first['BOARD_MCP_TOKEN']}", "BOARD_MCP_TOKEN=change-me")
    text = text.replace("WORKER_MODEL_ID=your-model", "WORKER_MODEL_ID=my-own-model")
    text = "# my own note\n" + text
    target.write_text(text, encoding="utf-8")
    os.chmod(target, 0o644)

    assert make(target, "--force", "--set", "WORKER_MODEL_ID=ignored-model") == 0
    second = init_env.parse(target.read_text(encoding="utf-8"))
    for key in init_env.GENERATED:
        if key not in ("PANEL_PASSWORD", "BOARD_MCP_TOKEN"):
            assert second[key] == first[key], f"{key} was replaced"
    assert second["PANEL_PASSWORD"] and second["PANEL_PASSWORD"] != first["PANEL_PASSWORD"]
    assert not is_placeholder(second["BOARD_MCP_TOKEN"])
    assert second["WORKER_MODEL_ID"] == "my-own-model"
    assert target.read_text(encoding="utf-8").startswith("# my own note\n")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_force_appends_the_keys_an_older_file_lacks(tmp_path):
    target = tmp_path / ".env"
    target.write_text("POSTGRES_USER=old\nPOSTGRES_PASSWORD=old-password-kept\n", encoding="utf-8")
    assert make(target, "--force", *MODEL) == 0
    values = init_env.parse(target.read_text(encoding="utf-8"))
    assert values["POSTGRES_PASSWORD"] == "old-password-kept"
    assert values["POSTGRES_USER"] == "old"
    assert values["POSTGRES_DB"] == "tomsquad"           # the template's own value
    assert not is_placeholder(values["SEARXNG_SECRET"])
    unset = sorted(key for key in required_by_compose() if is_placeholder(values.get(key)))
    assert unset == []


def test_a_missing_model_is_an_error_that_writes_nothing(tmp_path, capsys):
    target = tmp_path / ".env"
    assert init_env.main([str(target), "--non-interactive"]) == 2
    assert not target.exists()
    assert "WORKER_BASE_URL" in capsys.readouterr().err


def test_the_model_can_come_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "https://your-model-endpoint/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "from-the-environment")
    target = tmp_path / ".env"
    assert make(target) == 0
    assert init_env.parse(target.read_text(encoding="utf-8"))["WORKER_MODEL_ID"] == "from-the-environment"


def test_a_name_forgejo_reserves_is_refused(tmp_path):
    with pytest.raises(init_env.Invalid):
        make(tmp_path / ".env", *MODEL, "--set", "FORGEJO_ADMIN_USER=admin")
    assert not (tmp_path / ".env").exists()


def test_a_value_compose_would_read_differently_is_refused(tmp_path):
    with pytest.raises(init_env.Invalid):
        make(tmp_path / ".env", *MODEL, "--set", "WORKER_API_KEY=abc def")


def test_the_summary_names_keys_and_never_a_value(tmp_path, capsys):
    target = tmp_path / ".env"
    assert init_env.main([str(target), "--non-interactive", *MODEL]) == 0
    out = capsys.readouterr().out
    values = init_env.parse(target.read_text(encoding="utf-8"))
    for key in init_env.GENERATED:
        assert key in out
        assert values[key] not in out
    assert "POSTGRES_HOST" in out and "EVIDENCE_SIGNING_KEY" in out
    assert "PANEL_PASSWORD" in out and str(target) in out


def test_interactive_asks_only_for_the_model_the_names_and_the_optional_values(tmp_path):
    asked = []
    answers = {"WORKER_BASE_URL": "https://your-model-endpoint/v1",
               "WORKER_MODEL_ID": "your-model", "FORGEJO_ADMIN_USER": "thomas"}

    def ask(key, text):
        asked.append(key)
        return answers.get(key, "")

    target = tmp_path / ".env"
    assert make(target, interactive=True, ask=ask) == 0
    assert set(asked) == set(init_env.DEFAULTS) | set(init_env.REQUIRED) | set(init_env.OPTIONAL)
    values = init_env.parse(target.read_text(encoding="utf-8"))
    assert values["FORGEJO_ADMIN_USER"] == "thomas"
    assert values["FORGEJO_ADMIN_EMAIL"] == "thomas@example.invalid"


def test_interactive_asks_again_after_an_empty_required_answer(tmp_path):
    answers = iter(["", "https://your-model-endpoint/v1"])

    def ask(key, text):
        if key == "WORKER_BASE_URL":
            return next(answers)
        return "your-model" if key == "WORKER_MODEL_ID" else ""

    assert make(tmp_path / ".env", interactive=True, ask=ask) == 0


def test_every_empty_key_of_the_template_has_exactly_one_class():
    values = init_env.parse(EXAMPLE.read_text(encoding="utf-8"))
    for key, value in values.items():
        if value == "":
            homes = [name for name, keys in init_env.CLASSES.items() if key in keys]
            assert len(homes) == 1, f"{key} is in {homes or 'no class'}"
    for keys in init_env.CLASSES.values():
        assert keys <= set(values), f"{sorted(keys - set(values))} not in .env.example"


def test_the_default_target_is_the_deployment_folder_beside_the_checkout():
    assert init_env.DEFAULT_TARGET == ROOT.parent / "tommys_squad.deploy" / ".env"
