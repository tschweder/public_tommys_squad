"""tests/test_workflow_record.py — the record, built from a run, without a run.

The cheap half. ``build_record`` is a pure function of the run's own
rows, and testing it here rather than only through the live suite is what makes
a defect in it findable **without releasing a Task**: every live invocation
creates a temporary project, a Forgejo repository, a released Task and a pull
request, and none of that should be the price of a typo.

The live half lives in ``tests/workflow/test_run_record.py`` and checks the same
function against the real queue. This file checks the two things that are true
regardless of which Task ran, and that a hand-typed record would get wrong:

* **a missing fact is a blank, never an invention** — a run that recorded no
  pull request writes an empty one, and the recorder's stage table then derives
  what the document must say;
* **the two strings stay apart** — the ``scheduler.endpoint_refused``
  classification and the ``attempts.reason`` composition are recorded
  separately, because a record carrying only the composed string teaches a reader
  to go looking for a missing profile that is right there.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _conftest():
    """``tests/workflow/conftest.py`` by path.

    A conftest is not an importable package member, and this file is the fast
    tier while the conftest is loaded only for the live one — so the module is
    loaded the way ``tests/test_host_commands.py`` loads a checker.
    """
    sys.path.insert(0, str(REPO / "tests"))
    spec = importlib.util.spec_from_file_location(
        "workflow_conftest", REPO / "tests" / "workflow" / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Run:
    """A run, as ``RunRecord`` holds one — this run's own shape, with
    the values the real queue returned for task 114."""

    def __init__(self, **overrides):
        stamp = datetime(2026, 9, 27, 17, 27, 53, tzinfo=timezone.utc)
        self.task = {"id": 114, "title": "Add GREETING.md", "state": "failed",
                     "created_by": "planner", "branch": "task/114", "reclaims": 0,
                     "claim_epoch": 1, "pr_number": 2,
                     "released_at": stamp, "updated_at": stamp,
                     "created_at": stamp}
        self.events = [
            {"kind": "claim.won", "payload": {"at": stamp, "claimant": "d80ef3ae2b79-1"}},
            {"kind": "model.request", "payload": {"turn": 1}},
            {"kind": "scheduler.endpoint_refused",
             "payload": {"reason": "model", "profile": "testwriter-small"}},
            {"kind": "checkout.committed", "payload": {"files": ["sorry/reports/114.md"]}},
            {"kind": "scheduler.gate", "payload": {"gate": "frozen", "passed": True,
                                                    "detail": "(none)"}},
            {"kind": "scheduler.gate", "payload": {"gate": "frozen", "passed": True,
                                                    "detail": "(none)"}},
            {"kind": "scheduler.refused", "payload": {"gate": "config"}},
        ]
        self.attempts = [
            {"attempt_no": number, "outcome": "infra_error",
             "reason": 'config: {"error":{"message":"Not Found","code":404}} '
                       "for profile testwriter-small",
             "duration_ms": duration, "tokens_in": 0, "tokens_out": 0, "turns": 1,
             "tests_total": None, "tests_failed": None, "tests_errors": None,
             "exit_code": None, "model_id": "stealth/space-bunny-alpha",
             "started_at": stamp, "finished_at": stamp}
            for number, duration in ((1, 755), (2, 684), (3, 732))]
        self.release = {"role": "tomsquad_panel", "released": True,
                        "refused_for": ["tomsquad_planner", "tomsquad_builder"]}
        # The run's own shapes, read from `_image_facts` and `_usage` — NOT the
        # record's shapes. A stub written in the output's own vocabulary would
        # make the translation untested and the test a tautology.
        self.image = {"overlay": None, "tag": "tomsquad-worker-base:1",
                      "present": True, "created": "2026-09-24 12:00:00 +0000 UTC"}
        self.pull = {"number": 2, "state": "open", "draft": True}
        self.sandboxes = []
        self.usage = {"worker_tokens_in": 0, "worker_tokens_out": 0,
                      "worker_turns": 0, "attempts": 3,
                      "models": ["stealth/space-bunny-alpha"]}
        self.cost = {"priced": False, "attempts": 3,
                     "reason": "config/prices.yaml ships models: {}",
                     "prices_source": "config/prices.yaml"}
        self.stopped_because = ""
        self.started = 0.0
        self.finished = 15.0
        self.__dict__.update(overrides)

    @property
    def elapsed_s(self) -> float:
        return (self.finished or 0.0) - self.started


PROJECT = {"slug": "workflow-a9250126", "owner": "tommy",
           "repo": "workflow-a9250126-sandbox", "default_branch": "main"}


def test_a_record_from_a_red_run_carries_the_two_strings_apart():
    """The classification and the composition, both, each from its own column.

    ``attempts.reason`` is what the carrier composed; the classification is in
    the event. A record with only the composed string sends a reader to a profile
    file that exists.
    """
    record = _conftest().build_record(_Run(), PROJECT)

    assert record["attempts"][0]["refused"] == {"reason": "model",
                                                "profile": "testwriter-small"}
    assert "Not Found" in record["attempts"][0]["reason"]
    assert record["attempts"][0]["reason"] != str(record["attempts"][0]["refused"])


def test_the_gate_says_the_acceptance_never_ran_and_the_frozen_gate_passed():
    """Two gates, kept apart.

    The frozen-files gate passed twice; the **acceptance** gate never ran, which
    is why every attempt has no test count. A record that said "the gate failed"
    would send a reader after a gate bug instead of a missing endpoint.
    """
    gate = _conftest().build_record(_Run(), PROJECT)["gate"]

    assert gate["frozen"] == {"reached": True, "passed": True, "events": 2,
                              "detail": "(none)"}
    assert gate["acceptance"]["reached"] is False
    assert "config" in gate["acceptance"]["detail"]
    assert gate["acceptance"]["junit"] is None
    assert gate["report_committed"] == "sorry/reports/114.md"


def test_a_run_that_reached_the_acceptance_gate_records_its_junit_counts():
    """The other side of the same pair, so the derivation is not a constant.

    An acceptance run's counts are read from the attempt row, which is where the
    Scheduler wrote them — not from a model's claim about its own work
    (AGENTS.md §5).
    """
    run = _Run()
    run.attempts = [dict(run.attempts[0], outcome="gate_red", tests_total=15,
                         tests_failed=1, tests_errors=1, exit_code=2)]
    run.task = dict(run.task, state="in_review")

    gate = _conftest().build_record(run, PROJECT)["gate"]

    assert gate["acceptance"]["reached"] is True
    assert gate["acceptance"]["junit"] == {"tests": 15, "failures": 1, "errors": 1,
                                          "exit_code": 2}


    def test_a_fact_the_run_never_recorded_is_a_blank_and_not_an_invention(self):
        """No pull request read means an empty one.

        A missing fact must not become a plausible one: a record that filled a
        pull request in would make ``verify`` check a document against a claim the
        run never made.
        """
        record = _conftest().build_record(
            _Run(pull={}, task={"id": 114, "state": "failed",
                                "created_by": "planner", "claim_epoch": 1,
                                "reclaims": 0}), PROJECT)

        assert record["pull_request"]["number"] is None
        assert record["pull_request"]["state"] is None
        assert record["pull_request"]["label"] == "tommy/workflow-a9250126-sandbox"

    def test_the_image_facts_are_translated_not_invented(self):
        """The probe answers ``tag``/``present``/``overlay``; the recorder
        asks ``image``/``built``. The translation happens here, so the recorder
        never learns a probe's key names.

        And ``built`` is **False** for a base image that was already present: this
        deployment builds no Worker image during a run, and a document that said
        otherwise would describe a build nobody performed.
        """
        image = _conftest().build_record(_Run(), PROJECT)["image"]

        assert image["image"] == "tomsquad-worker-base:1"
        assert image["built"] is False
        assert image["overlay"] is None
        assert "no project names a worker_image" in image["reason"]

    def test_the_sampler_records_only_what_it_observed(self):
        """A container's *lifetime* is not measured by the sampler, so the record
        does not carry one.

        This case exists because the first version of the record invented
        ``longest_container_s`` — a number nobody had measured, in a document
        whose whole claim is that its numbers are measured.
        """
        sampler = _conftest().build_record(_Run(), PROJECT)["sampler"]

        assert "longest_container_s" not in sampler
        assert sampler["containers"] == 0
        assert sampler["poll_s"] == 1.5

    def test_the_workers_usage_is_a_row_per_model(self):
        """``_usage`` returns one dict of totals; the recorder sums per model.

        A single figure with no model behind it is a number nobody can act on when
        a deployment serves more than one.
        """
        usage = _conftest().build_record(_Run(), PROJECT)["usage"]

        assert usage == [{"model": "stealth/space-bunny-alpha", "role": "worker",
                          "turns": 0, "tokens_in": 0, "tokens_out": 0}]


def test_the_planners_token_figures_are_read_from_whatever_names_they_carry():
    """The figures are read by what a name *says*, never by its spelling.

    TPH records ``prompt_tokens`` and ``completion_tokens`` on its own session
    rows; the erased harness's ``tokenUsage`` used camelCase.
    Neither spelling is required, and the one trap worth a case survives the
    move: ``uncachedInputTokens`` **contains the word "cache"**, so an exclusion
    written as ``without=("cache",)`` discards the only key that means "tokens
    in". The document then prints "not reported by this stack" beside a number
    the stack did report, which is the one sentence this file exists to make
    impossible.
    """
    import sys

    _conftest()
    sys.path.insert(0, str(REPO / "tests" / "workflow"))
    spec = importlib.util.spec_from_file_location(
        "workflow_run_module", REPO / "tests" / "workflow" / "test_workflow_run.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["workflow_run_module"] = module
    spec.loader.exec_module(module)

    counted = {"cacheReadTokens": 52981, "cacheWriteTokens": 0,
               "outputTokens": 1650, "uncachedInputTokens": 4077}

    assert module._planner_tokens(counted) == {
        "uncached_input_tokens": 4077, "output_tokens": 1650,
        "cache_read_tokens": 52981}

    # ...and the snake_case names another system's accounting may use, read by
    # the same rule: "input" or "output" in the key, and the cache keys never
    # mistaken for the totals.
    assert module._planner_tokens({"input_tokens": 4077, "output_tokens": 1650,
                                   "cache_read_tokens": 9}) == {
        "uncached_input_tokens": 4077, "output_tokens": 1650,
        "cache_read_tokens": 9}

    assert module._planner_tokens({}) == {
        "uncached_input_tokens": None, "output_tokens": None, "cache_read_tokens": None}
    # A projection that changed its names must produce blanks, never a guess.
    assert module._planner_tokens({"somethingElse": 7}) == {
        "uncached_input_tokens": None, "output_tokens": None, "cache_read_tokens": None}


def test_a_run_that_spent_nothing_is_neither_priced_nor_unpriced():
    """Three cases, and the middle one is the run this deployment produces.

    A run that spent no tokens has no unpriced tokens *and* no priced ones, so it
    printed "unpriced_tokens — every model this run used carries a price": a
    sentence that contradicts the label in front of it. A reader skimming for the
    cost would take away "priced".
    """
    run = _Run()
    run.cost = {"priced_models": [], "cost": {}, "unpriced_tokens": 0}

    cost = _conftest().build_record(run, PROJECT)["cost"]

    assert cost["priced"] is False
    assert "no tokens were spent" in cost["reason"]
    assert "carries a price" not in cost["reason"]


def test_the_cost_facts_are_translated_into_the_shape_the_recorder_checks():
    """``_cost`` answers ``priced_models``/``cost``/``unpriced_tokens``; the
    recorder *checks* a price against ``config/prices.yaml``.

    Passing that shape straight through produced a document reading
    "unpriced_tokens — None" and "None ships models: {}" beside a cost that had
    really been computed — a section that looked broken and was, and said nothing
    about the number the human is actually reading.
    """
    conftest = _conftest()
    run = _Run()
    run.cost = {"priced_models": [], "cost": {}, "unpriced_tokens": 2171}

    cost = conftest.build_record(run, PROJECT)["cost"]

    assert cost["priced"] is False
    assert cost["unpriced_tokens"] == 2171
    assert cost["prices_source"] == "config/prices.yaml"
    assert "2171 token(s)" in cost["reason"]

    run.cost = {"priced_models": ["stealth/space-bunny-alpha"],
                "cost": {"stealth/space-bunny-alpha": "0.42"},
                "unpriced_tokens": 0}
    priced = conftest.build_record(run, PROJECT)["cost"]
    assert priced["priced"] is True
    assert priced["prices"] == {"stealth/space-bunny-alpha": "0.42"}


def test_a_prices_file_that_could_not_be_read_says_so_rather_than_free():
    """An unreadable ``prices.yaml`` must not read as "nothing to price".

    A swallowed exception here is how a deployment ends up reporting a cost of
    zero for every run, and nobody notices for a month.
    """
    run = _Run()
    run.cost = {"error": "FileNotFoundError: config/prices.yaml"}

    cost = _conftest().build_record(run, PROJECT)["cost"]

    assert cost["priced"] is False
    assert "could not be read" in cost["reason"]


def test_the_two_costs_stay_two_figures():
    """The Planner's spend is one figure; the run's is another.

    The record carries the Planner's token counts in ``planner`` and the run's in
    ``attempts``, and never adds them. A single blended number would be a figure
    for a spend nobody made.
    """
    record = _conftest().build_record(
        _Run(), PROJECT,
        prompt={"sha256": "b" * 64, "chars": 412, "turns": 5,
                "tasks_filed": [113, 114, 115]},
        usage={"uncached_input_tokens": 3242, "output_tokens": 1018,
               "cache_read_tokens": 32103})

    assert record["planner"]["tokens_in"] == 3242
    assert sum(row["tokens_in"] for row in record["attempts"]) == 0
    assert "planner" not in record["usage"][0]
    assert record["planner"]["prompt_sha256"] == "b" * 64
    assert "text" not in record["planner"], "the prompt itself must never be here"


def test_the_record_says_which_commit_it_ran_against_and_refuses_to_invent_one():
    """``None`` when no commit was read, rather than a plausible hash.

    A container with no ``.git`` has no commit, and a document that printed one
    would be a claim about a build it never saw.
    """
    assert _conftest().build_record(_Run(), PROJECT)["commit"] is None
    assert _conftest().build_record(_Run(), PROJECT, commit="23b84c2")["commit"] \
        == "23b84c2"
