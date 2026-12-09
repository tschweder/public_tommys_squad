"""tests/test_briefing_budget.py — a briefing a small model can hold.

A model served on a small machine has a context window of 8k to 32k tokens.
Three things make such a model usable without a code change, and each is proved
here:

- **the measure.** ``scripts/briefing_budget.py`` says, per role, how many
  tokens the system prompt, the tool schemas and a typical briefing cost —
  in the full and in the compact form.
- **the compact briefing.** An endpoint's ``briefing: compact`` gives the Worker
  only what it must know: the binding rules, its position, the goal and the
  criteria, its paths, the Acceptance Command, the project's guidance and gates,
  and the human's messages — without the repository map, the architecture
  excerpt and the skills, and with the previous attempt's report and the
  messages capped. The loop keeps less of each tool result and ages old ones
  sooner. Without the setting the briefing is byte for byte the one before.
- **the refusal.** A briefing that does not fit the window with room for an
  answer is refused before the first request as a configuration error, naming
  the numbers and what to change — never sent, and never a model's failure.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import attempt, briefing, budget, endpoints  # noqa: E402
from agentctl.agent import loop  # noqa: E402
from agentctl.agent.model import EndpointRefused, Reply  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG = endpoints.load_catalog(REPO / "config" / "providers.yaml")

PLAN = {
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "stages": [
        {"id": 1, "ordinal": 1, "type": "test", "workers": [
            {"id": 11, "ordinal": 1, "profile": "testwriter",
             "paths": ["tests/test_add.py"]}]},
        {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
            {"id": 12, "ordinal": 1, "profile": "implementer-small",
             "paths": ["add.py"]}]},
    ],
}
TASK = {"id": 7, "title": "Add the thing",
        "body": "Implement add().\n\nAcceptance criteria:\n- K1: add(1, 2) == 3\n"}
REPOMAP = "## Repository map\n" + "\n".join(f"pkg/module_{i}.py: def f{i}()" for i in range(400))
ARCHITECTURE = "container shop -> database " * 200
SKILLS = (("pytest-style", 1, "Prefer plain asserts. " * 100),)
FAILURE = "AssertionError: expected 3, got 4\n" * 300
MESSAGES = {"incoming": [{"sender": "the human",
                          "text": "Mind the negative numbers. " * 80}],
            "outbox": False}


def render(**kwargs):
    stage = PLAN["stages"][1]
    return briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0],
                                    repomap=REPOMAP, architecture=ARCHITECTURE,
                                    skills=SKILLS, failure=FAILURE,
                                    messages=MESSAGES, **kwargs)


def local(**over):
    data = {"provider": "local", "model": "small", "locality": "local",
            "base_url": "http://model:8080/v1"}
    data.update(over)
    return endpoints.validate_endpoint("implementer-small", data, providers=CATALOG)


# --- the compact briefing -------------------------------------------------------


def test_the_compact_briefing_keeps_what_the_worker_must_know():
    text = render(compact=True)
    for rule in briefing.BINDING_RULES:
        assert rule in text
    assert "# Task 7 — Add the thing" in text
    assert "K1: add(1, 2) == 3" in text
    assert "- add.py" in text
    assert PLAN["acceptance"] in text
    assert "Mind the negative numbers." in text


def test_the_compact_briefing_leaves_out_the_map_the_architecture_and_the_skills():
    text = render(compact=True)
    assert "module_399" not in text
    assert "container shop" not in text
    assert "Prefer plain asserts." not in text


def test_the_compact_briefing_caps_the_report_and_the_messages():
    text = render(compact=True)
    assert text.count("expected 3, got 4") < FAILURE.count("expected 3, got 4")
    assert len(text) < len(render()) / 3
    assert "chars elided" in text


def test_without_compact_the_briefing_is_unchanged():
    assert render() == render(compact=False)
    assert "module_399" in render()


def test_the_attempt_briefs_compactly_when_the_endpoint_says_so():
    assert attempt.briefing_form(lambda: local(briefing="compact")) is True
    assert attempt.briefing_form(lambda: local()) is False
    assert attempt.briefing_form(None) is False

    def refusing():
        raise EndpointRefused("locality", "no consent")
    # The loop raises the refusal on its first turn; the briefing is full.
    assert attempt.briefing_form(refusing) is False


# --- the loop ---------------------------------------------------------------------


def test_the_compact_loop_keeps_less_of_a_tool_result():
    result = "line\n" * 10_000
    assert len(loop._cap_result(result, compact=True)) < len(loop._cap_result(result))
    assert len(loop._cap_result(result, compact=True)) <= loop.COMPACT_RESULT_CAP + 200


def test_the_compact_loop_ages_sooner_even_where_the_prefix_is_cached():
    assert loop._ages(local(briefing="compact"), loop.COMPACT_AGE_FROM_TURN)
    assert not loop._ages(local(), loop.COMPACT_AGE_FROM_TURN)
    assert not loop._ages(local(), loop.AGE_FROM_TURN)  # the prefix is cached
    deepseek = endpoints.validate_endpoint(
        "implementer-small", {"provider": "deepseek", "model": "m"},
        providers=CATALOG)
    assert loop._ages(deepseek, loop.AGE_FROM_TURN)
    assert not loop._ages(deepseek, loop.AGE_FROM_TURN - 1)


class Client:
    def __init__(self):
        self.sent = []

    def chat(self, messages, tools, *, endpoint=None):
        self.sent.append(messages)
        return Reply(content="done", tool_calls=[], tokens_in=1, tokens_out=1,
                     finish_reason="stop")


class Sandbox:
    def exec(self, command, *, timeout, stdin=None):
        raise AssertionError("no tool runs")


def run(tmp_path, endpoint, text):
    prompt = tmp_path / "sys.md"
    prompt.write_text("You write code.", encoding="utf-8")
    client = Client()
    result = loop.run_worker(
        sandbox=Sandbox(), briefing=text, client=client,
        profile={"name": "implementer-small", "stage": "implementation",
                 "system_prompt": str(prompt), "allowed_tools": ["read_file"],
                 "max_turns": 3, "timeout": 60},
        correlation={"task": 7}, deadline_s=30, endpoint_for=lambda: endpoint)
    return client, result


def test_a_briefing_that_does_not_fit_is_a_configuration_error(tmp_path):
    endpoint = local(context_window=4096, max_output=1024)
    with pytest.raises(EndpointRefused) as refused:
        run(tmp_path, endpoint, "x" * 16_000)
    message = str(refused.value)
    assert refused.value.reason == "context"
    assert "configuration" in message and "briefing" in message
    assert "4096" in message and "1024" in message
    assert "compact" in message


def test_room_for_the_answer_is_counted(tmp_path):
    """A prompt that fits the window alone, and not with the answer's room."""
    endpoint = local(context_window=4096, max_output=2048)
    with pytest.raises(EndpointRefused):
        run(tmp_path, endpoint, "x" * 9_000)


def test_a_briefing_that_fits_is_sent(tmp_path):
    client, result = run(tmp_path, local(context_window=8192, max_output=1024),
                         "x" * 9_000)
    assert len(client.sent) == 1
    assert result.stop_reason == "done"


# --- the measure ------------------------------------------------------------------


def _script():
    spec = importlib.util.spec_from_file_location(
        "briefing_budget", REPO / "scripts" / "briefing_budget.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_measure_names_every_role_in_both_forms():
    rows = _script().measure()
    roles = {row["role"] for row in rows}
    assert {"testwriter", "implementer-small", "reporter", "planner"} <= roles
    for row in rows:
        assert row["prompt"] > 0 and row["tools"] > 0, row
        if row["role"] != "planner":
            assert 0 < row["compact"] < row["full"], row
    planner = next(row for row in rows if row["role"] == "planner")
    assert planner["full"] == budget.profile_floor("planner")


def test_the_measure_prints_a_table(capsys):
    assert _script().main([]) == 0
    out = capsys.readouterr().out
    assert "role" in out and "compact" in out and "planner" in out
