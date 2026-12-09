"""tests/test_bench_night.py — what the night trial reports, and how it judges.

The night trial (phase E) runs a few Tasks of a benchmark suite with a small
local model. Its success is not green Tasks: it is that every failure is
told apart — the model's, the infrastructure's or the configuration's —
that every Evidence Package is whole and that `verify` says so. These tests
hold the report's rules with no database, no model and no Docker:

- **A failure is put in one of three places, or called unclear.** The gate
  the Scheduler recorded decides: `config` is the configuration's, `infra`
  (or any infrastructure outcome) the infrastructure's, every gate that
  refused a Worker's work the model's. A failure without a gate is unclear,
  and one unclear failure fails the trial.
- **The model server's own timings** are read from llama.cpp's log, a prompt's
  and an answer's tokens per second apart.
- **The turns** say what the prefix cache served, the largest prompt beside
  the window, and how long a turn and an attempt took.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.bench import night  # noqa: E402

LOG = """\
srv  log_server_r: request: POST /v1/chat/completions 172.18.0.5 200
slot print_timing: id  0 | task 0 | prompt eval time =   94592.22 ms /  5176 tokens (   18.28 ms per token,    54.72 tokens per second)
slot print_timing: id  0 | task 0 |        eval time =    2793.76 ms /    30 tokens (   96.34 ms per token,    10.38 tokens per second)
slot print_timing: id  0 | task 0 |       total time =   97385.98 ms /  5206 tokens
slot print_timing: id  0 | task 36 | prompt eval time =    1843.26 ms /    68 tokens (   27.11 ms per token,    36.89 tokens per second)
slot print_timing: id  0 | task 36 |        eval time =    5260.78 ms /    57 tokens (   93.94 ms per token,    10.64 tokens per second)
"""


def test_a_gate_that_refused_the_workers_work_is_the_models():
    for reason in ("red: the tests passed before the implementation",
                   "green: 2 of 5 tests failed", "paths: src/x.py is not yours",
                   "matrix: test_a did not fail at an assertion"):
        assert night.classify("fail", reason) == "model"


def test_a_refused_endpoint_or_window_is_the_configurations():
    assert night.classify("infra_error", "config: profile implementer-small: the"
                          " context window is 8192") == "configuration"


def test_an_infrastructure_failure_is_the_infrastructures():
    assert night.classify("infra_error", "infra: SandboxError: docker refused") \
        == "infrastructure"
    assert night.classify("infra_error", "ModelError: the endpoint did not answer") \
        == "infrastructure"


def test_a_failure_without_a_gate_is_unclear_and_a_pass_is_none():
    assert night.classify("fail", "") == "unclear"
    assert night.classify("fail", None) == "unclear"
    assert night.classify("pass", None) is None
    assert night.classify("running", None) is None


def test_the_servers_timings_are_read_from_its_log():
    timings = night.model_timings(LOG)

    assert timings["requests"] == 2
    assert timings["prompt_tokens"] == 5244 and timings["output_tokens"] == 87
    assert timings["prompt_per_second"] == round(5244 / 96.43548, 1)
    assert timings["output_per_second"] == round(87 / 8.05454, 1)


def test_a_log_without_timings_says_none():
    assert night.model_timings("")["requests"] == 0
    assert night.model_timings("")["prompt_per_second"] is None


def test_the_turns_say_what_the_cache_served_and_the_largest_prompt():
    responses = [
        {"turn": 1, "tokens_in": 5176, "tokens_out": 30, "duration_ms": 97000},
        {"turn": 2, "tokens_in": 5240, "tokens_out": 57, "duration_ms": 7000,
         "tokens_cached": 5172},
        {"blob_written": True},
    ]

    turns = night.turns(responses, window=32768)

    assert turns["turns"] == 2
    assert turns["tokens_in"] == 10416 and turns["tokens_cached"] == 5172
    assert turns["cache_share"] == round(5172 / 10416, 2)
    assert turns["largest_prompt"] == 5240
    assert turns["largest_prompt_share"] == round(5240 / 32768, 2)
    assert turns["seconds_per_turn"] == 52.0 and turns["longest_turn_s"] == 97.0


def test_the_trial_succeeds_on_clear_failures_and_confirmed_packages():
    doc = night.document(
        tasks=[{"id": 1, "key": "vat-rounding", "state": "reviewing", "pr": "p/1"},
               {"id": 2, "key": "order-quantity", "state": "failed", "pr": "p/2"}],
        attempts=[{"task": 1, "outcome": "pass", "reason": None, "seconds": 60.0},
                  {"task": 2, "outcome": "fail", "reason": "red: passed before",
                   "seconds": 90.0}],
        packages=[{"task": 1, "root": "ab", "verify": 0},
                  {"task": 2, "root": "cd", "verify": 0}],
        turns={"turns": 2}, timings={"requests": 2}, started="s", finished="f")

    assert doc["failures"] == {"model": 1, "infrastructure": 0, "configuration": 0,
                               "unclear": 0}
    assert doc["success"] is True
    assert doc["tasks"][1]["failures"] == ["model"]


def test_an_unclear_failure_or_a_package_verify_does_not_confirm_fails_it():
    base = dict(tasks=[{"id": 1, "key": "k", "state": "failed", "pr": ""}],
                turns={}, timings={}, started="s", finished="f")
    unclear = night.document(
        attempts=[{"task": 1, "outcome": "fail", "reason": "", "seconds": 1.0}],
        packages=[{"task": 1, "root": "ab", "verify": 0}], **base)
    refuted = night.document(
        attempts=[{"task": 1, "outcome": "fail", "reason": "red: x", "seconds": 1.0}],
        packages=[{"task": 1, "root": "ab", "verify": 1}], **base)
    missing = night.document(
        attempts=[{"task": 1, "outcome": "fail", "reason": "red: x", "seconds": 1.0}],
        packages=[], **base)

    assert unclear["success"] is False and "unclear" in unclear["why_not"][0]
    assert refuted["success"] is False and "verify" in refuted["why_not"][0]
    assert missing["success"] is False and "no Evidence Package" in missing["why_not"][0]


def test_the_markdown_names_the_verdict_and_every_number():
    doc = night.document(
        tasks=[{"id": 1, "key": "vat-rounding", "state": "reviewing", "pr": "p/1"}],
        attempts=[{"task": 1, "outcome": "pass", "reason": None, "seconds": 60.0}],
        packages=[{"task": 1, "root": "ab", "verify": 0}],
        turns=night.turns([{"turn": 1, "tokens_in": 100, "tokens_out": 10,
                            "duration_ms": 2000}], window=1000),
        timings=night.model_timings(LOG), started="s", finished="f")

    text = night.markdown(doc)

    assert "Night trial: success" in text
    assert "vat-rounding" in text and "54.4" in text
    assert "prompt" in text and "cache" in text


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bench" / "night.sh"


def _code(text: str) -> str:
    return "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("#"))


def test_the_night_script_stops_and_never_removes():
    """It runs beside other projects on a shared host: it stops what is its own
    and keeps every volume, so the report can still be written and read."""
    code = _code(SCRIPT.read_text(encoding="utf-8"))
    assert "prune" not in code
    assert " down" not in code and " rm " not in code and "volume rm" not in code
    assert "docker stop" in code and " stop" in code


def test_the_soft_deadline_stops_the_work_before_the_report_and_keeps_postgres():
    code = _code(SCRIPT.read_text(encoding="utf-8"))
    soft = code.split("soft)", 1)[1].split(";;", 1)[0]
    assert "stop builder model" in soft and "$(work)" in soft
    assert soft.index("stop builder model") < soft.index("report")
    assert "postgres" not in soft.split("report", 1)[0]


def test_a_sandbox_is_stopped_only_when_it_is_in_the_trials_own_slice():
    code = _code(SCRIPT.read_text(encoding="utf-8"))
    assert "HostConfig.CgroupParent" in code and '"$NIGHT_SLICE"' in code


def test_the_report_finds_the_newest_run_when_none_is_named():
    assert night.newest_run(["bench:20261209-031240:vat-rounding",
                             "bench:20261209-031240:order-quantity",
                             "bench:20261208-185454:csv-import", "other"]) \
        == "20261209-031240"
    assert night.newest_run([]) is None


def test_verify_is_given_the_projects_repository_beside_the_bundle():
    """A package's bundle is thin: it holds the Task's commits and names the
    commit it starts from. Without the repository that commit is missing and
    `commits` is NOT CHECKED — found in the first night trial."""
    argv = night.verify_argv({"package": "/var/lib/tomsquad/evidence/p/1/1",
                              "root": "ab"}, repo="/tmp/shop")

    assert argv[1:] == ["-m", "agentctl.verify", "/var/lib/tomsquad/evidence/p/1/1",
                        "--root", "ab", "--json", "--repo", "/tmp/shop"]
    assert "--repo" not in night.verify_argv({"package": "p", "root": "ab"}, repo=None)


def test_the_script_never_matches_its_own_command_line():
    """Found when the trial was stopped: `pkill -f "scripts.bench"` is a
    pattern whose dot matches the slash of `scripts/bench/night.sh`, so the
    script killed itself before it stopped anything. Every pattern it kills
    by is written so that its own command line cannot match it."""
    code = _code(SCRIPT.read_text(encoding="utf-8"))
    patterns = re.findall(r'pkill -f "([^"]+)"', code)
    assert patterns
    for pattern in patterns:
        for own in ("sh -c scripts/bench/night.sh hard >> /x/backups/night-hard.log",
                    "/bin/sh scripts/bench/night.sh soft",
                    "sh /opt/tommys_squad/localpoc/public_tommys_squad/scripts/bench/night.sh report"):
            assert not re.search(pattern, own), (pattern, own)
        assert re.search(pattern, "docker compose -f /r/compose.json run --rm check"
                                  " python3 -m scripts.bench run --project bench-shop")
