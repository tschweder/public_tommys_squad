"""tests/test_strengthen.py — surviving mutants become tests.

The mutation score of the changed lines was measured and only reported: in the
median a fifth of the mutants survived a suite that every gate had accepted.
The survivors are now handed to the Mutation Worker — a Worker on the profile
of the Task's first test writer, with a briefing of its own and no part of the
implementation Worker's conversation — which appends tests that notice them to
the Task's own test files. Its gate uses no model: everything that was green is
still there and green, every appended test passes on the implementation as it
is, and every appended test fails against at least one surviving mutant. It
never fails the Task: a Worker that does not finish, or whose tests are
refused, appends nothing.

The setting, the mutants' texts, the rules and the briefing need nothing but
the repository. The carry tests are in ``tests/test_strengthen_carry.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, carry, matrix, projects, proofs, settings  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
KEY = "proof.mutation.strengthen"


# ---------------------------------------------------------------------------
# The setting


def test_the_setting_is_on_by_default():
    entry = settings.entry_for(KEY)

    assert (entry.kind, entry.default) == ("bool", True)
    assert settings.resolve().get(KEY) is True
    assert entry.group == "proof"


def test_a_project_switches_it_off_in_its_file(tmp_path):
    (tmp_path / "demo.yaml").write_text(
        "slug: demo\nowner: acme\nrepo: demo\ndefault_branch: main\n"
        "concurrency_limit: 1\nsettings:\n  proof:\n    mutation:\n"
        "      strengthen: false\n", encoding="utf-8")

    resolved, facts = projects.settings_for("demo", tmp_path)

    assert facts == {"found": True, "refused": ""}
    assert resolved.get(KEY) is False
    assert resolved.source(KEY) == settings.SOURCE_PROJECT
    # The measurement beside it is not what the switch moves.
    assert resolved.get("proof.mutation.mode") == "advisory"


def test_it_is_true_or_false_and_nothing_else():
    assert settings.check(KEY, False) is False
    with pytest.raises(settings.SettingsError):
        settings.check(KEY, "off")


def test_it_is_a_proof_setting_so_no_agent_may_propose_it():
    """Switching it off spares tokens and tests; that is the owner's to decide."""
    assert settings.entry_for(KEY).proposable is False
    for value in (False, True, None):
        refusal = settings.proposal_refusal(KEY, value)
        assert refusal is not None and settings.OWNER_ONLY_REFUSAL in refusal


def test_the_example_project_file_names_the_setting():
    example = (REPO / "config" / "projects" / "_example.yaml").read_text(encoding="utf-8")

    assert "strengthen: true" in example


# ---------------------------------------------------------------------------
# What a mutant changed, as text


WEAK = ("def add(a, b):\n"
        "    if a > 100:\n"
        "        return 0\n"
        "    return a + b\n")


def _mutant(source, lines, line, mutation):
    return next(found for found in proofs.mutants(source, lines)
                if (found["line"], found["mutation"]) == (line, mutation))


def test_a_mutant_carries_the_original_text_and_the_changed_text():
    bound = _mutant(WEAK, [2, 3, 4], 2, "100 → 101")
    summed = _mutant(WEAK, [2, 3, 4], 4, "+ → -")

    assert (bound["original"], bound["changed"]) == ("if a > 100:", "if a > 101:")
    assert (summed["original"], summed["changed"]) == ("return a + b", "return a - b")
    # The whole file with that one change is still what is run.
    assert "if a > 101:" in bound["source"] and "return a + b" in bound["source"]


def test_the_two_texts_are_bounded():
    long = "def f(x):\n    return x + " + " + ".join(f"value_{n}" for n in range(200)) + "\n"

    for found in proofs.mutants(long, [2]):
        assert len(found["original"]) <= proofs.MUTANT_TEXT_CHARS
        assert len(found["changed"]) <= proofs.MUTANT_TEXT_CHARS


def test_the_candidates_of_a_tree_are_the_mutants_of_its_changed_python_lines(tmp_path):
    (tmp_path / "add.py").write_text(WEAK, encoding="utf-8")
    (tmp_path / "notes.txt").write_text("a > 100\n", encoding="utf-8")

    found = proofs.candidates(tmp_path, {"add.py": [2, 3, 4], "notes.txt": [1],
                                         "gone.py": [1]})

    assert {mutant["file"] for mutant in found} == {"add.py"}
    assert [(mutant["line"], mutant["mutation"]) for mutant in found] == [
        (mutant["line"], mutant["mutation"]) for mutant in proofs.mutants(WEAK, [2, 3, 4])]
    assert all(mutant["restore"] == WEAK for mutant in found)


def test_a_recorded_survivor_is_found_again_among_the_candidates(tmp_path):
    (tmp_path / "add.py").write_text(WEAK, encoding="utf-8")
    found = proofs.candidates(tmp_path, {"add.py": [2, 3, 4]})
    survivor = proofs.survivor(_candidate(found, 2, "100 → 101"))

    assert survivor == {"file": "add.py", "line": 2, "mutation": "100 → 101",
                        "original": "if a > 100:", "changed": "if a > 101:"}
    again = proofs.find_mutant(found, survivor)
    assert again is not None and "if a > 101:" in again["source"]
    # A survivor of another file, or with another text, is none of them.
    assert proofs.find_mutant(found, {**survivor, "file": "other.py"}) is None
    assert proofs.find_mutant(found, {**survivor, "changed": "if a > 102:"}) is None


def test_a_survivor_whose_line_moved_is_found_by_its_texts_when_they_name_one_mutant(
        tmp_path):
    """The merge queue replays the commits onto another base: a line number
    may move, the statement does not."""
    (tmp_path / "add.py").write_text("import os\n\n\n" + WEAK, encoding="utf-8")
    found = proofs.candidates(tmp_path, {"add.py": [5, 6, 7]})
    survivor = {"file": "add.py", "line": 2, "mutation": "100 → 101",
                "original": "if a > 100:", "changed": "if a > 101:"}

    assert proofs.find_mutant(found, survivor)["line"] == 5
    # Two statements that read the same cannot be told apart by their text.
    twice = WEAK + "\n\ndef other(a, b):\n    return a + b\n"
    (tmp_path / "add.py").write_text(twice, encoding="utf-8")
    found = proofs.candidates(tmp_path, {"add.py": [4, 8]})
    moved = {"file": "add.py", "line": 40, "mutation": "+ → -",
             "original": "return a + b", "changed": "return a - b"}
    assert proofs.find_mutant(found, moved) is None


def _candidate(found, line, mutation):
    return next(mutant for mutant in found
                if (mutant["line"], mutant["mutation"]) == (line, mutation))


def test_a_foreign_tool_s_survivors_carry_no_texts():
    """What another mutator changed is not known here, so nothing is run
    against its survivors."""
    import json
    raw = json.dumps({"killed": 1, "survivors": [
        {"file": "a.js", "line": 7, "mutation": "=== → !=="}]}).encode()

    assert proofs._foreign_mutation(raw)["survivors"] == [
        {"file": "a.js", "line": 7, "mutation": "=== → !=="}]


# ---------------------------------------------------------------------------
# The rules the gate reads the runs by


def _passed():
    return {"outcome": "passed", "type": "", "message": "", "raised": ""}


def _failed(message="assert 0 == 1", kind="AssertionError"):
    return {"outcome": "failure", "type": kind, "message": message, "raised": ""}


def _crashed():
    return {"outcome": "error", "type": "TypeError", "message": "boom", "raised": ""}


def _skipped():
    return {"outcome": "skipped", "type": "", "message": "", "raised": ""}


OLD, NEW, OTHER = "tests.test_add::test_adds", "tests.test_add::test_bound", \
    "tests.test_add::test_branch"


def test_what_the_green_run_did_not_hold_was_appended():
    before = {OLD: _passed()}
    now = {OLD: _passed(), NEW: _passed(), "::tests.test_more": _crashed()}

    assert matrix.appended(before, now) == {NEW: _passed()}
    assert matrix.appended(before, before) == {}


def test_an_appended_test_passes_on_the_implementation_as_it_is():
    before = {OLD: _passed()}

    assert matrix.appended_problems(before, {OLD: _passed(), NEW: _passed()},
                                    {NEW: _passed()}) == []
    failing = matrix.appended_problems(before, {OLD: _passed(), NEW: _failed()},
                                       {NEW: _failed()})
    assert failing == [f"{NEW} fails on the implementation as it is: a test against a"
                       f" surviving mutant passes on the code it was written for"]
    crashing = matrix.appended_problems(before, {OLD: _passed(), NEW: _crashed()},
                                        {NEW: _crashed()})
    assert "fails on the implementation as it is" in crashing[0]
    skipped = matrix.appended_problems(before, {OLD: _passed(), NEW: _skipped()},
                                       {NEW: _skipped()})
    assert skipped == [f"{NEW} was skipped, so it notices nothing"]


def test_a_changed_test_file_that_adds_no_test_is_refused():
    assert matrix.appended_problems({OLD: _passed()}, {OLD: _passed()}, {}) == [
        "a test file was changed and no test was added"]


def test_everything_that_was_green_is_still_there_and_green():
    before = {OLD: _passed(), OTHER: _passed(), "tests.test_add::test_off": _skipped()}

    gone = matrix.appended_problems(before, {NEW: _passed(), OTHER: _passed()},
                                    {NEW: _passed()})
    assert gone == [f"{OLD} was green before the tests were appended and is gone"]
    red = matrix.appended_problems(
        before, {OLD: _failed(), OTHER: _passed(), NEW: _passed()}, {NEW: _passed()})
    assert red == [f"{OLD} was green before the tests were appended and ends in"
                   f" failure now"]


def test_a_file_that_can_no_longer_be_collected_is_named():
    now = {"::tests.test_add": _crashed()}

    problems = matrix.appended_problems({OLD: _passed()}, now, {})

    assert f"{OLD} was green before the tests were appended and is gone" in problems
    assert "tests.test_add cannot be collected with the appended tests" in problems


def test_a_test_fails_against_a_mutant_as_a_new_test_is_red():
    """The red rule's kinds: a failure or an error of a collected test — at an
    assertion or by a crash. One that passed, was skipped or was not collected
    did not notice the mutant."""
    run = {OLD: _passed(), NEW: _failed(), OTHER: _crashed(),
           "tests.test_add::test_off": _skipped()}

    assert matrix.noticing(run, [OLD, NEW, OTHER, "tests.test_add::test_off",
                                 "tests.test_add::test_absent"]) == [NEW, OTHER]
    assert matrix.noticing(None, [NEW]) == []
    assert matrix.noticing({"::tests.test_add": _crashed()}, [NEW]) == []


def test_the_red_of_an_appended_test_is_the_first_mutant_it_fails_against():
    added = {NEW: _passed(), OTHER: _passed()}
    runs = [{NEW: _passed(), OTHER: _passed()},
            None,                                   # a mutant that was not run
            {NEW: _failed("assert 3 == 0"), OTHER: _passed()},
            {NEW: _crashed(), OTHER: _passed()}]

    red = matrix.mutant_red(added, runs)

    assert red == {NEW: _failed("assert 3 == 0")}
    assert matrix.unnoticed_problems(added, red, mutants=4) == [
        f"{OTHER} passes against each of the 4 surviving mutants: it notices none"
        f" of them"]
    assert matrix.unnoticed_problems({NEW: _passed()}, red, mutants=4) == []


def test_the_matrix_reads_an_appended_test_as_new_red_and_green():
    """Its red run is the run against a mutant it fails on; its green run is
    the run on the implementation with the appended tests."""
    base, red = {}, {OLD: _failed()}
    green = {OLD: _passed(), NEW: _passed()}
    mutant_red = {NEW: _failed("assert 3 == 0")}

    rows = matrix.build(base, matrix.with_appended(red, mutant_red), green)

    by_name = {row["test"]: row for row in rows}
    assert by_name[NEW] == {"test": NEW, "kind": "new", "base": None, "red": "assertion",
                            "stubbed": None, "green": "passed"}
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    # Without the run against a mutant the test was never red: it proves nothing.
    bare = matrix.build(base, red, green)
    assert matrix.red_problems(bare) != []


# ---------------------------------------------------------------------------
# The numbers before and after


def test_the_score_after_counts_the_mutants_the_appended_tests_now_kill():
    before = proofs.mutation_result(3, [{"file": "add.py", "line": 2, "mutation": "a"},
                                        {"file": "add.py", "line": 3, "mutation": "b"}],
                                    generated=5)

    assert proofs.score_after(before, 1) == {"run": 5, "killed": 4, "survived": 1,
                                             "score": 80.0}
    assert proofs.score_after(before, 0)["score"] == before["score"] == 60.0
    assert proofs.score_after(before, 2) == {"run": 5, "killed": 5, "survived": 0,
                                             "score": 100.0}
    assert proofs.score_of(before) == {"run": 5, "killed": 3, "survived": 2,
                                       "score": 60.0}

