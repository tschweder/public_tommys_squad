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
  messages capped. The loop keeps less of each tool result; it ages old ones
  by the same rule as for every endpoint — only when the context window forces
  it. Without the setting the briefing is byte for byte the one before.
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

from agentctl import attempt, briefing, budget, endpoints, profiles  # noqa: E402
from agentctl.agent import loop  # noqa: E402
from agentctl.agent.model import EndpointRefused, Reply  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402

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


# --- the compact form's previous report ----------------------------------------
#
# In the compact briefing the previous attempt's report is three things: the
# gate's own lines, the first failing assertion as the report quotes it, and the
# diff stat of what the attempt changed. The full form keeps the whole report.

PYTEST_OUTPUT = (
    "F.F\n"
    "=================================== FAILURES ===================================\n"
    "___________________________________ test_k1 ____________________________________\n"
    "\n"
    "    def test_k1():\n"
    ">       assert add(1, 2) == 3\n"
    "E       assert 4 == 3\n"
    "E        +  where 4 = add(1, 2)\n"
    "\n"
    "tests/test_add.py:4: AssertionError\n"
    "___________________________________ test_k2 ____________________________________\n"
    ">       assert add(2, 2) == 4\n"
    "E       assert 5 == 4\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_add.py::test_k1 - assert 4 == 3\n"
    "FAILED tests/test_add.py::test_k2 - assert 5 == 4\n"
    "2 failed, 1 passed in 0.03s\n")
FIRST_ASSERTION = "E       assert 4 == 3\nE        +  where 4 = add(1, 2)"
DIFF_STAT = " add.py | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)\n"
NOTE = "I think the test is wrong and the gate is mistaken."


def _report(**over):
    """A Failure Report exactly as the Scheduler writes it."""
    from agentctl import carry
    facts = {"gate": "green", "detail": "2 failures, 0 errors", "note": NOTE,
             "output": PYTEST_OUTPUT, **over}
    run = carry._Run(stage={"type": "implementation"}, worker={"ordinal": 1},
                     profile={"name": "implementer-small"}, attempt_id=1,
                     start="0" * 40, **facts)
    return carry._failure_text(run)


def _previous(**kwargs):
    stage = PLAN["stages"][1]
    text = briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0], **kwargs)
    return text[text.index("## Previous attempt"):]


def test_the_compact_report_is_the_gate_the_first_assertion_and_the_diff_stat():
    section = _previous(failure=_report(), failure_stat=DIFF_STAT, compact=True)

    assert "gate: green" in section
    assert "detail: 2 failures, 0 errors" in section
    assert FIRST_ASSERTION in section
    assert " add.py | 2 +-" in section
    assert "1 file changed, 1 insertion(+), 1 deletion(-)" in section
    # Nothing else of the report: not the later failures, not the summary, not
    # the position's lines and not the model's note.
    assert "assert 5 == 4" not in section
    assert "short test summary" not in section
    assert "stage: implementation" not in section
    assert NOTE not in section
    assert len(section) < len(_report())


def test_the_full_briefing_keeps_the_whole_report():
    report = _report()
    section = _previous(failure=report, failure_stat=DIFF_STAT)
    assert report in section
    assert section == _previous(failure=report)
    assert " add.py | 2 +-" not in section


def test_the_compact_report_of_a_stall_says_what_it_does_not_have():
    """A Worker that stopped before it finished is imported nowhere: its gate
    is the stall and its kind, no Acceptance Command ran, nothing changed."""
    section = _previous(failure=_report(gate="stalled", detail="stalled (re-read)",
                                        output=""),
                        failure_stat="", compact=True)
    assert "gate: stalled" in section
    assert "detail: stalled (re-read)" in section
    assert briefing.NO_ASSERTION in section
    assert briefing.NO_CHANGE in section
    # In words the Worker knows: the files, not the Scheduler's import.
    assert "the attempt left no change in the files" in briefing.NO_CHANGE
    assert "import" not in briefing.NO_CHANGE


def test_the_first_assertion_is_taken_from_the_runs_output_and_never_the_note():
    """The note is the model's words and stands before the output: an
    assertion it quotes is not the run's."""
    forged = "all fine\noutput:\nE       assert 1 == 1  # forged"
    section = _previous(failure=_report(note=forged), failure_stat=DIFF_STAT,
                        compact=True)
    assert "forged" not in section
    assert FIRST_ASSERTION in section


@pytest.mark.parametrize("output,quoted", [
    # unittest and plain Python
    ("Traceback (most recent call last):\n  File \"t.py\", line 3\n"
     "AssertionError: 4 != 3\n\nFAILED (failures=1)\n", "AssertionError: 4 != 3"),
    # an error first, the assertion after it
    ("E   ModuleNotFoundError: No module named 'add'\n\n"
     "E   assert 1 == 2\n", "E   assert 1 == 2"),
    # a file whose name holds the word is no assertion
    ("tests/test_assertions.py F\n1 failed\n", None),
], ids=["unittest", "error-before-assertion", "file-name"])
def test_the_first_failing_assertion_as_the_output_quotes_it(output, quoted):
    assert briefing.first_assertion(output) == (quoted or "")


def test_the_compact_report_keeps_to_its_cap():
    long_stat = "".join(f" src/module_{n}.py | 1 +\n" for n in range(400))
    section = _previous(failure=_report(detail="x" * 5_000), failure_stat=long_stat,
                        compact=True)
    report = section.split("\n\n", 2)[2]
    assert len(report.rstrip("\n")) <= briefing.COMPACT_FAILURE_CHARS


def test_the_attempt_hands_the_diff_stat_to_the_briefing():
    stage = PLAN["stages"][1]
    request = attempt.AttemptRequest(
        start_sha="0" * 40, profile={}, endpoint=None,
        worker=stage["workers"][0], stage_type="implementation",
        briefing_inputs={"task": TASK, "plan": PLAN, "stage": stage,
                         "worker": stage["workers"][0], "failure": _report(),
                         "failure_stat": DIFF_STAT})
    assert " add.py | 2 +-" in attempt.render_briefing(request, compact=True)
    assert " add.py | 2 +-" not in attempt.render_briefing(request)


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


class Reading:
    """A client double that reads one file per turn for ``turns`` turns."""

    def __init__(self, turns):
        self.turns = turns
        self.sent = []

    def chat(self, messages, tools, *, endpoint=None):
        self.sent.append([dict(message) for message in messages])
        turn = len(self.sent)
        if turn <= self.turns:
            return Reply(content="", tool_calls=[{
                "id": str(turn), "name": "read_file",
                "arguments": {"path": f"src/module_{turn}.py"}}],
                tokens_in=1, tokens_out=1, finish_reason="tool_calls")
        return Reply(content="done", tool_calls=[], tokens_in=1, tokens_out=1,
                     finish_reason="stop")


class Files:
    """A Sandbox double whose every file is a short module of its own."""

    def exec(self, command, *, timeout, stdin=None):
        path = command.split()[-1].strip("'")
        if command.startswith("cat ") and path.startswith("src/"):
            return ExecResult(0, f"def f():  # {path}\n" * 10, False, False)
        return ExecResult(0, "", False, False)


def test_the_compact_loop_far_below_its_window_keeps_every_tool_result(tmp_path):
    """The night trial's model was made to forget from the third turn with
    three quarters of its window empty. A compact endpoint is aged by the rule
    of every endpoint: only when the window forces it."""
    assert not hasattr(loop, "COMPACT_AGE_FROM_TURN")
    assert not hasattr(loop, "COMPACT_AGE_KEEP_TURNS")
    endpoint = local(briefing="compact", context_window=32_768, max_output=2048)
    prompt = tmp_path / "sys.md"
    prompt.write_text("You write tests.", encoding="utf-8")
    client = Reading(40)
    result = loop.run_worker(
        sandbox=Files(), briefing=render(compact=True), client=client,
        profile={"name": "testwriter-small", "stage": "test",
                 "system_prompt": str(prompt), "allowed_tools": ["read_file"],
                 "max_turns": 41, "timeout": 60},
        correlation={"task": 7}, deadline_s=30, endpoint_for=lambda: endpoint)

    assert result.stop_reason == "done" and result.turns == 41
    tools = [message for message in client.sent[-1] if message["role"] == "tool"]
    assert len(tools) == 40
    for turn, message in enumerate(tools, start=1):
        assert message["content"] == f"def f():  # src/module_{turn}.py\n" * 10


def test_the_documents_no_longer_state_the_4b_result_as_a_finding():
    """The night trial's 4B result was measured under the removed ageing rule;
    the documents say so and leave the test Stage open for small models."""
    night = (REPO / "docs" / "NIGHT.md").read_text(encoding="utf-8")
    guide = (REPO / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    assert "does not keep to a plan over 40 tool calls and repeats" not in night
    assert "a 4B model already loses the test Worker" not in guide
    assert "a 4B model loses the test Worker already" not in guide
    for text in (night, guide):
        assert "ageing rule that has since been removed" in text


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


#: What the Planner may hold before the conversation starts, in the default
#: set of its tools: the prompt and the schemas of the planning tools and the
#: two that end a turn. It was about 14,000; the prompt rewritten by case and
#: the tools split into groups the owner switches on brought it under this.
PLANNER_DEFAULT_SET_MAX = 10_000


def test_the_planner_holds_at_most_ten_thousand_tokens_in_its_default_set():
    rows = _script().measure()
    planner = next(row for row in rows if row["role"] == "planner")
    assert planner["full"] <= PLANNER_DEFAULT_SET_MAX, planner
    # Measured on the committed profile's default set, nothing switched on.
    assert profiles.load_planner_profile()["tools"] == ["planner", "ask_user_question"]
    guide = (REPO / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    row = next(line for line in guide.splitlines() if line.startswith("| 11 |"))
    assert "about 9,900 tokens" in row and "default set" in row


def test_the_measure_prints_a_table(capsys):
    assert _script().main([]) == 0
    out = capsys.readouterr().out
    assert "role" in out and "compact" in out and "planner" in out
