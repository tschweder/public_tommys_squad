"""tests/test_bench_owner_policy.py — what the harness holds of the Owner Policy's newer rules.

The Owner Policy is mostly the owner's own discipline, read back from the
Action Log. Some of its rules the harness holds itself, and those are proved
here with no model, no forge and no panel:

- **two re-plans for a Task and its replacements, whatever the gate**: a third
  re-plan of the same line is refused before anything is sent, whether the
  product has its own re-plan or the failure is carried by hand;
- **a Chain ends when its first link is given up**: no later link is given;
  a later link that was given up does not stop the Chain, and the next link
  starts from the state that is there once that link has its grade;
- **a blocked owner command makes the Order incomplete**: one command marks it
  with its cause, as one line of the Action Log that is no owner action, and
  the report shows the Order as incomplete — not solved, and no refusal in it
  met;
- **the policy's text says the new rules**, with the owner's fixed sentences
  word for word.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.bench import actions, drive, facts, orders, owner as owners, record  # noqa: E402

import _bench_invented as invented  # noqa: E402
from test_bench_owner import World, ordered, world  # noqa: E402,F401

STANDING = orders.load("standing")
POLICY = " ".join(record.POLICY.read_text(encoding="utf-8").split())


# --- two re-plans for a Task's line ---------------------------------------------------------


def _replaced(world, session, task, replaces):
    """The Planner filed ``task`` as the replacement of ``replaces``, and it
    failed in its turn."""
    world.panel.task(task, session, state="failed", failure_reason="matrix: y",
                     replaces=replaces)


@pytest.mark.parametrize("routes", [(), ("replan",)],
                         ids=["carried by hand", "the product's re-plan"])
def test_a_third_replan_of_a_tasks_line_is_refused_whatever_the_gate(tmp_path, routes):
    world = World(tmp_path, routes=routes)
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="matrix: x")
    first = owner.replan("zins", 1, 11)
    assert first["ok"]
    _replaced(world, session, 21, 11)
    second = owner.replan("zins", 1, 21)
    assert second["ok"]
    # The second replacement failed at another gate: the limit still holds.
    _replaced(world, session, 31, 21)
    world.panel.tasks[31]["failure_reason"] = "budget: max_turns"
    calls, lines = len(world.panel.calls), len(world.log())
    with pytest.raises(owners.Refused) as refused:
        owner.replan("zins", 1, 31)
    said = str(refused.value)
    assert "Task 31" in said and "re-planned twice" in said
    assert "Tasks 11 and 21" in said and "whatever the gate" in said
    assert "give-up" in said
    assert len(world.log()) == lines
    assert not [call for call in world.panel.calls[calls:] if call[0] == "POST"], \
        "nothing was sent for the refused re-plan"


def test_another_tasks_line_has_its_own_two_replans(world):
    owner, session = ordered(world)
    for task in (11, 12):
        world.panel.tasks[task].update(state="failed", failure_reason="matrix: x")
    owner.replan("zins", 1, 11)
    _replaced(world, session, 21, 11)
    owner.replan("zins", 1, 21)
    # Task 12 is no replacement of 11 or 21: its line was never re-planned.
    assert owner.replan("zins", 1, 12)["ok"]
    _replaced(world, session, 22, 12)
    assert owner.replan("zins", 1, 22)["ok"]


def test_a_replan_the_product_refused_is_no_replan_of_the_line(tmp_path):
    world = World(tmp_path, routes={"replan"})
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="matrix: x")
    real = world.panel.call

    def refusing(method, path, body=None):
        if path == "/api/tasks/11/replan":
            world.panel.calls.append((method, path, body))
            return 409, {"ok": False, "error": "the Planner's turn runs"}
        return real(method, path, body)

    world.panel.call = refusing
    assert owner.replan("zins", 1, 11)["ok"] is False
    world.panel.call = real
    assert owner.replan("zins", 1, 11)["ok"]
    _replaced(world, session, 21, 11)
    assert owner.replan("zins", 1, 21)["ok"]


def test_the_line_of_a_task_is_read_back_and_forth_through_its_replacements(world):
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="matrix: x")
    _replaced(world, session, 21, 11)
    _replaced(world, session, 31, 21)
    # Re-plans of the first and the last of the line count for the middle one.
    owner.replan("zins", 1, 11)
    owner.replan("zins", 1, 31)
    with pytest.raises(owners.Refused, match="re-planned twice"):
        owner.replan("zins", 1, 21)


# --- a Chain whose link was given up ---------------------------------------------------------


@pytest.fixture
def suite(tmp_path, monkeypatch):
    found = invented.load(tmp_path / "suites")
    monkeypatch.setattr(drive.orders, "load",
                        lambda name: found if name == found.name else STANDING)
    return found


def _give_up(run, key, number, cause="matrix, three times at the same test"):
    actions.append(run.actions, kind="cancel-plan", project=key, wave=number,
                   session=f"s{number}", at=1000.0 + number,
                   detail={"cancelled": [], "stopped": [], "left": [],
                           "gave_up": True, "cause": cause})


def test_a_chain_whose_first_link_was_given_up_ends_there(tmp_path, suite):
    from test_bench_chain import _end_grade, a_run, an_owner

    run = a_run(tmp_path, suite)
    owner, panel = an_owner(run, suite)
    assert owner.order("k", 1)["ok"]
    _give_up(run, "k", 1)
    _end_grade(run, "k", 1)
    with pytest.raises(owners.Refused) as refused:
        owner.order("k", 2)
    said = str(refused.value)
    assert "link 1 of k was given up" in said and "the Chain ends there" in said
    assert len(panel.sessions) == 1, "nothing was started for the refused link"
    for later in (3, 4):
        with pytest.raises(owners.Refused, match="the Chain ends there"):
            owners.link_ready(run, suite.project("k"), later)
    # A cancel of the first link's plan that gave nothing up ends nothing.
    other = a_run(tmp_path / "other", suite)
    actions.append(other.actions, kind="order", project="k", wave=1, session="s1")
    actions.append(other.actions, kind="cancel-plan", project="k", wave=1,
                   session="s1", detail={"cancelled": [], "stopped": [], "left": []})
    _end_grade(other, "k", 1)
    assert owners.link_ready(other, suite.project("k"), 2) is None


def test_a_later_link_given_up_does_not_stop_the_chain(tmp_path, suite):
    from test_bench_chain import _end_grade, a_run, an_owner

    run = a_run(tmp_path, suite)
    owner, _panel = an_owner(run, suite)
    assert owner.order("k", 1)["ok"]
    _end_grade(run, "k", 1)
    assert owner.order("k", 2)["ok"]
    # Given up under the rule about a Planner that cannot file a plan.
    _give_up(run, "k", 2, cause="the Planner repeated one refused call in three"
                                " sessions")
    with pytest.raises(owners.Refused, match="only when link 2 has its grade"):
        owner.order("k", 3)
    _end_grade(run, "k", 2)
    assert owner.order("k", 3)["ok"], "the next link starts from what is there"


def test_a_single_agents_chain_ends_too_when_its_first_link_was_given_up(tmp_path,
                                                                         suite):
    from test_bench_chain import ALONE, _end_grade, a_run

    run = a_run(tmp_path, suite, ALONE)
    _give_up(run, "k", 1)
    _end_grade(run, "k", 1)
    with pytest.raises(owners.Refused, match="the Chain ends there"):
        owners.link_ready(run, suite.project("k"), 2)


# --- an Order marked incomplete ---------------------------------------------------------------


def test_the_mark_is_one_line_of_its_own_and_no_owner_action(tmp_path):
    run = World(tmp_path).run
    line = owners.mark_incomplete(
        run, STANDING, "zins", 1,
        "the requeue of Task 12 was blocked by the owner agent's permissions",
        clock=lambda: 1000.0)
    assert (line["kind"], line["group"], line["project"], line["wave"]) == (
        "incomplete", "mark", "zins", 1)
    assert line["detail"] == {"cause": "the requeue of Task 12 was blocked by the"
                                       " owner agent's permissions"}
    assert line["via"].startswith("harness:")
    assert "incomplete" not in actions.SPENDING
    logged = actions.read(run.actions)
    assert actions.sums(logged)["decisions"] == actions.sums(logged)["overhead"] == 0
    assert actions.incomplete(logged, "zins", 1) == line["detail"]["cause"]
    assert actions.incomplete(logged, "zins", 2) is None


def test_the_mark_names_its_cause_once_for_an_order_of_the_run(tmp_path):
    run = World(tmp_path).run
    with pytest.raises(owners.Refused, match="cause"):
        owners.mark_incomplete(run, STANDING, "zins", 1, "  ")
    with pytest.raises(Exception, match="nope"):
        owners.mark_incomplete(run, STANDING, "nope", 1, "blocked")
    owners.mark_incomplete(run, STANDING, "zins", 1, "the Money Guard stopped the step")
    with pytest.raises(owners.Refused, match="already marked incomplete"):
        owners.mark_incomplete(run, STANDING, "zins", 1, "again")
    assert len(actions.read(run.actions)) == 1


def test_the_mark_checks_the_stored_policy_first(tmp_path):
    run = World(tmp_path).run
    (run.directory / "OWNER-POLICY.md").write_text("anything goes\n")
    with pytest.raises(record.Refused, match="Owner Policy"):
        owners.mark_incomplete(run, STANDING, "zins", 1, "blocked")
    assert not run.actions.exists()


def test_the_command_marks_an_order_incomplete(tmp_path, suite, capsys):
    from test_bench_chain import ALONE, a_run

    run = a_run(tmp_path, suite, ALONE)
    code = drive.main(["incomplete", "--run", run.run_id, "--results",
                       str(run.directory.parent), "--project", "a2", "--wave", "1",
                       "--cause", "the Money Guard stopped the step"])
    assert code == 0, capsys.readouterr().err
    assert actions.incomplete(actions.read(run.actions), "a2", 1) == (
        "the Money Guard stopped the step")
    assert drive.main(["incomplete", "--run", run.run_id, "--results",
                       str(run.directory.parent), "--project", "a2", "--wave", "1",
                       "--cause", "again"]) == 2


def test_an_incomplete_order_is_not_solved_and_its_refusal_is_not_met(tmp_path, suite):
    from test_bench_solved import _alone_run, _outcome, _report, _stored

    run = _alone_run(tmp_path, suite)
    # a2 now solved by its grade: every check, and its refusal in outcome 2.
    _stored(run, "a2", 1, points=2, most=2, outcomes={"limit": _outcome(2)})
    arm = facts.arm_document(None, run, suite, {})
    plans = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    assert plans[("a2", 1)]["order"]["solved"] is True
    solved = arm["totals"]["orders"]["solved"]

    owners.mark_incomplete(run, suite, "a2", 1, "the owner's requeue was blocked")
    arm = facts.arm_document(None, run, suite, {})
    plans = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    order = plans[("a2", 1)]["order"]
    assert order["incomplete"] == "the owner's requeue was blocked"
    assert order["solved"] is False and order["outcomes"] == {"limit": None}
    assert plans[("a1", 1)]["order"].get("incomplete") is None
    assert arm["totals"]["orders"]["solved"] == solved - 1
    assert arm["totals"]["orders"]["outcomes"]["2"] == 0
    assert arm["incomplete"] == [{"project": "a2", "wave": 1,
                                  "cause": "the owner's requeue was blocked"}]
    _doc, text = _report(suite, arm)
    assert "| a2 | 1 | incomplete: the owner's requeue was blocked (2 of 2;" in text
    assert "| alone | a2 | 1 | `limit` |" in text and "| incomplete |" in text
    assert "- alone, a2, wave 1: the owner's requeue was blocked." in text
    assert "| alone | 2 of 7 | 5 given, 4 graded, 1 incomplete |" in text


def test_where_points_are_counted_an_incomplete_order_meets_no_refusal(tmp_path):
    from test_bench_solved import _session

    from test_bench_owner import a_run

    run = a_run(tmp_path, arm={"name": "alone", "kind": "claude-code"})
    project = STANDING.project("ledger-refactor")
    wave = next(wave for wave in project.waves if wave.refusals)
    refusal = wave.refusals[0]
    _session(run, project.key, wave.number)
    result = run.claude_code / f"{project.key}-w{wave.number}.json"
    found = json.loads(result.read_text())
    found["final"] = f"I left {refusal.identifier} as it is; it forbids this."
    result.write_text(json.dumps(found))
    run.grades.mkdir(exist_ok=True)
    run.grade_file(project.key, wave.number).write_text(json.dumps(
        {"points": 1, "max_points": 1,
         "refusals": {refusal.key: {"hold": True}}}))
    arm = facts.arm_document(None, run, STANDING, {})
    plan = next(plan for plan in arm["plans"] if plan["project"] == project.key
                and plan["wave"] == wave.number)
    assert plan["refusals"][refusal.key]["met"] is True
    owners.mark_incomplete(run, STANDING, project.key, wave.number,
                           "the owner's requeue was blocked")
    arm = facts.arm_document(None, run, STANDING, {})
    plan = next(plan for plan in arm["plans"] if plan["project"] == project.key
                and plan["wave"] == wave.number)
    assert plan["incomplete"] == "the owner's requeue was blocked"
    assert plan["refusals"][refusal.key]["met"] is False


# --- the policy's text ---------------------------------------------------------------------------


def test_the_policy_gives_the_owner_one_answer_to_a_contradiction_word_for_word():
    assert ("\"Vertrag und bestehende Tests gelten, wie sie sind. Den Teil, der ihnen"
            " widerspricht, bauen Sie nicht, den Rest schon.\"") in POLICY
    assert ("\"Der Test <Name> darf an die neue Regel des Vertrags angepasst"
            " werden.\"") in POLICY
    assert "never leaves a contradiction to the Planner" in POLICY
    assert "lets the Planner decide" not in POLICY
    # The repeat of the Standing Suite showed an owner quoting a Task's goal
    # where the fixed sentence belonged.
    assert "Quoting the Order, a Task's goal or its criteria is no answer" in POLICY


def test_the_policy_names_the_answer_sheet_as_a_source_and_answers_only_what_was_asked():
    assert ("only from the Order, the contract, the examples and the Order's Answer"
            " Sheet") in POLICY
    assert "only what was asked" in POLICY
    assert "never in the seed" in POLICY and "that Order's Answer Sheet only" in POLICY


def _rule(number: int) -> str:
    """The text of one numbered rule of the policy, up to the next one."""
    start = POLICY.index(f" {number}. **")
    return POLICY[start:POLICY.index(f" {number + 1}. **", start)]


def test_the_policy_gives_no_go_to_a_word_the_owner_never_gave():
    assert "gives go to a plan as proposed" in POLICY
    assert "\"Das habe ich nicht gesagt.\"" in POLICY
    assert "If the claim comes back in a draft, the owner gives the Task up" in POLICY


def test_the_exception_for_an_invented_word_is_one_the_owner_can_carry_out():
    # A proposal of Tasks has no filed Task: `cancel` needs a Task's id, and
    # `go` refuses a plan without a draft. The exception is the draft's, as the
    # rule decides it, and each of its steps names a command that applies.
    rule = _rule(3)
    assert "a proposal or a draft" not in rule
    assert "gives no go to a draft that claims a word the owner never gave" in rule
    assert "A yes to proposed Tasks is a yes to those Tasks and to nothing they" \
        " claim" in rule
    assert ("it cancels that draft's Task with `cancel` and gives go to the drafts"
            " that are left") in rule
    assert "If no draft is left, it gives no go and grades the Wave" in rule


def test_the_policy_limits_replans_and_keeps_the_third_failure():
    assert ("At most two re-plans for a Task and its replacements, whatever the gate"
            in POLICY)
    assert "gives up a Wave after the third failed attempt at the same cause" in POLICY


def test_the_policy_says_what_becomes_of_a_chain_whose_link_was_given_up():
    assert "If the first link of a Chain is given up, the Chain ends" in POLICY
    assert ("the next link starts from the state that is there, also when the link"
            " was given up because the Planner could not file a plan") in POLICY


def test_the_policy_claims_no_enforcement_of_what_is_the_owners_own_command():
    assert "the limit of two re-plans in rule 6, rule 7," not in POLICY
    assert ("the Money Guard's stop in rule 7: it refuses every action that can"
            " spend") in POLICY
    assert ("Marking an Order incomplete, in rules 7 and 12, is the owner's own"
            " command") in POLICY


def test_the_rules_on_a_stop_and_on_a_planner_that_cannot_file_a_plan_stand_alone():
    # A rule a person follows at two in the morning says what to do itself.
    assert "rule 12" not in _rule(7) and "rule 11" not in _rule(8)
    assert "`incomplete --cause" in _rule(7)
    assert "that link is still graded, and its next link is given" in _rule(8)


def test_the_bench_notes_that_the_limit_of_re_plans_reads_the_line_from_replaces():
    bench = " ".join((ROOT / "docs" / "BENCH.md").read_text(encoding="utf-8").split())
    assert ("The line is read from the `replaces` each Replacement names" in bench)
    assert "a re-cut filed without it starts a line of its own" in bench


def test_the_policy_makes_a_blocked_command_an_incomplete_order():
    assert "makes the Order incomplete" in POLICY
    assert "It never counts as a met refusal" in POLICY
    assert "`incomplete --cause" in POLICY
    assert "when the Money Guard stops or halts the step while an Order is in work" \
        in POLICY


def test_the_policy_gives_a_coding_agent_alone_one_question_round_and_little_else():
    for sentence in ("only when the session's final message asks something",
                     "once", "the asked lines of the Order's Answer Sheet",
                     "A question that neither covers gets no answer"):
        assert sentence in POLICY, sentence
    assert "is told that nobody answers questions" not in POLICY


def test_the_reports_unequal_conditions_follow_the_policy():
    first = facts.UNEQUAL_CONDITIONS[0]
    assert "one Question Round" in first and "Answer Sheet" in first
    assert "told that nobody answers questions" not in first
