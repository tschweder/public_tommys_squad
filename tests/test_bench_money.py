"""tests/test_bench_money.py — the money guard of a paid benchmark step.

The acceptance run of 2026-12-14 overran its cap because the sum was not
checked during the run. The guard is therefore part of the harness and not of
anybody's memory, and it is proved here with a fake usage source — no
provider is asked and nothing is spent — that

- **a paid step has a recorded go and a cap per provider** before it starts,
  written into the run's directory, and that nothing that can spend is done
  without an open step;
- **the provider's own usage figure is read** before the step, before every
  action that can spend, after every Task and after the step, and every
  reading is kept;
- **at the cap the step is stopped**: the guard says so, refuses every
  further action that can spend, and keeps count of what it refused;
- **a figure that cannot be read stops spending too**: the guard never
  assumes that nothing was spent;
- **a provider that answers that the account is empty halts the step**, with
  the provider's own words, and `resume` stays the way back.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.bench import actions, money  # noqa: E402


class Usage:
    """A provider's own usage figure, as a test sets it."""

    def __init__(self, **figures):
        self.figures = {name: Decimal(str(value)) for name, value in figures.items()}
        self.reads: list[str] = []
        self.broken = ""
        self.empty = ""

    def resolve(self, spec: str):
        def read() -> Decimal:
            self.reads.append(spec)
            if self.broken:
                raise money.Refused(self.broken)
            if self.empty:
                raise money.AccountEmpty(self.empty, self.figures[spec])
            return self.figures[spec]
        return read


def a_guard(tmp_path, usage, clock=lambda: 1000.0) -> money.Guard:
    return money.Guard(tmp_path / "money.json", tmp_path / "usage.jsonl",
                       resolve=usage.resolve, clock=clock)


def opened(tmp_path, usage, caps=None, **options) -> money.Guard:
    guard = a_guard(tmp_path, usage)
    guard.open_step("checkpoint-1", by="Thomas", at="2026-12-17T09:00:00Z",
                    caps=caps or {"openrouter": Decimal("8")},
                    sources={"openrouter": ["key"]}, **options)
    return guard


def test_a_step_records_the_go_it_runs_under_and_its_cap_before_it_starts(tmp_path):
    usage = Usage(key="1.25")
    guard = opened(tmp_path, usage, note="checkpoint 1, all-cheap")
    step, = json.loads((tmp_path / "money.json").read_text())["steps"]
    assert step["name"] == "checkpoint-1"
    assert step["go"] == {"by": "Thomas", "at": "2026-12-17T09:00:00Z",
                          "note": "checkpoint 1, all-cheap"}
    assert step["caps"] == {"openrouter": "8"}
    assert step["sources"] == {"openrouter": ["key"]}
    assert step["before"] == {"openrouter": "1.25"}, "read before the step"
    assert step["closed_at"] is None and step["stopped"] is None
    assert guard.step()["name"] == "checkpoint-1"


@pytest.mark.parametrize("change, said", [
    ({"by": ""}, "who gave the go"),
    ({"at": ""}, "when the go was given"),
    ({"caps": {}}, "a cap"),
    ({"caps": {"openrouter": Decimal("0")}}, "above 0"),
    ({"caps": {"openrouter": Decimal("8"), "anthropic": Decimal("5")}},
     "no usage source for anthropic"),
    ({"sources": {"openrouter": ["key"], "anthropic": ["key"]}},
     "no cap for anthropic"),
])
def test_a_step_without_a_go_a_cap_or_a_source_is_not_opened(tmp_path, change, said):
    options = {"by": "Thomas", "at": "2026-12-17T09:00:00Z",
               "caps": {"openrouter": Decimal("8")}, "sources": {"openrouter": ["key"]}}
    options.update(change)
    guard = a_guard(tmp_path, Usage(key="0"))
    with pytest.raises(money.Refused, match=said):
        guard.open_step("s", **options)
    assert guard.step() is None and not (tmp_path / "money.json").exists()


def test_one_step_at_a_time(tmp_path):
    guard = opened(tmp_path, Usage(key="0"))
    with pytest.raises(money.Refused, match="checkpoint-1 is open"):
        guard.open_step("again", by="Thomas", at="2026-12-17T10:00:00Z",
                        caps={"openrouter": Decimal("1")}, sources={"openrouter": ["key"]})


def test_nothing_that_can_spend_is_done_without_an_open_step(tmp_path):
    guard = a_guard(tmp_path, Usage(key="0"))
    for kind in actions.SPENDING:
        with pytest.raises(money.Refused, match="no paid step is open"):
            guard.allow(kind)
    for kind in ("cancel-plan", "cancel", "stop", "commit", "seed", "halt"):
        guard.allow(kind)       # ending work and the owner's own files cost nothing


def test_the_figure_is_read_before_every_action_that_can_spend_and_kept(tmp_path):
    usage = Usage(key="1.00")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("3.50")
    guard.allow("go", project="zins", wave=1)
    status = guard.check("after-task", project="zins", wave=1, task=12)
    assert status["spent"] == {"openrouter": Decimal("2.50")} and not status["stopped"]
    assert len(usage.reads) == 3, "before the step, before the action, after the Task"
    lines = [json.loads(line) for line in
             (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [line["when"] for line in lines] == ["before-step", "before-action",
                                               "after-task"]
    assert lines[-1] == {"at": "1970-01-01T00:16:40Z", "step": "checkpoint-1",
                         "when": "after-task", "provider": "openrouter",
                         "usage": "3.50", "spent": "2.50", "cap": "8",
                         "project": "zins", "wave": 1, "task": 12}


def test_at_the_cap_the_step_is_stopped_and_spending_is_refused_from_then_on(tmp_path):
    usage = Usage(key="1.00")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("9.00")          # 8.00 spent of a cap of 8
    status = guard.check("after-task", task=12)
    assert status["stopped"] and "cap of 8 USD for openrouter" in status["reason"]
    with pytest.raises(money.CapReached, match="cap of 8 USD for openrouter"):
        guard.allow("merge")
    with pytest.raises(money.CapReached):
        guard.allow("order")
    guard.allow("cancel-plan")
    step, = guard.summary()
    assert step["stopped"]["provider"] == "openrouter"
    assert step["stopped"]["spent"] == "8.00" and step["stopped"]["when"] == "after-task"
    assert [entry["kind"] for entry in step["refused"]] == ["merge", "order"]
    # The figure falling back does not reopen a stopped step: a new go does.
    usage.figures["key"] = Decimal("1.00")
    with pytest.raises(money.CapReached):
        guard.allow("go")


def test_the_action_that_would_start_at_the_cap_is_the_one_refused(tmp_path):
    usage = Usage(key="0")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("8.01")
    with pytest.raises(money.CapReached):
        guard.allow("go")
    assert guard.summary()[0]["stopped"]["when"] == "before-action"


def test_each_provider_has_its_own_cap_and_the_first_one_reached_stops_the_step(
        tmp_path):
    usage = Usage(key="0", queue="0", sessions="0")
    guard = a_guard(tmp_path, usage)
    guard.open_step("full-run", by="Thomas", at="2026-12-20T08:00:00Z",
                    caps={"openrouter": Decimal("35"), "anthropic": Decimal("45")},
                    sources={"openrouter": ["key"], "anthropic": ["queue", "sessions"]},
                    allowances={"openrouter": Decimal("0"), "anthropic": Decimal("0")})
    usage.figures.update(key=Decimal("3"), queue=Decimal("40"), sessions=Decimal("4.99"))
    assert not guard.check("after-task")["stopped"]
    usage.figures["sessions"] = Decimal("5")        # the two sources of one provider add up
    status = guard.check("after-task")
    assert status["stopped"] and "anthropic" in status["reason"]
    assert status["spent"] == {"openrouter": Decimal("3"), "anthropic": Decimal("45")}


def test_a_step_stops_when_what_is_spent_and_the_allowance_reach_the_cap(tmp_path):
    """The provider's figure is read after the spending, and a Planner turn
    or an attempt may be in flight when it reaches the cap: the step keeps
    an allowance for that, and stops when the two together reach the cap."""
    usage = Usage(key="1.00")
    guard = opened(tmp_path, usage)
    step = guard.step()
    assert step["allowances"] == {"openrouter": "1.20"}
    assert step["allowance_set"] == {"openrouter": "default: 15 % of the cap"}
    usage.figures["key"] = Decimal("7.79")          # 6.79 spent, 7.99 with the allowance
    assert not guard.check("after-task")["stopped"]
    usage.figures["key"] = Decimal("7.80")          # 6.80 spent, 8.00 with the allowance
    status = guard.check("after-task", task=12)
    assert status["stopped"]
    assert "cap of 8 USD for openrouter" in status["reason"]
    assert "6.80 USD spent" in status["reason"]
    assert "allowance of 1.20 USD" in status["reason"]
    stopped = guard.summary()[0]["stopped"]
    assert (stopped["spent"], stopped["allowance"]) == ("6.80", "1.20")
    with pytest.raises(money.CapReached):
        guard.allow("go")


#: The largest rises of the provider's figure between two consecutive readings
#: in the record of the first paid checkpoint, on a cap of 8 USD: the provider
#: posts its figure in lumps.
CHECKPOINT_RISES = ("0.9079", "0.575", "0.4477")


@pytest.mark.parametrize("rise", CHECKPOINT_RISES)
def test_the_default_allowance_holds_each_rise_the_first_checkpoint_recorded(
        tmp_path, rise):
    """A last reading just under the stop line, then the next one a whole
    recorded lump higher: the step stops there, and still under its cap."""
    usage = Usage(key="0")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("6.7999")
    assert not guard.check("interval")["stopped"]
    usage.figures["key"] += Decimal(rise)
    status = guard.check("interval")
    assert status["stopped"]
    assert status["spent"]["openrouter"] <= Decimal("8")
    assert Decimal(rise) / Decimal("8") < money.DEFAULT_ALLOWANCE_SHARE


def test_an_allowance_given_at_the_go_is_recorded_as_given(tmp_path):
    guard = opened(tmp_path, Usage(key="0"),
                   allowances={"openrouter": Decimal("1.5")})
    step = guard.step()
    assert step["allowances"] == {"openrouter": "1.5"}
    assert step["allowance_set"] == {"openrouter": "given at the go"}


@pytest.mark.parametrize("allowances, said", [
    ({"openrouter": Decimal("-1")}, "0 or more"),
    ({"openrouter": Decimal("8")}, "below the cap"),
    ({"anthropic": Decimal("1")}, "no cap for anthropic"),
])
def test_an_allowance_that_leaves_no_room_or_names_no_cap_is_refused(
        tmp_path, allowances, said):
    guard = a_guard(tmp_path, Usage(key="0"))
    with pytest.raises(money.Refused, match=said):
        guard.open_step("s", by="Thomas", at="2026-12-17T09:00:00Z",
                        caps={"openrouter": Decimal("8")},
                        sources={"openrouter": ["key"]}, allowances=allowances)
    assert guard.step() is None


def test_a_step_written_before_allowances_existed_is_read_with_none(tmp_path):
    usage = Usage(key="0")
    guard = opened(tmp_path, usage)
    doc = json.loads((tmp_path / "money.json").read_text())
    for name in ("allowances", "allowance_set"):
        doc["steps"][0].pop(name)
    (tmp_path / "money.json").write_text(json.dumps(doc))
    usage.figures["key"] = Decimal("7.99")
    assert not guard.check("after-task")["stopped"]
    usage.figures["key"] = Decimal("8")
    assert guard.check("after-task")["stopped"]


def test_a_figure_that_cannot_be_read_refuses_spending_and_is_written_down(tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    usage.broken = "the usage endpoint answered HTTP 503"
    with pytest.raises(money.Refused, match="HTTP 503"):
        guard.allow("go")
    lines = (tmp_path / "usage.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["error"] == "the usage endpoint answered HTTP 503"
    assert guard.summary()[0]["stopped"] is None, "blind is not the same as at the cap"
    usage.broken = ""
    guard.allow("go")


def test_a_step_that_cannot_be_read_at_its_start_is_not_opened(tmp_path):
    usage = Usage(key="1")
    usage.broken = "no key in the environment"
    guard = a_guard(tmp_path, usage)
    with pytest.raises(money.Refused, match="no key"):
        guard.open_step("s", by="Thomas", at="2026-12-17T09:00:00Z",
                        caps={"openrouter": Decimal("8")}, sources={"openrouter": ["key"]})
    assert guard.step() is None


def test_closing_a_step_reads_the_figure_once_more_and_the_next_needs_a_new_go(tmp_path):
    usage = Usage(key="1.00")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("5.00")
    closed = guard.close_step()
    assert closed["after"] == {"openrouter": "5.00"} and closed["spent"] == {
        "openrouter": "4.00"}
    assert guard.step() is None
    with pytest.raises(money.Refused, match="no paid step is open"):
        guard.allow("go")
    guard.open_step("checkpoint-2", by="Thomas", at="2026-12-19T09:00:00Z",
                    caps={"openrouter": Decimal("8")}, sources={"openrouter": ["key"]})
    assert [step["name"] for step in guard.summary()] == ["checkpoint-1", "checkpoint-2"]
    assert guard.summary()[1]["before"] == {"openrouter": "5.00"}


def test_a_stopped_step_can_be_closed_and_stays_recorded_as_stopped(tmp_path):
    usage = Usage(key="0")
    guard = opened(tmp_path, usage)
    usage.figures["key"] = Decimal("8")
    guard.check("after-task")
    assert guard.close_step()["stopped"]["provider"] == "openrouter"


def test_what_one_plan_cost_is_the_difference_of_its_first_and_last_reading(tmp_path):
    usage = Usage(key="1.00")
    guard = opened(tmp_path, usage)
    for figure, where in (("1.10", {"project": "zins", "wave": 1}),
                          ("1.90", {"project": "zins", "wave": 1}),
                          ("2.00", {"project": "abgleich", "wave": 1}),
                          ("2.75", {"project": "abgleich", "wave": 1})):
        usage.figures["key"] = Decimal(figure)
        guard.check("after-task", **where)
    readings = money.readings(tmp_path / "usage.jsonl")
    assert money.plan_delta(readings, "zins", 1) == {"openrouter": Decimal("0.80")}
    assert money.plan_delta(readings, "abgleich", 1) == {"openrouter": Decimal("0.75")}
    assert money.plan_delta(readings, "termine", 1) == {}


# --- the usage sources ------------------------------------------------------------------


def test_a_source_is_named_by_a_word_and_never_holds_a_key():
    assert money.parse_source("openrouter-key:OPENROUTER_API_KEY") == {
        "kind": "openrouter-key", "env": "OPENROUTER_API_KEY", "file": ""}
    assert money.parse_source("openrouter-key:OPENROUTER_API_KEY@/srv/providers.env") == {
        "kind": "openrouter-key", "env": "OPENROUTER_API_KEY",
        "file": "/srv/providers.env"}
    assert money.parse_source("queue") == {"kind": "queue", "models": []}
    assert money.parse_source("queue:model-a,model-b") == {
        "kind": "queue", "models": ["model-a", "model-b"]}
    assert money.parse_source("claude-code") == {"kind": "claude-code"}
    for bad in ("", "wallet", "openrouter-key", "openrouter-key:lowercase",
                "openrouter-key:sk-or-v1-0123456789abcdef"):
        with pytest.raises(money.Refused, match="usage source"):
            money.parse_source(bad)


def test_the_openrouter_figure_is_the_keys_own_usage_and_the_key_is_read_at_run_time(
        tmp_path):
    asked = []

    def fetch(url, headers):
        asked.append((url, headers))
        return {"data": {"usage": 4.2517, "limit_remaining": 45.0}}

    env_file = tmp_path / "providers.env"
    env_file.write_text("ANTHROPIC_API_KEY=a\nOPENROUTER_API_KEY=k-from-file\n")
    read = money.openrouter_key("OPENROUTER_API_KEY", str(env_file), fetch=fetch,
                                environ={}, base="https://provider.example/api/v1")
    assert read() == Decimal("4.2517")
    assert asked == [("https://provider.example/api/v1/key",
                      {"Authorization": "Bearer k-from-file"})]
    # The process environment wins over the file, and neither is kept.
    read = money.openrouter_key("OPENROUTER_API_KEY", str(env_file), fetch=fetch,
                                environ={"OPENROUTER_API_KEY": "k-from-env"},
                                base="https://provider.example/api/v1")
    read()
    assert asked[-1][1] == {"Authorization": "Bearer k-from-env"}


def test_a_missing_key_or_a_strange_answer_is_a_refusal_without_the_key(tmp_path):
    read = money.openrouter_key("OPENROUTER_API_KEY", "", fetch=lambda *a: {},
                                environ={}, base="https://provider.example/api/v1")
    with pytest.raises(money.Refused, match="OPENROUTER_API_KEY is not set"):
        read()
    read = money.openrouter_key("OPENROUTER_API_KEY", "",
                                fetch=lambda *a: {"data": {"usage": "a lot"}},
                                environ={"OPENROUTER_API_KEY": "k-secret"},
                                base="https://provider.example/api/v1")
    with pytest.raises(money.Refused) as refused:
        read()
    assert "k-secret" not in str(refused.value) and "usage" in str(refused.value)


def test_the_openrouter_address_comes_from_the_provider_catalog():
    assert money.catalog_base("openrouter").startswith("https://")
    with pytest.raises(money.Refused, match="provider catalog"):
        money.catalog_base("no-such-provider")


def test_the_queue_figure_is_the_recorded_tokens_priced_and_an_unpriced_model_refuses():
    def priced(models):
        assert models == ["model-a"]
        return {"usd": Decimal("2.5"), "unpriced": []}

    assert money.queue_priced(["model-a"], spent=priced)() == Decimal("2.5")
    blind = money.queue_priced([], spent=lambda models: {
        "usd": Decimal("1"), "unpriced": ["model-x"]})
    with pytest.raises(money.Refused, match="model-x"):
        blind()


def test_the_claude_code_figure_is_what_each_session_reported_for_itself(tmp_path):
    results = tmp_path / "claude-code"
    results.mkdir()
    (results / "zins-w1.json").write_text(json.dumps({"reported_usd": 1.07}))
    (results / "zins-w2.json").write_text(json.dumps({"reported_usd": 0.58}))
    assert money.claude_code_reported(results)() == Decimal("1.65")
    (results / "abgleich-w1.json").write_text(json.dumps({"reported_usd": None}))
    with pytest.raises(money.Refused, match="abgleich-w1.json"):
        money.claude_code_reported(results)()
    assert money.claude_code_reported(tmp_path / "none")() == Decimal("0")


# --- a halt for a figure that cannot be read -------------------------------------------------


def test_a_halted_step_refuses_spending_until_it_is_resumed_on_a_readable_figure(
        tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    halted = guard.halt("the usage endpoint answered HTTP 503")
    assert halted["halted"]["reason"] == "the usage endpoint answered HTTP 503"
    guard.paused(["bd-zins", "bd-termine"])
    # Even with the figure readable again nothing spends before the resume.
    with pytest.raises(money.Halted, match="HTTP 503.*`resume`"):
        guard.allow("go")
    guard.allow("cancel-plan")
    assert guard.summary()[0]["stopped"] is None
    assert [entry["kind"] for entry in guard.summary()[0]["refused"]] == ["go"]
    resumed = guard.resume()
    assert resumed == {"step": "checkpoint-1", "paused": ["bd-termine", "bd-zins"]}
    step, = guard.summary()
    assert step["halted"] is None and step["paused"] == []
    assert step["halts"][0]["reason"].endswith("HTTP 503") and step["halts"][0]["resumed_at"]
    guard.allow("go")


def test_a_step_is_not_resumed_while_the_figure_is_still_unreadable_or_at_the_cap(
        tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    with pytest.raises(money.Refused, match="not halted"):
        guard.resume()
    guard.halt("unreadable")
    usage.broken = "the usage endpoint answered HTTP 503"
    with pytest.raises(money.Refused, match="HTTP 503"):
        guard.resume()
    assert guard.summary()[0]["halted"] is not None
    usage.broken = ""
    usage.figures["key"] = Decimal("9")
    with pytest.raises(money.CapReached, match="cap of 8 USD"):
        guard.resume()
    step, = guard.summary()
    assert step["stopped"]["when"] == "resume", "a new go is needed, not a resume"


def test_a_halted_step_can_be_closed_even_when_its_figure_cannot_be_read(tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    usage.broken = "the usage endpoint answered HTTP 503"
    with pytest.raises(money.Refused, match="HTTP 503"):
        guard.close_step()          # a step that is not halted closes on a reading
    assert guard.step() is not None
    guard.halt("the usage endpoint answered HTTP 503")
    closed = guard.close_step()
    assert closed["closed_at"] and closed["after"] is None and closed["spent"] is None
    assert closed["unread"] == "the usage endpoint answered HTTP 503"
    assert guard.step() is None
    # The next step starts on a figure that reads, or not at all.
    with pytest.raises(money.Refused, match="HTTP 503"):
        guard.open_step("next", by="Thomas", at="2026-12-18T09:00:00Z",
                        caps={"openrouter": Decimal("8")},
                        sources={"openrouter": ["key"]})


def test_halting_needs_an_open_step(tmp_path):
    with pytest.raises(money.Refused, match="no paid step is open"):
        a_guard(tmp_path, Usage(key="0")).halt("x")


# --- a halt when a provider answers that the account is empty ----------------------------------
#
# In the mixed run of 2026-12-17 the Anthropic account ran empty at a
# queue-priced 19.15 USD of a cap of 55, and the harness went on starting work
# that could not succeed. The answers below are the providers' own: Anthropic's
# as that run recorded them; OpenRouter's key route with the figures the two
# benchmark runs on OpenRouter of 2026-12-20 read from it; and OpenRouter's error
# statuses with the words of its public error reference
# (openrouter.ai/docs/api-reference/errors, read on 2026-12-22) — each passed
# through the product's own handling of an endpoint's answer, so that the words
# are the ones the queue holds.

#: Anthropic's answer in that run, word for word except for the request ids,
#: which are replaced by invented ones of the same length: the failure of a
#: Worker's attempt (`zins`, Task 256) and the error that ended a Planner turn
#: (`termine`, session event 49), as the run's owner agents quoted them.
ANTHROPIC_TASK = ("infra: EndpointError: HTTP 400: 400 Your credit balance is too low"
                  " to access the Anthropic API. Please go to Plans & Billing to upgrade"
                  " or purchase credits. (request_id: req_011CexampleTaskAnswer001, path:"
                  " /v1/messages, type: invalid_request_error)")
ANTHROPIC_PLANNER = ("HTTP 200: Your credit balance is too low to access the Anthropic"
                     " API. Please go to Plans & Billing to upgrade or purchase credits."
                     " (request_id: req_011CexamplePlannerAns001, path: /v1/messages,"
                     " type: invalid_request_error)")
#: OpenRouter's error reference: what a 402 means, and its example of a spent budget.
OPENROUTER_402 = ("Your account or API key has insufficient credits. Add more credits"
                  " and retry the request.")
OPENROUTER_BUDGET = {"error": {
    "code": 403,
    "message": "Budget limit exceeded (weekly limit). Contact your org admin. $52.00 of"
               " $50.00 used; resets 2026-10-12T00:00:00.000Z.",
    "metadata": {"limit_source": "openrouter_guardrail_budget",
                 "remedy_hint": "Wait for the budget window to reset (see"
                                " metadata.resets_at), or ask your org admin to raise"
                                " the guardrail budget.",
                 "scope": "workspace_default_member", "limit_usd": 50, "spend_usd": 52,
                 "resets_at": "2026-10-12T00:00:00.000Z"}}}
#: OpenRouter's limits reference (openrouter.ai/docs/api-reference/limits, read on
#: 2026-12-22), word for word: its example of the 402 for money still in flight,
#: which is a wait — the reference says to retry once the requests in flight
#: have settled.
OPENROUTER_IN_FLIGHT = {"error": {
    "code": 402,
    "message": "This request would exceed your available credits given your current"
               " in-flight requests. Retry after in-flight requests settle, or add"
               " credits.",
    "metadata": {"reason": "in_flight_budget_exhausted",
                 "limit_source": "openrouter_in_flight_budget",
                 "remedy_hint": "Retry after your in-flight requests settle (see the"
                                " Retry-After header). Adding credits at"
                                " https://openrouter.ai/settings/credits raises your"
                                " in-flight budget, up to a capped ceiling."}}}
EMPTY_KEY = "OpenRouter answers that the key OPENROUTER_API_KEY has 0 USD left of its limit"


def _anthropic_failure(message: str):
    """What the product makes of Anthropic's answer (agentctl/agent/model.py)."""
    import anthropic
    import httpx2

    from agentctl.agent import model

    response = httpx2.Response(400, request=httpx2.Request(
        "POST", "https://api.anthropic.com/v1/messages"))
    return model._native_failure(
        anthropic.BadRequestError(message, response=response, body=None),
        model_id="a-strong-model")


def _openrouter_failure(status: int, reason: str, body: dict, **layout):
    """What the product makes of an OpenRouter error status; ``layout`` is how
    the body is written out (``json.dumps``'s own arguments)."""
    import io
    import urllib.error

    from agentctl.agent import model

    error = urllib.error.HTTPError(
        "https://openrouter.ai/api/v1/chat/completions", status, reason, {},
        io.BytesIO(json.dumps(body, **layout).encode("utf-8")))
    failure, _said = model._http_failure(error, model_id="an-open-model", sent=())
    return failure


def _attempt_reason(failure, profile="testwriter") -> str:
    """The attempt's reason the Scheduler writes for it (agentctl/carry.py)."""
    from agentctl import carry
    from agentctl.agent import model

    if isinstance(failure, model.EndpointRefused):
        return f"config: {carry._config_reason(failure, profile)}"
    return f"infra: {type(failure).__name__}: {failure}"


def test_the_product_records_anthropics_answer_as_the_run_did_and_it_reads_as_empty():
    failure = _anthropic_failure(ANTHROPIC_TASK.split("HTTP 400: ", 1)[1])
    assert _attempt_reason(failure) == ANTHROPIC_TASK
    for said in (ANTHROPIC_TASK, ANTHROPIC_PLANNER):
        assert "credit balance is too low" in money.empty_account(said)


def test_openrouters_answers_that_the_money_is_spent_read_as_empty_where_the_product_writes_them():
    insufficient = _openrouter_failure(402, "Payment Required", {
        "error": {"code": 402, "message": OPENROUTER_402}})
    budget = _openrouter_failure(403, "Forbidden", OPENROUTER_BUDGET)
    for failure in (insufficient, budget):
        # In a Worker's attempt, and in the error that ends a Planner turn.
        assert money.empty_account(_attempt_reason(failure))
        assert money.empty_account(str(failure))


def test_the_402_for_money_in_flight_is_a_wait_however_much_of_its_body_is_kept():
    """OpenRouter's own body of the 402 for money in flight, written compact,
    spaced or indented. The product keeps 300 characters of a body
    (agentctl/agent/model.py), and an indented body is cut before its
    `limit_source`: it still reads as a wait, not as an empty account."""
    layouts = ({"separators": (",", ":")}, {}, {"indent": 2}, {"indent": 4})
    for layout in layouts:
        failure = _openrouter_failure(402, "Payment Required", OPENROUTER_IN_FLIGHT,
                                      **layout)
        # In a Worker's attempt, and in the error that ends a Planner turn.
        assert money.empty_account(_attempt_reason(failure)) == "", layout
        assert money.empty_account(str(failure)) == "", layout
    # The indented body is cut where the product cuts it: before `limit_source`.
    cut = str(_openrouter_failure(402, "Payment Required", OPENROUTER_IN_FLIGHT,
                                  indent=2))
    assert "openrouter_in_flight_budget" not in cut
    assert "in_flight_budget_exhausted" in cut and cut.startswith("HTTP 402")


def test_the_words_count_only_where_the_product_wrote_an_endpoints_answer():
    """A test that fails, or a model that refuses, may say the same words: only
    an attempt that failed at the gate `infra` or `config`, and an endpoint's
    error or refusal that ended a Planner turn, are a provider's answer."""
    for said in ("green: tests/test_konto.py::test_k3 failed: AssertionError:"
                 " 'Your credit balance is too low' != 'ok'",
                 "the model refused the request: your credit balance is too low",
                 "infra: EndpointError: HTTP 400: messages.3: tool_use ids must be"
                 " unique", "", None):
        assert money.empty_account(said) == ""
    long = money.empty_account(ANTHROPIC_TASK + " " + "x" * 1000)
    assert len(long) <= 400 and "\n" not in long


def test_the_openrouter_key_with_no_money_left_says_so_and_still_gives_its_figure():
    answers = []
    read = money.openrouter_key("OPENROUTER_API_KEY", "", fetch=lambda *a: answers[-1],
                                environ={"OPENROUTER_API_KEY": "k-secret"},
                                base="https://provider.example/api/v1")
    # The key as read before the first step of 2026-12-20: a weekly limit of
    # 50 USD, 24.56 left.
    answers.append({"data": {"usage": 25.438944419, "usage_weekly": 25.4377,
                             "limit": 50, "limit_remaining": 24.56,
                             "limit_reset": "weekly"}})
    assert read() == Decimal("25.438944419")
    # The same key with its weekly limit spent.
    answers.append({"data": {"usage": 75.4389, "usage_weekly": 50.0, "limit": 50,
                             "limit_remaining": 0, "limit_reset": "weekly"}})
    with pytest.raises(money.AccountEmpty) as empty:
        read()
    said = str(empty.value)
    assert empty.value.usage == Decimal("75.4389")
    assert "OPENROUTER_API_KEY" in said and "0 USD left" in said and "k-secret" not in said
    # A key with no limit says nothing about what is left; a spent budget layer does.
    answers.append({"data": {"usage": 3.5, "limit": None, "limit_remaining": None}})
    assert read() == Decimal("3.5")
    answers.append({"data": {"usage": 3.5, "limit": None, "limit_remaining": None,
                             "effective_budget": {"scope": "api_key", "limit_usd": 50,
                                                  "spend_usd": 52, "remaining_usd": -2,
                                                  "reset_interval": "weekly"}}})
    with pytest.raises(money.AccountEmpty, match="-2 USD left"):
        read()


def test_a_reading_that_meets_an_empty_account_halts_the_step_and_keeps_the_figure(tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    usage.figures["key"], usage.empty = Decimal("2"), EMPTY_KEY
    status = guard.check("interval")
    step, = guard.summary()
    assert status["stopped"] is False and status["empty"] == [f"openrouter: {EMPTY_KEY}"]
    assert step["halted"]["cause"] == money.EMPTY_CAUSE
    assert EMPTY_KEY in step["halted"]["reason"] and "no money left" in step["halted"]["reason"]
    # It is the key's limit that is spent here: the way back names that too.
    assert step["halted"]["reason"].endswith(
        "top the account up, or raise the spent limit or wait until it resets,"
        " before `resume`")
    assert status["reason"] == step["halted"]["reason"]
    line = json.loads((tmp_path / "usage.jsonl").read_text().splitlines()[-1])
    assert (line["usage"], line["spent"]) == ("2", "1")
    # Nothing that can spend is done; ending work costs nothing and is not refused.
    with pytest.raises(money.Halted, match="no money left"):
        guard.allow("go")
    guard.allow("cancel-plan")
    # The way back is `resume`, and only once the provider no longer says so.
    with pytest.raises(money.Refused, match="OPENROUTER_API_KEY"):
        guard.resume()
    assert guard.step()["halted"] is not None
    usage.empty = ""
    assert guard.resume()["step"] == "checkpoint-1"
    guard.allow("go")
    assert guard.summary()[0]["halts"][0]["cause"] == money.EMPTY_CAUSE


def test_a_step_is_not_opened_on_an_account_its_provider_answers_is_empty(tmp_path):
    usage = Usage(key="1")
    usage.empty = EMPTY_KEY
    with pytest.raises(money.Refused, match="0 USD left"):
        opened(tmp_path, usage)
    assert a_guard(tmp_path, usage).summary() == []


def test_a_step_halted_for_an_empty_account_is_closed_on_its_last_figure(tmp_path):
    usage = Usage(key="1")
    guard = opened(tmp_path, usage)
    usage.figures["key"], usage.empty = Decimal("3"), EMPTY_KEY
    guard.check("interval")
    closed = guard.close_step()
    assert closed["spent"] == {"openrouter": "2"}
    assert closed["halted"]["cause"] == money.EMPTY_CAUSE and guard.step() is None


def test_a_halt_for_an_answer_met_in_the_queue_names_where_and_what_the_provider_said(
        tmp_path):
    guard = opened(tmp_path, Usage(key="1"))
    reason = money.empty_reason("the last attempt of Task 256",
                                money.empty_account(ANTHROPIC_TASK))
    guard.halt(reason, cause=money.EMPTY_CAUSE)
    assert guard.step()["halted"]["cause"] == money.EMPTY_CAUSE
    assert "Task 256" in reason and "credit balance is too low" in reason
    with pytest.raises(money.Halted, match="credit balance is too low"):
        guard.allow("requeue")
    # No usage source reads that provider's account: `resume` cannot know
    # whether it was topped up, and goes on when the figures read.
    assert guard.resume()["step"] == "checkpoint-1"
    assert guard.summary()[0]["halts"][0]["cause"] == money.EMPTY_CAUSE


def test_a_providers_answer_counts_from_the_steps_opening_or_its_last_resume(tmp_path):
    now = [1000.0]
    guard = a_guard(tmp_path, Usage(key="1"), clock=lambda: now[0])
    assert guard.since() is None
    guard.open_step("checkpoint-1", by="Thomas", at="2026-12-17T09:00:00Z",
                    caps={"openrouter": Decimal("8")}, sources={"openrouter": ["key"]})
    assert guard.since() == 1000.0
    now[0] = 1500.0
    guard.halt("unreadable")
    now[0] = 2000.7
    guard.resume()
    assert guard.since() == 2000.0, "a stamp is whole seconds"


# --- room for a session that is read only when it has ended ----------------------------------


def test_the_room_for_a_session_is_what_the_cap_that_counts_sessions_has_left(tmp_path):
    usage = Usage(queue="1", **{"claude-code": "0.50"})
    guard = a_guard(tmp_path, usage)
    guard.open_step("full-run", by="Thomas", at="2026-12-20T08:00:00Z",
                    caps={"anthropic-native": Decimal("5")},
                    sources={"anthropic-native": ["queue", "claude-code"]})
    usage.figures["claude-code"] = Decimal("2.50")
    assert guard.room_for_session() == Decimal("3.00")
    lines = (tmp_path / "usage.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["when"] == "before-session"


def test_a_step_that_counts_no_sessions_has_no_room_for_one(tmp_path):
    guard = opened(tmp_path, Usage(key="0"))
    with pytest.raises(money.Refused, match="no cap of the open step checkpoint-1 counts"):
        guard.room_for_session()
    with pytest.raises(money.Refused, match="no paid step is open"):
        a_guard(tmp_path / "other", Usage(key="0")).room_for_session()


# --- an empty account, as a session and as the account's credit say it ------------------------


@pytest.mark.parametrize("said, empty", [
    ("billing_error Credit balance is too low", True),
    ('API Error: 402 {"error":{"message":"Insufficient credits"}}', True),
    ('API Error: 402 {"error":{"code":402,"metadata":{"reason":'
     '"in_flight_budget_exhausted"}}}', False),
    ("API Error: 529 overloaded", False),
    ("", False),
])
def test_an_empty_account_is_known_by_the_providers_words(said, empty):
    assert bool(money.empty_session(said)) is empty


def test_the_accounts_credit_is_a_usage_source_and_an_empty_one_says_so():
    answers = [{"data": {"total_credits": 43, "total_usage": 20.5}},
               {"data": {"total_credits": 43, "total_usage": 43.01}}]
    asked = []

    def fetch(url, headers):
        asked.append(url)
        return answers.pop(0)

    read = money.openrouter_credits("KEY_ENV", fetch=fetch, environ={"KEY_ENV": "k"},
                                    base="https://openrouter.example/api/v1")
    assert read() == Decimal("20.5")
    assert asked == ["https://openrouter.example/api/v1/credits"]
    with pytest.raises(money.AccountEmpty, match="credits left") as empty:
        read()
    assert empty.value.usage == Decimal("43.01")
    assert money.parse_source("openrouter-credits:KEY_ENV@/run/x.env") == {
        "kind": "openrouter-credits", "env": "KEY_ENV", "file": "/run/x.env"}


def test_a_provider_is_not_counted_by_its_key_and_its_account_at_once(tmp_path):
    guard = a_guard(tmp_path, Usage())
    with pytest.raises(money.Refused, match="count it twice"):
        guard.open_step("s", by="Thomas", at="now", caps={"openrouter": Decimal(4)},
                        sources={"openrouter": ["openrouter-key:A", "openrouter-credits:A"]})


def test_the_room_for_a_session_counted_by_its_key_is_under_the_cap_that_reads_the_key(
        tmp_path):
    usage = Usage(**{"openrouter-key:OPENROUTER_API_KEY": "1.00"})
    guard = a_guard(tmp_path, usage)
    guard.open_step("step-3", by="Thomas", at="2026-12-22T10:00:00Z",
                    caps={"openrouter": Decimal("4")},
                    sources={"openrouter": ["openrouter-key:OPENROUTER_API_KEY"]},
                    allowances={"openrouter": Decimal("0")})
    usage.figures["openrouter-key:OPENROUTER_API_KEY"] = Decimal("1.75")
    assert guard.room_for_session(money.KEY_SOURCES) == Decimal("3.25")
    with pytest.raises(money.Refused, match="counts Claude Code sessions"):
        guard.room_for_session()
