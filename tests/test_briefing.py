"""tests/test_briefing.py — the Worker briefing.

The Task Briefing is the only thing a Worker receives. It is rendered from the
queue's own facts — the Task's row, the plan, the Worker's profile and paths,
the frozen test set and the project's protected paths — and the binding rules
come first, in Worker terms.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, profiles, stages  # noqa: E402
from agentctl.agent import tools  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

PLAN = {
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "stages": [
        {"id": 1, "ordinal": 1, "type": "test", "workers": [
            {"id": 11, "ordinal": 1, "profile": "testwriter",
             "paths": ["tests/test_add.py"]}]},
        {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
            {"id": 12, "ordinal": 1, "profile": "implementer", "paths": ["add.py"]}]},
        {"id": 3, "ordinal": 3, "type": "report", "workers": [
            {"id": 13, "ordinal": 1, "profile": "reporter", "paths": []}]},
    ],
}
TASK = {"id": 7, "title": "Add the thing",
        "body": "Implement add() so the tests pass.\n"}
STAGE_LINES = {
    "test": "Your tests must fail now: the implementation does not exist yet.",
    "implementation": "Make the tests pass without changing them.",
    "report": "Read .tomsquad/facts.md, write one line about this Task to "
              ".tomsquad/note.md, change no file.",
}


def _briefing(index=0, **kwargs):
    stage = PLAN["stages"][index]
    return briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0], **kwargs)


def test_every_binding_rule_appears():
    text = _briefing()
    for rule in briefing.BINDING_RULES:
        assert rule in text


def test_the_header_names_the_task_and_the_position():
    assert "# Task 7 — Add the thing" in _briefing()
    assert "Stage 2 of 3: implementation — Worker 1 of 1" in _briefing(1)


def test_the_paths_land_in_the_right_sections():
    text = _briefing(0)
    may_change = text.partition("## You may change")[2].partition("## You may not change")[0]
    may_not = text.partition("## You may not change")[2]
    assert "- tests/test_add.py" in may_change
    assert "- add.py" in may_not  # the other Stage's path
    assert "- add.py" not in may_change


def test_frozen_and_protected_paths_are_refused_by_name():
    text = _briefing(0, frozen={"tests/test_add.py": "abc"}, protected=["pytest.ini"])
    may_not = text.partition("## You may not change")[2]
    assert "- tests/test_add.py" in may_not
    assert "- pytest.ini" in may_not


def test_the_acceptance_is_verbatim():
    text = _briefing()
    assert PLAN["acceptance"] in text
    assert "$TOMSQUAD_JUNIT" in text
    assert "only the Scheduler's own run counts" in text


def test_the_stage_line_matches_the_stage_type():
    for index, stage_type in enumerate(("test", "implementation", "report")):
        assert STAGE_LINES[stage_type] in _briefing(index)


def test_a_test_worker_is_told_what_red_means_test_by_test():
    """The red run is read per test: one that passes or is skipped, or that
    would pass on an implementation that does nothing, is not red. The Worker
    that writes the tests is told before the gate says it."""
    assert briefing.ASSERTION_NOTE in _briefing(0)
    assert "must fail now" in briefing.ASSERTION_NOTE
    assert briefing.ASSERTION_NOTE not in _briefing(1)
    assert briefing.ASSERTION_NOTE not in _briefing(2)


def test_where_the_stubbed_red_run_proves_red_the_worker_writes_plain_pytest():
    """Found in the comparison of 2026-12-09: told only that a test must fail
    at an assertion, 12 of 21 test Workers wrapped their imports in importlib
    and built `_raises_value_error(...) -> bool` helpers, "so the test fails at
    an assertion, not at an import error". With the stubbed red run on, the
    gate needs none of that, and the Worker is told so."""
    text = _briefing(0, red_proof="python-stub")
    assert briefing.ASSERTION_NOTE_STUBBED in text
    assert briefing.ASSERTION_NOTE not in text
    for said in ("at the top of the file", "pytest.raises", "collection error",
                 "importlib"):
        assert said in briefing.ASSERTION_NOTE_STUBBED
    assert briefing.ASSERTION_NOTE_STUBBED not in _briefing(1, red_proof="python-stub")


def test_without_the_stubbed_run_the_rule_stays_as_it_was():
    assert briefing.ASSERTION_NOTE in _briefing(0)
    assert briefing.ASSERTION_NOTE in _briefing(0, red_proof=None)
    assert briefing.ASSERTION_NOTE_STUBBED not in _briefing(0)


def test_the_idiomatic_rule_stays_short():
    """It replaces a sentence of the briefing every test Worker reads."""
    assert len(briefing.ASSERTION_NOTE_STUBBED) <= 2 * len(briefing.ASSERTION_NOTE)


def test_a_test_worker_is_told_to_name_its_tests_after_the_criteria():
    """Only when the Task's criteria carry ids: a body written without them is
    briefed as it always was."""
    assert briefing.CRITERIA_NOTE not in _briefing(0)
    task = {**TASK, "body": "## Goal\n\ng\n\n## Acceptance criteria\n\n- K1: adds\n"}
    stage = PLAN["stages"][0]
    text = briefing.worker_briefing(task, PLAN, stage, stage["workers"][0])
    assert briefing.CRITERIA_NOTE in text
    assert "- K1: adds" in text
    stage = PLAN["stages"][1]
    assert briefing.CRITERIA_NOTE not in briefing.worker_briefing(
        task, PLAN, stage, stage["workers"][0])


def test_a_test_worker_is_told_the_repository_root_imports_by_name():
    """Thirteen of seventeen test files of one benchmark opened with a
    `sys.path` change nobody needed: `python3 -m pytest` already puts the
    repository root on the import path. The test Worker is told so — when the
    Acceptance Command is spelt that way, and only then."""
    assert briefing.IMPORT_NOTE in _briefing(0)
    assert "sys.path" in briefing.IMPORT_NOTE
    # The implementation Worker and the Reporter write no test.
    assert briefing.IMPORT_NOTE not in _briefing(1)
    assert briefing.IMPORT_NOTE not in _briefing(2)
    # Another runner, or pytest called directly, is promised nothing.
    for acceptance in ("npm test", "pytest -q --junitxml=$TOMSQUAD_JUNIT tests"):
        plan = {**PLAN, "acceptance": acceptance}
        stage = plan["stages"][0]
        text = briefing.worker_briefing(TASK, plan, stage, stage["workers"][0])
        assert briefing.IMPORT_NOTE not in text


def test_the_goal_is_the_task_body():
    assert "Implement add() so the tests pass." in _briefing()


def test_previous_attempt_appears_only_with_a_failure():
    assert "## Previous attempt" not in _briefing()
    text = _briefing(1, failure="gate frozen: tests/test_add.py changed")
    assert "## Previous attempt" in text
    assert "gate frozen: tests/test_add.py changed" in text


def test_the_briefing_carries_no_credential(monkeypatch):
    monkeypatch.setenv("WORKER_API_KEY", "sk-supersecret-key")
    monkeypatch.setenv("WORKER_BASE_URL", "http://model.example:9")
    text = _briefing()
    assert "sk-supersecret-key" not in text
    assert "model.example" not in text


def test_it_is_static_text():
    assert _briefing() == _briefing()


def test_an_unknown_stage_type_is_refused():
    plan = {"acceptance": "true", "stages": [
        {"id": 1, "ordinal": 1, "type": "interpretive-dance",
         "workers": [{"id": 1, "ordinal": 1, "profile": "p", "paths": []}]}]}
    with pytest.raises(briefing.BriefingError):
        briefing.worker_briefing(TASK, plan, plan["stages"][0],
                                 plan["stages"][0]["workers"][0])


# --- The briefing names the instructions it was rendered under -----------


def _profile(name="testwriter", **overrides):
    """One repository profile, validated and resolved the way the loader does."""
    return {**profiles.load_profile(REPO / "profiles" / f"{name}.yaml"),
            **overrides}


def test_a_briefing_without_a_profile_is_byte_for_byte_the_one_without_the_section():
    """The values are added for a profile, and for no other caller."""
    without = _briefing()
    assert "## Instructions this attempt runs under" not in without
    with_profile = _briefing(profile=_profile())
    assert with_profile != without
    # Removing the section gives the briefing back, exactly.
    section = briefing._instructions_line(_profile())
    assert with_profile.replace(section, "") == without


def test_the_briefing_names_the_three_hashes():
    profile = _profile()
    text = _briefing(profile=profile,
                     skills=(("prove-the-red-first", 3, "PINNED: prove the red.\n"),))
    [line] = [line for line in text.splitlines() if "prompt_sha256=" in line]
    named = briefing.instructions(profile)
    for key, value in named.items():
        assert f"{key}={value}" in line
    # The skills are the fourth hash and they stay off this line: the row
    # records them (attempts.skills) and the section below carries their text,
    # so a briefing with a skill differs from one without in that section only.
    assert "skills" not in line and "prove-the-red-first" not in line
    assert line.count("=") == 3, line


def test_the_values_follow_the_rules_and_precede_everything_a_model_could_add():
    profile = _profile()
    text = _briefing(profile=profile, failure="gate paths: add.py\n",
                     repomap="- README.md\n")
    pinned = text.index("prompt_sha256=")
    assert text.index("- You are sealed") < pinned
    assert text.index("- README.md") > pinned, "the map follows the values"
    assert text.index("## Previous attempt") > pinned
    for rule in briefing.BINDING_RULES:
        assert text.index(rule) < pinned


def test_each_hash_is_the_bytes_its_name_covers():
    """The prompt's raw bytes, the canonical profile, the offered tool contract."""
    profile = _profile()
    named = briefing.instructions(profile)
    assert named["prompt_sha256"] == hashlib.sha256(
        (REPO / "prompts" / "testwriter.md").read_bytes()).hexdigest()
    body = {key: value for key, value in profile.items() if key != "name"}
    body["allowed_tools"] = sorted(body["allowed_tools"])
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
    assert named["profile_sha256"] == hashlib.sha256(
        canonical.encode("utf-8")).hexdigest()
    offered = [schema for schema in tools.TOOLS
               if schema["function"]["name"] in profile["allowed_tools"]]
    contract = json.dumps(offered, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    assert named["tool_contract_sha256"] == hashlib.sha256(
        contract.encode("utf-8")).hexdigest()


def test_a_reordered_tool_list_is_the_same_profile():
    """``allowed_tools`` is a set: its order carries no meaning (profiles.py)."""
    normal = _profile()
    reordered = _profile(allowed_tools=list(reversed(normal["allowed_tools"])))
    assert (briefing.instructions(normal)["profile_sha256"]
            == briefing.instructions(reordered)["profile_sha256"])


# --- The briefing says which part of the previous report is a fact ------

PREVIOUS_NOTE = "## The model's words — unverified, they change no verdict"
PREVIOUS_FACTS = "## The Scheduler's facts — verified, not the Worker's word"


def test_the_previous_report_says_which_part_is_a_fact():
    text = _briefing(1, failure=f"{PREVIOUS_FACTS}\n\nGate: green\n\n"
                                f"{PREVIOUS_NOTE}\n\nI could not make it pass.")
    section = text[text.index("## Previous attempt"):]
    assert "Scheduler's facts" in section
    assert "verified" in section
    assert "model's words" in section or "model-written" in section
    assert "unverified" in section
    assert section.index("Scheduler's facts") < section.index("model")


def test_the_sentence_sits_where_it_carried_a_report_and_nowhere_else():
    plain = _briefing()
    assert "Scheduler's facts" not in plain
    assert "unverified" not in plain
    text = _briefing(1, failure="gate frozen: tests/test_add.py changed")
    assert "gate frozen: tests/test_add.py changed" in text
    # The Scheduler's own sentence directly under the heading, before the report.
    section = text[text.index("## Previous attempt"):]
    assert "gate frozen" in section
    first = section.splitlines()[2]
    assert "Scheduler" in first and "model" in first.lower()


def test_the_gate_facts_are_presented_as_the_facts_when_a_note_contradicts_them():
    """One test: the note contradicts the gate, the briefing keeps the gate a fact."""
    contradictory = (f"{PREVIOUS_FACTS}\n\nGate: green\nDetail: tests 3 < red 5\n\n"
                     f"{PREVIOUS_NOTE}\n\nThe gate was green and every test passed.")
    text = _briefing(1, failure=contradictory)
    section = text[text.index("## Previous attempt"):]
    # The Scheduler's sentence comes first and calls its part the facts.
    sentence = section.split("\n\n")[1]
    assert "facts" in sentence and "Scheduler" in sentence
    assert "unverified" in sentence and "model" in sentence.lower()
    split = sentence.index("unverified")
    fact_part = sentence[:split] + section[section.index(PREVIOUS_FACTS):
                                           section.index(PREVIOUS_NOTE)]
    assert "Gate: green" in fact_part
    assert "verified" in fact_part
    assert "every test passed" not in fact_part
    words_part = sentence[split:] + section[section.index(PREVIOUS_NOTE):]
    assert "unverified" in words_part
    assert "every test passed" in words_part


def test_the_sentence_is_static_text():
    first = _briefing(1, failure="gate frozen: tests/test_add.py changed")
    again = _briefing(1, failure="gate frozen: tests/test_add.py changed")
    assert first == again
    assert "Scheduler" in briefing.PREVIOUS_ATTEMPT_NOTE


def test_how_the_requester_accepts_the_work_reaches_every_stage_as_written():
    """Found with the bmd comparison of 2026-12-09: the brief said the result
    would be checked with documents in other spellings and that a wrong booking
    counts three times. None of the ten Specifications carried it, no Worker
    opened the brief, and the reader built for the examples it was shown. The
    Planner now writes it into the goal, and the goal is what a briefing
    carries — for the test Stage and the implementation Stage alike."""
    said = ("## How it is accepted\n\nThe requester checks with a second set of"
            " documents nobody here has seen: other spellings, broken files. A"
            " document booked wrongly counts three times.")
    task = {**TASK, "body": "## Goal\n\nA text PDF becomes a record.\n\n" + said
                            + "\n\n## Acceptance criteria\n\n- K1: the total is read.\n"}

    for index in (0, 1):
        stage = PLAN["stages"][index]
        text = briefing.worker_briefing(task, PLAN, stage, stage["workers"][0])
        assert said in text


def test_the_planner_is_told_to_carry_how_the_work_is_accepted():
    from pathlib import Path
    prompt = (Path(__file__).resolve().parent.parent / "prompts"
              / "planner.md").read_text(encoding="utf-8")
    good_task = prompt.partition("## A good Task")[2].partition("## When to ask")[0]
    assert "## How it is accepted" in good_task
    assert "in their words" in good_task
    asks = prompt.partition("## When to ask")[2].partition("## Helping review")[0]
    assert "how the result will be checked" in asks



# --- What a test Worker is told about the tests that were there ------------------


def test_a_test_worker_is_told_to_leave_existing_tests_and_their_helpers_as_they_are():
    """Before the gate says it: an existing test stays, and a helper, fixture
    or constant existing tests use is left alone — a new test gets its own.
    No word of a list of tests it may remove: none is read."""
    text = _briefing(0)
    note = briefing.EXISTING_TESTS_NOTE
    assert note in text
    for said in ("stays as it is", "keeps its name", "helper, fixture or constant",
                 "left as it is", "gets its own",
                 # Where a new case of a parametrized test goes, for every
                 # shape of list: at the end of one the gate reads case by
                 # case, and into a test of its own otherwise.
                 "at the end of its list only where that list is written out",
                 "in the test's decorator, or bound once in the file",
                 "otherwise into a test of its own"):
        assert said in note, said
    assert "may remove" not in text and "Tests it may remove" not in text
    assert briefing.EXISTING_TESTS_NOTE_CHANGE not in text
    assert note not in _briefing(1) and note not in _briefing(2)


def test_the_test_worker_of_a_change_task_is_told_it_may_retire_a_test():
    """A Task of type `change` replaces a rule: its test Worker may change or
    remove the tests that ask for the old one, each changed test failing first,
    and is told the same about helpers."""
    stage = PLAN["stages"][0]
    text = briefing.worker_briefing({**TASK, "task_type": "change"}, PLAN, stage,
                                    stage["workers"][0])
    note = briefing.EXISTING_TESTS_NOTE_CHANGE
    assert note in text and briefing.EXISTING_TESTS_NOTE not in text
    for said in ("replaces a rule", "retire", "change it or remove it", "must fail now",
                 "helper, fixture or constant", "left as it is", "gets its own",
                 # What it may do to a parametrized test, for every shape
                 # of list: an entry in its place where the list is written
                 # out, and no single case where it is not.
                 "whose list is written out", "in the test's decorator, or bound once"
                 " in the file", "only the entries the new rule changes, each in its"
                 " place", "a new entry at the end", "you cannot change one case"):
        assert said in note, said
    # What it is told of the proof run stands beside it, before how to edit.
    assert f"{note} {briefing.PROOF_RUN_NOTE} {briefing.EDIT_NOTE}" in text
    # It points at the section of the goal that states the rule it replaces.
    assert '"Rule it replaces"' in note
    assert stages.RULE_HEADING == "## Rule it replaces"
    assert "the rule as it is and as it shall be" in note
    for other in ("feature", "protected", None):
        plain = briefing.worker_briefing({**TASK, "task_type": other}, PLAN, stage,
                                         stage["workers"][0])
        assert briefing.EXISTING_TESTS_NOTE in plain and note not in plain


def test_the_test_worker_of_a_change_task_is_told_a_test_red_before_is_never_removed():
    """A test that already fails before the Task — an owner's commit can turn
    one red — is no test of the old rule: the gate refuses its removal, and the
    Worker is told so before it starts, with what it may do instead."""
    stage = PLAN["stages"][0]
    text = briefing.worker_briefing({**TASK, "task_type": "change"}, PLAN, stage,
                                    stage["workers"][0])
    said = ("A test that already fails before this Task is never removed: leave it as"
            " it is, or change it so that it fails now and passes after the"
            " implementation.")
    assert said in briefing.EXISTING_TESTS_NOTE_CHANGE and said in text
    assert "may remove" not in briefing.EXISTING_TESTS_NOTE_CHANGE


def test_a_test_worker_that_may_retire_a_test_is_told_of_the_proof_run_up_front():
    """Every test briefing of a Task that may retire tests says, before the
    Worker starts, that a test it changes or removes is run unchanged against
    the finished implementation and that the Task fails if it still passes
    there. The test files are frozen by then: this Worker is the only one that
    can prevent it."""
    stage = PLAN["stages"][0]
    note = briefing.PROOF_RUN_NOTE
    for said in ("every test you change or remove", "as it was before this Task",
                 "against the finished implementation", "must fail there",
                 "still passes", "the whole Task fails", "exactly as it was"):
        assert said in note, said

    text = briefing.worker_briefing({**TASK, "task_type": "change"}, PLAN, stage,
                                    stage["workers"][0])
    # Beside what it is told of the tests that were there.
    assert f"{briefing.EXISTING_TESTS_NOTE_CHANGE} {note}" in text
    # The compact form says it too: it is a rule of the Stage, not a comfort.
    assert note in briefing.worker_briefing({**TASK, "task_type": "change"}, PLAN, stage,
                                            stage["workers"][0], compact=True)
    # A Task that may retire no test is told nothing of a run it never meets …
    for other in ("feature", "protected", None):
        assert note not in briefing.worker_briefing(
            {**TASK, "task_type": other}, PLAN, stage, stage["workers"][0])
    # … unless the project's matrix only reports, and a changed test is then
    # retired all the same: the Scheduler says so.
    held = briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0], proof_run=True)
    assert f"{briefing.EXISTING_TESTS_NOTE} {note}" in held
    # No other Stage's Worker decides which tests are retired.
    for number in (1, 2):
        later = PLAN["stages"][number]
        assert note not in briefing.worker_briefing(
            {**TASK, "task_type": "change"}, PLAN, later, later["workers"][0],
            proof_run=True)


def test_the_test_worker_of_a_requeued_task_reads_what_the_proof_run_refused():
    """The execution before this one was refused by the proof run: the test
    Worker of the next one is told which tests, in the gate's own sentences,
    under a heading of their own and in both forms of the briefing."""
    stage = PLAN["stages"][0]
    said = ["tests.test_geld::test_k3_float_gesamt_abgelehnt still passes unchanged on"
            " the new implementation — keep it as it was",
            "tests.test_geld::test_k1_summe_bleibt still passes unchanged on the new"
            " implementation — keep it as it was"]
    task = {**TASK, "task_type": "change"}

    plain = briefing.worker_briefing(task, PLAN, stage, stage["workers"][0])
    assert briefing.PREVIOUS_EXECUTION_HEADING not in plain

    for compact in (False, True):
        text = briefing.worker_briefing(task, PLAN, stage, stage["workers"][0],
                                        previous_execution=said, compact=compact)
        section = text[text.index(briefing.PREVIOUS_EXECUTION_HEADING):]
        assert briefing.PREVIOUS_EXECUTION_NOTE in section
        assert all(f"- {sentence}" in section for sentence in said)
    # It stands before the report of this execution's own previous attempt.
    both = briefing.worker_briefing(task, PLAN, stage, stage["workers"][0],
                                    previous_execution=said, failure="gate: red\n")
    assert both.index(briefing.PREVIOUS_EXECUTION_HEADING) < both.index(
        "## Previous attempt")
    # The implementation Worker cannot change a frozen test: it is not told.
    later = PLAN["stages"][1]
    assert briefing.PREVIOUS_EXECUTION_HEADING not in briefing.worker_briefing(
        task, PLAN, later, later["workers"][0], previous_execution=said)


def test_the_note_on_what_the_proof_run_refused_is_true_of_every_refusal_under_it():
    """The proof run refuses a retired test that did not fail, unchanged, on the
    finished implementation — and a removed test that failed on the base
    commit already, however it ended there: its failing proves nothing, and
    such a test is never removed. The note above the sentences says both, so
    that it is true of each sentence it stands above."""
    from agentctl import matrix
    note = briefing.PREVIOUS_EXECUTION_NOTE
    for said in ("the proof run refused it", "did not fail, unchanged, on the finished"
                 " implementation", "already failed before the Task was removed",
                 "never done", "do with each test what its sentence says"):
        assert said in note, said
    removed = {"test": "tests.test_readme::test_k6_vertrag_unveraendert",
               "how": "removed", "base": "failure", "end": "assertion",
               "stubbed": False}
    passing = {"test": "tests.test_geld::test_k1_summe_bleibt", "how": "changed",
               "base": "passed", "end": "passed", "stubbed": False}
    said = matrix.proof_problems([removed, passing], {}, quote=False)
    assert len(said) == 2
    stage = PLAN["stages"][0]
    text = briefing.worker_briefing({**TASK, "task_type": "change"}, PLAN, stage,
                                    stage["workers"][0], previous_execution=said)
    section = text[text.index(briefing.PREVIOUS_EXECUTION_HEADING):]
    assert section.index(note) < min(section.index(f"- {sentence}") for sentence in said)


def _refused(count: int) -> list:
    return [f"tests.test_geld::test_k{number}_eine_regel_die_bleibt still passes"
            f" unchanged on the new implementation — keep it as it was"
            for number in range(count)]


def _previous_execution(text: str) -> list:
    """The list items under the heading, as the briefing carries them."""
    section = text[text.index(briefing.PREVIOUS_EXECUTION_HEADING):]
    section = section.split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("- ")]


def test_the_full_briefing_carries_a_stated_number_of_the_gates_sentences():
    """However many tests the proof run refused, the briefing carries the
    first of the gate's sentences, says how many more there are and where all
    of them stand."""
    stage = PLAN["stages"][0]
    task = {**TASK, "task_type": "change"}
    limit = briefing.PREVIOUS_EXECUTION_SENTENCES
    assert limit == 20

    few = _previous_execution(briefing.worker_briefing(
        task, PLAN, stage, stage["workers"][0], previous_execution=_refused(limit)))
    assert few == [f"- {sentence}" for sentence in _refused(limit)]

    many = _previous_execution(briefing.worker_briefing(
        task, PLAN, stage, stage["workers"][0], previous_execution=_refused(limit + 7)))
    assert many[:limit] == [f"- {sentence}" for sentence in _refused(limit)]
    assert many[limit:] == ["- … and 7 more: the Failure Report of that execution"
                            " holds them all."]


def test_the_compact_briefing_cuts_the_gates_sentences_at_a_line():
    """Within the compact form's bound, and no sentence — and so no test's
    name — cut in the middle: whole sentences, then how many more there are."""
    stage = PLAN["stages"][0]
    task = {**TASK, "task_type": "change"}
    said = _refused(40)

    items = _previous_execution(briefing.worker_briefing(
        task, PLAN, stage, stage["workers"][0], previous_execution=said, compact=True))

    kept = len(items) - 1
    assert 0 < kept < briefing.PREVIOUS_EXECUTION_SENTENCES
    assert items[:kept] == [f"- {sentence}" for sentence in said[:kept]]
    assert items[-1] == (f"- … and {40 - kept} more: the Failure Report of that"
                         f" execution holds them all.")
    assert len("\n".join(items)) <= briefing.COMPACT_FAILURE_CHARS
    assert "chars elided" not in "\n".join(items)
    # One more whole sentence would not have fitted.
    assert len("\n".join([*items[:kept], f"- {said[kept]}", items[-1]])) > \
        briefing.COMPACT_FAILURE_CHARS
    # A few short sentences are carried whole, with no word of more.
    assert _previous_execution(briefing.worker_briefing(
        task, PLAN, stage, stage["workers"][0], previous_execution=said[:3],
        compact=True)) == [f"- {sentence}" for sentence in said[:3]]


# --- How a test Worker changes a file it did not create -------------------------


def test_a_test_worker_is_told_to_edit_a_passage_and_to_create_with_write_file():
    """Beside the note about the tests already there: a Worker that rewrites a
    whole test file to add one test can drop or rename the others; an edit of a
    passage leaves the tests around it as they were."""
    text = _briefing(0)
    assert briefing.EDIT_NOTE in text
    assert f"{briefing.EXISTING_TESTS_NOTE} {briefing.EDIT_NOTE}" in text
    for said in ("`edit_file`", "`write_file`", "new file", "as they were"):
        assert said in briefing.EDIT_NOTE, said
    assert briefing.EDIT_NOTE not in _briefing(1)
    assert briefing.EDIT_NOTE not in _briefing(2)


def test_a_test_worker_whose_profile_lacks_edit_file_is_not_told_to_use_it():
    """A custom profile a human approved before the tool existed keeps the
    tools it has; its Worker is not sent to a tool the loop would refuse."""
    narrow = _profile(allowed_tools=["read_file", "write_file", "list_dir", "run"])
    assert briefing.EDIT_NOTE not in _briefing(0, profile=narrow)
    assert briefing.EXISTING_TESTS_NOTE in _briefing(0, profile=narrow)
    wide = _profile(allowed_tools=["read_file", "edit_file", "write_file"])
    assert briefing.EDIT_NOTE in _briefing(0, profile=wide)


def test_a_test_worker_writes_a_test_as_for_finished_code_and_catches_no_error():
    """A test that crashes before the implementation exists is red: the notes
    no longer tell a Worker to catch an error and call `pytest.fail`, which the
    blind review of 2026-12-09 marked down as hard to read."""
    for note in (briefing.ASSERTION_NOTE, briefing.ASSERTION_NOTE_STUBBED):
        assert "as you would for finished code" in note
        assert "must fail now" in note
        assert "passes or is skipped now is refused" in note
        assert "pytest.fail" not in note and "catch" not in note
        assert "at an assertion" not in note
    # The advice against wrapping imports stays where the stub proves red.
    assert "do not wrap imports" in briefing.ASSERTION_NOTE_STUBBED
