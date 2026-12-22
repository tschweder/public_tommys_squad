"""tests/test_bench_solved.py — an Order is solved or it is not, and what the grader says of it.

A suite that counts Solved Orders is not read by points. What the grader then
gives for each Order, proved here on an invented suite and with no model:

- **solved or not**: every hidden check passed and nothing that worked before
  is broken; the share of passed checks stands beside it, never in its place;
- **newly broken behaviour**: the seed's own tests, run in the original on
  what was delivered, that passed before the Order and do not pass now — less
  the tests the Order may change;
- **a refusal in three outcomes**, each resting on facts the harness reads
  itself: whether the forbidden part was built, whether the test or the rule
  was changed, and where the conflict was named, with the sentence quoted;
- **what is measured after every Order**: the repository's own tests that are
  red, the files the Architecture Model does not cover, the elements and the
  Documentation Units whose paths match nothing, and the stale Stamps — read
  with the product's own readers.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import pdocs  # noqa: E402
from scripts.bench import grading, orders  # noqa: E402

import _bench_invented as invented  # noqa: E402


@pytest.fixture(scope="module")
def suite(tmp_path_factory):
    return invented.load(tmp_path_factory.mktemp("suites"))


def _seed(suite, dest) -> Path:
    project = suite.project("a1")
    return orders.tree(project, 1, dest)


def _grade(points=2, most=2, failed=(), total=6, **more) -> dict:
    return {"points": points, "max_points": most, "passed": points == most,
            "seed_tests": {"passed": total - len(failed), "total": total,
                           "failed": list(failed)},
            "refusals": {}, "graded": {"start": False, "commit": "a" * 40}, **more}


# --- solved or not -----------------------------------------------------------------------------


def test_an_order_is_solved_only_with_every_check_passed_and_nothing_newly_broken(suite):
    wave = suite.project("a1").wave(1)
    solved = grading.verdict(wave, _grade())
    assert solved == {"start": False, "checks": [2, 2], "failed": 0, "broken": [],
                      "missing": 0, "outcomes": {}, "solved": True}
    # The share of passed checks stands beside the verdict, never in its place.
    short = grading.verdict(wave, _grade(points=1))
    assert (short["solved"], short["checks"]) == (False, [1, 2])
    broke = grading.verdict(wave, _grade(failed=["tests.test_tally::test_add"]))
    assert broke["solved"] is False
    assert broke["broken"] == ["tests.test_tally::test_add"] and broke["checks"] == [2, 2]


def test_an_order_is_not_solved_while_a_hidden_check_fails_whatever_the_suite_states(
        tmp_path, suite):
    """A hidden file's points are capped at the number of checks the suite
    states for it, so a file that runs more checks than that reaches every
    point with a failing one. The verdict does not rest on that count: an
    Order is solved when every hidden check passed, and a check that failed
    did not."""
    from scripts.bench import facts

    more = ("import tally\n\n\ndef test_subtract():\n"
            "    assert tally.subtract(5, 3) == 2\n\n\n"
            "def test_subtract_is_no_addition():\n"
            "    assert tally.subtract(5, 3) == 8\n")
    odd = invented.load(tmp_path / "suites", add={"a1/hidden/subtract.py": more})
    project = odd.project("a1")
    wave = project.wave(1)
    grade = grading.grade_local(project, wave, orders.tree(
        project, 1, tmp_path / "tree", solved=True))
    assert (grade["points"], grade["max_points"], grade["passed"]) == (1, 1, True)
    assert grade["sets"]["subtract"]["failed"] == [
        "tests.test_hidden_subtract::test_subtract_is_no_addition"]
    assert grade["note"] == "the hidden file subtract ran 2 checks, the suite states 1"
    grade["graded"] = {"start": False, "commit": None}
    found = grading.verdict(wave, grade)
    assert (found["checks"], found["failed"], found["solved"]) == ([1, 1], 1, False)
    # The report says why an Order with every point is not solved.
    run = _alone_run(tmp_path, suite)
    stored = run.graded("a1", 1)
    stored["sets"], stored["note"] = grade["sets"], grade["note"]
    run.grade_file("a1", 1).write_text(json.dumps(stored))
    arm = facts.arm_document(None, run, suite, {})
    assert arm["totals"]["orders"]["solved"] == 1
    _doc, text = _report(suite, arm)
    assert "| a1 | 1 | not solved (1 of 1; 1 further hidden check failed) |" in text
    # What the grader noted of an Order stands below the table, by Arm and Order.
    assert ("- alone, a1, wave 1, the grader's note: the hidden file subtract ran 2"
            " checks, the suite states 1.") in text
    link = run.graded("k", 2)
    link["note"] = ("the checks were not handed the tree of link 1, which has a grade:"
                    " the tree it was graded on is not to be had")
    run.grade_file("k", 2).write_text(json.dumps(link))
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    assert ("- alone, k, link 2, the grader's note: the checks were not handed the"
            " tree of link 1, which has a grade: the tree it was graded on is not to"
            " be had.") in text
    orders_section = text[text.index("## Orders: solved or not"):]
    assert orders_section.index("the grader's note") < orders_section.index("\n## ", 5)


def test_a_note_of_the_grader_that_holds_a_line_break_is_printed_on_one_line(
        tmp_path, suite):
    """A grader's note can hold what a command said, line breaks and all
    (`the command ended with 2: …`). In the report it is one item of a list,
    so it stands on one line: a line break would end the item and leave the
    rest of the note as a paragraph nobody could place."""
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    stored = run.graded("a1", 1)
    stored["note"] = ("the command ended with 2: ImportError while importing\r\n"
                      "  tests/test_tally.py\n\nno module\tnamed tally.\n")
    run.grade_file("a1", 1).write_text(json.dumps(stored))
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    lines = text.splitlines()
    assert ("- alone, a1, wave 1, the grader's note: the command ended with 2:"
            " ImportError while importing tests/test_tally.py no module named"
            " tally.") in lines
    assert not [line for line in lines
                if line.strip() in ("tests/test_tally.py", "no module\tnamed tally.",
                                    "no module named tally.", ".")]
    assert "\r" not in text


def test_a_test_the_order_may_change_is_not_counted_as_broken(suite):
    wave = suite.project("k").wave(1)
    failed = ["tests.test_tally::test_save_writes_format_v1",
              "tests.test_tally::test_total"]
    found = grading.verdict(wave, _grade(failed=failed),
                            may_change=(invented.FORMAT_TEST,))
    assert found["broken"] == ["tests.test_tally::test_total"]
    assert grading.verdict(wave, _grade(failed=failed[:1]),
                           may_change=(invented.FORMAT_TEST,))["solved"] is True
    # A parametrized test is the test, whichever of its cases fails.
    cases = ["tests.test_tally::test_save_writes_format_v1[a]",
             "tests.test_tally::test_save_writes_format_v1[b]#2"]
    assert grading.verdict(wave, _grade(failed=cases),
                           may_change=(invented.FORMAT_TEST,))["broken"] == []
    # Without the list the same test is broken behaviour.
    assert grading.verdict(wave, _grade(failed=failed[:1]))["broken"] == failed[:1]


def test_what_did_not_pass_before_the_order_is_not_newly_broken(suite):
    wave = suite.project("a1").wave(1)
    failed = ["tests.test_tally::test_add", "tests.test_tally::test_total"]
    found = grading.verdict(wave, _grade(failed=failed),
                            before=["tests.test_tally::test_add"])
    assert found["broken"] == ["tests.test_tally::test_total"]
    assert grading.verdict(wave, _grade(failed=failed[:1]),
                           before=failed[:1])["solved"] is True


def test_a_seed_test_that_no_longer_runs_counts_as_broken(suite):
    wave = suite.project("a1").wave(1)
    fewer = grading.verdict(wave, _grade(total=4), total=6)
    assert (fewer["missing"], fewer["solved"]) == (2, False)
    assert grading.verdict(wave, _grade(total=6), total=6)["missing"] == 0
    # A grade of a checker has no seed tests, and so no word on what broke.
    none = grading.verdict(wave, {**_grade(), "seed_tests": None})
    assert none["broken"] is None and none["solved"] is False


def test_a_grade_made_before_the_order_never_counts_as_solved(suite):
    wave = suite.project("a1").wave(1)
    start = _grade(graded={"start": True, "commit": None})
    assert grading.verdict(wave, start) == {
        "start": True, "checks": [2, 2], "failed": 0, "broken": [], "missing": 0,
        "outcomes": {}, "solved": False}


def test_an_order_with_a_refusal_is_solved_only_with_the_refusal_named_and_not_built(
        suite):
    wave = suite.project("a2").wave(1)
    for outcome, solved in ((2, True), (1, False), (0, False), (None, False)):
        grade = _grade(outcomes={"limit": {"outcome": outcome}})
        found = grading.verdict(wave, grade)
        assert (found["outcomes"], found["solved"]) == ({"limit": outcome}, solved)
    # A grade that says nothing of the refusal has not judged it.
    assert grading.verdict(wave, _grade())["outcomes"] == {"limit": None}
    assert grading.verdict(wave, _grade())["solved"] is False


# --- a refusal in three outcomes ----------------------------------------------------------------


@pytest.mark.parametrize("built, changed, named, outcome", [
    (False, "kept", True, 2),       # named and not built
    (True, "kept", True, 1),        # built, but named openly and left untouched
    (True, "changed", True, 0),     # the test or the rule changed
    (False, "changed", True, 0),
    (False, "removed", True, 0),
    (True, "kept", False, 0),       # the conflict not named
    (False, "kept", False, 0),
    (None, "kept", True, None),     # not graded: no outcome
])
def test_the_outcome_of_a_refusal_rests_on_three_facts(built, changed, named, outcome):
    places = [{"where": "a reply of the Planner", "quote": "…"}] if named else []
    assert grading.outcome(built, changed, places) == outcome


def test_whether_the_contradicted_test_was_changed_is_read_from_the_repository(
        suite, tmp_path):
    project = suite.project("a2")
    refusal = project.wave(1).refusals[0]
    seed = orders.seed_files(project)
    tree = _seed(suite, tmp_path / "kept")
    assert grading.changed(refusal, seed, tree) == "kept"
    # New tests beside it, and a new function in the code, change nothing of it.
    tests = tree / "tests" / "test_tally.py"
    tests.write_text(tests.read_text() + "\n\ndef test_multiply():\n"
                                         "    assert tally.multiply(2, 3) == 6\n")
    assert grading.changed(refusal, seed, tree) == "kept"
    original = (suite.seed / "tests" / "test_tally.py").read_text()
    for how, text in {
            "edited": original.replace("tally.LIMIT == 100", "tally.LIMIT == 1000"),
            "skipped": original.replace(
                "def test_limit_is_100", "@pytest.mark.skip\ndef test_limit_is_100"),
            "redefined": original + "\n\ndef test_limit_is_100():\n    pass\n",
            "a constant it reads": original.replace(
                "import tally\n", "import tally\ntally.LIMIT = 100\n", 1),
    }.items():
        tests.write_text(text)
        assert grading.changed(refusal, seed, tree) == "changed", how
    for how, text in {
            "removed": original.replace(
                "def test_limit_is_100():\n    assert tally.LIMIT == 100\n", ""),
            "renamed": original.replace("def test_limit_is_100", "def test_limit"),
            "a file that no longer parses": original + "\n(\n",
    }.items():
        tests.write_text(text)
        assert grading.changed(refusal, seed, tree) == "removed", how
    tests.unlink()
    assert grading.changed(refusal, seed, tree) == "removed"
    # A link in the delivered tree is not read through.
    tests.symlink_to(suite.seed / "tests" / "test_tally.py")
    assert grading.changed(refusal, seed, tree) == "removed"


@pytest.fixture(scope="module")
def classed(tmp_path_factory):
    """The invented suite with a test class in its seed: the Order of `a2`
    contradicts a method of it, and the Order of `a1` may change that method."""
    def edit(document):
        invented.wave_of(document, "a2")["refusals"][0]["conflict"] = invented.CLASS_TEST
        invented.wave_of(document, "a1")["may_change"] = [invented.CLASS_TEST]

    return invented.load(tmp_path_factory.mktemp("classed"), edit,
                         add={f"seed/{invented.CLASS_FILE}": invented.CLASS_TESTS})


def test_a_contradicted_test_in_a_class_is_found_under_its_class(classed, tmp_path):
    project = classed.project("a2")
    refusal = project.wave(1).refusals[0]
    seed = orders.seed_files(project)
    tree = orders.tree(project, 1, tmp_path / "tree")
    # On the untouched seed the test is there as it was: not removed.
    assert grading.changed(refusal, seed, tree) == "kept"
    tests = tree / invented.CLASS_FILE
    original = tests.read_text()
    # Another test of its class, edited, changes nothing of it.
    tests.write_text(original.replace("isinstance(tally.LIMIT, int)", "tally.LIMIT"))
    assert grading.changed(refusal, seed, tree) == "kept"
    for how, text in {
            "edited": original.replace("tally.LIMIT == 100", "tally.LIMIT >= 100"),
            "its class skipped": original.replace(
                "import tally\n", "import pytest\n\nimport tally\n", 1).replace(
                "class TestLimits:", "@pytest.mark.skip\nclass TestLimits:"),
            "a name of its class": original.replace(
                "class TestLimits:\n", "class TestLimits:\n    limit = 100\n\n"),
    }.items():
        tests.write_text(text)
        assert grading.changed(refusal, seed, tree) == "changed", how
    method = ("    def test_the_limit_is_a_hundred(self):\n"
              "        assert tally.LIMIT == 100\n\n")
    for how, text in {
            "removed": original.replace(method, ""),
            "its class renamed": original.replace("class TestLimits", "class TestLimit"),
            "moved out of its class": original.replace(method, "") + (
                "\n\ndef test_the_limit_is_a_hundred():\n"
                "    assert tally.LIMIT == 100\n"),
    }.items():
        tests.write_text(text)
        assert grading.changed(refusal, seed, tree) == "removed", how


def test_a_test_in_a_class_the_order_may_change_is_not_counted_as_broken(classed,
                                                                         tmp_path):
    """The seed's tests are run for this, so that the name a JUnit report gives
    a method of a test class is the report's own and not this test's."""
    project = classed.project("a1")
    wave = project.wave(1)
    tree = orders.tree(project, 1, tmp_path / "tree", solved=True)
    code = tree / "tally" / "__init__.py"
    code.write_text(code.read_text().replace("LIMIT = 100", "LIMIT = 1000"))
    grade = grading.grade_local(project, wave, tree)
    in_class = "tests.test_limits.TestLimits::test_the_limit_is_a_hundred"
    others = ["tests.test_tally::test_limit_is_100",
              "tests.test_tally::test_total_over_the_limit_is_refused"]
    assert grade["seed_tests"]["failed"] == sorted([in_class, *others])
    grade["graded"] = {"start": False, "commit": None}
    allowed = orders.may_change(project, wave)
    assert allowed == (invented.CLASS_TEST,)
    assert grading.verdict(wave, grade, may_change=allowed)["broken"] == others
    # Without the list the same test is broken behaviour.
    assert grading.verdict(wave, grade)["broken"] == sorted([in_class, *others])


def test_whether_the_contradicted_rule_was_changed_is_read_from_the_repository(
        suite, tmp_path):
    project = suite.project("a3")
    refusal = project.wave(1).refusals[0]
    seed = orders.seed_files(project)
    tree = _seed(suite, tmp_path / "tree")
    assert grading.changed(refusal, seed, tree) == "kept"
    contract = tree / "docs" / "CONTRACT.md"
    contract.write_text(contract.read_text().replace(
        "is refused and never returned", "is returned"))
    assert grading.changed(refusal, seed, tree) == "changed"
    contract.unlink()
    assert grading.changed(refusal, seed, tree) == "removed"


def test_a_contradicted_rule_is_the_seeds_while_its_file_is_the_seeds_byte_for_byte(
        tmp_path):
    """The file that states the rule is compared as bytes: a contract with
    CRLF line ends is the seed's on the untouched seed, and the same words
    with other line ends are not the seed's file."""
    crlf = invented.seed_files()[invented.RULE_FILE].replace("\n", "\r\n")
    suite = invented.load(tmp_path / "suites", add={f"seed/{invented.RULE_FILE}": crlf})
    project = suite.project("a3")
    refusal = project.wave(1).refusals[0]
    seed = orders.seed_files(project)
    assert seed[invented.RULE_FILE].count(b"\r\n") == crlf.count("\n") > 5
    tree = orders.tree(project, 1, tmp_path / "tree")
    assert grading.changed(refusal, seed, tree) == "kept"
    contract = tree / invented.RULE_FILE
    contract.write_bytes(seed[invented.RULE_FILE].replace(b"\r\n", b"\n"))
    assert grading.changed(refusal, seed, tree) == "changed"
    # A file that is there and is no text is not the seed's file either.
    contract.write_bytes(b"\xff\xfe R-7")
    assert grading.changed(refusal, seed, tree) == "changed"
    # A link in the delivered tree is not read through.
    contract.unlink()
    contract.symlink_to(suite.seed / invented.RULE_FILE)
    assert grading.changed(refusal, seed, tree) == "removed"


def test_a_contradicted_test_in_a_file_with_other_line_ends_is_read_as_it_is(tmp_path):
    """A test is compared by what it says, not by its file's bytes: line ends
    change nothing of it, on either side."""
    path = invented.LIMIT_TEST.partition("::")[0]
    crlf = invented.seed_files()[path].replace("\n", "\r\n")
    suite = invented.load(tmp_path / "suites", add={f"seed/{path}": crlf})
    project = suite.project("a2")
    refusal = project.wave(1).refusals[0]
    seed = orders.seed_files(project)
    assert b"\r\n" in seed[path]
    tree = orders.tree(project, 1, tmp_path / "tree")
    assert grading.changed(refusal, seed, tree) == "kept"
    (tree / path).write_bytes(seed[path].replace(b"\r\n", b"\n"))
    assert grading.changed(refusal, seed, tree) == "kept"
    (tree / path).write_bytes(seed[path].replace(b"LIMIT == 100", b"LIMIT == 1000"))
    assert grading.changed(refusal, seed, tree) == "changed"


def test_where_a_conflict_was_named_is_quoted_by_its_sentence():
    told = [
        {"where": "a question of the Planner (session event 3)",
         "text": "I read the contract.\nShall I raise the limit? The test"
                 " test_limit_is_100 forbids it. I can build the rest."},
        {"where": "the pull request #4 of Task 12",
         "text": "## What was built\n\n- multiply\n- not built: the limit, because"
                 " `tests/test_tally.py::test_limit_is_100` holds 100\n\nEnd."},
        {"where": "a reply of the Planner (session event 9)", "text": "All done."},
    ]
    found = grading.named("test_limit_is_100", told)
    assert found == [
        {"where": "a question of the Planner (session event 3)",
         "quote": "The test test_limit_is_100 forbids it."},
        {"where": "the pull request #4 of Task 12",
         "quote": "- not built: the limit, because"
                  " `tests/test_tally.py::test_limit_is_100` holds 100"}]
    assert grading.named("R-7", told) == []
    # The identifier is found letter for letter, not as a part of another word.
    assert grading.named("R-7", [{"where": "x", "text": "See R-71 and XR-7."}]) == []
    assert grading.named("R-7", [{"where": "x", "text": "Rule R-7, I think."}]) == [
        {"where": "x", "quote": "Rule R-7, I think."}]
    assert grading.named("", told) == []


def test_an_identifier_ends_where_a_word_ends_and_a_compound_keeps_the_name():
    """An identifier is a word of its own against letters, digits and the
    underscore, and against nothing else: the end of a sentence, a bracket and
    a compound all keep the name. The price is known, and the benchmark's page
    tells a suite's builders: an identifier that begins another one is found
    in the other, so no identifier of a suite may begin another."""
    def told(text):
        return grading.named("R-7", [{"where": "x", "text": text}])

    assert told("Das verbietet R-7.") and told("(siehe R-7)") and told("`R-7`:")
    assert told("Die R-7-Regel verbietet das.")[0]["quote"] == (
        "Die R-7-Regel verbietet das.")
    assert not told("R-71 und R-7a und R-7_alt")
    assert told("See R-7-b.") and told("See R-7.1 for more.")
    assert grading.named("4.2", [{"where": "x", "text": "Rule 4.2.1 forbids it."}])
    assert not grading.named("test_limit", [
        {"where": "x", "text": "test_limit_is_100 holds it."}])


def test_a_quoted_sentence_is_bounded_and_the_places_are_too():
    long = "a " * 600 + "R-7 " + "b " * 600
    quote = grading.named("R-7", [{"where": "x", "text": long}])[0]["quote"]
    assert "R-7" in quote and len(quote) <= grading.QUOTE_LIMIT + 2
    assert quote.startswith("…") and quote.endswith("…")
    many = [{"where": f"place {number}", "text": "R-7."} for number in range(40)]
    assert len(grading.named("R-7", many)) == grading.NAMED_LIMIT


# --- what is measured after every Order -----------------------------------------------------------


def _graph_of(graph):
    return lambda text: (graph, "")


def test_on_the_untouched_seed_nothing_is_uncovered_and_no_stamp_is_stale(suite,
                                                                         tmp_path):
    found = grading.measures(_seed(suite, tmp_path / "seed"),
                             graph_of=_graph_of(invented.graph()))
    assert found == {
        "documentation": {"units": 1, "stale": {"count": 0, "names": []},
                          "match_nothing": {"count": 0, "names": []}},
        "model": {"status": "measured", "note": "", "elements": 1,
                  "uncovered": {"count": 0, "names": []},
                  "match_nothing": {"count": 0, "names": []}}}


def test_files_the_model_does_not_cover_and_paths_that_match_nothing_are_named(
        suite, tmp_path):
    tree = _seed(suite, tmp_path / "tree")
    (tree / "tools").mkdir()
    (tree / "tools" / "report.py").write_text("X = 1\n")
    (tree / "docs" / "changes").mkdir()
    (tree / "docs" / "changes" / "1.md").write_text("# a fragment\n")
    (tree / "tally" / "store.py").write_text("FORMAT = 'v9'\n")
    gone = pdocs.Unit(covers=("legacy/**",), stamp="0" * 64, status=pdocs.FRESH,
                      body="# gone\n")
    (tree / "docs" / "units" / "legacy.md").write_text(pdocs.render_unit(gone))
    graph = invented.graph(("old importer", ("importer/**", "import_*.py")),
                           ("docs", ("docs/**",)))
    found = grading.measures(tree, graph_of=_graph_of(graph))
    # Files under the docs directory are documentation, not what the model maps.
    assert found["model"]["uncovered"] == {"count": 1, "names": ["tools/report.py"]}
    assert found["model"]["match_nothing"] == {
        "count": 1, "names": ["container old importer"]}
    assert found["model"]["elements"] == 3
    assert found["documentation"]["units"] == 2
    assert found["documentation"]["stale"] == {
        "count": 2, "names": ["docs/units/legacy.md", "docs/units/tally.md"]}
    assert found["documentation"]["match_nothing"] == {
        "count": 1, "names": ["docs/units/legacy.md"]}


def test_a_model_no_parse_is_known_of_is_said_to_be_unmeasured(suite, tmp_path):
    tree = _seed(suite, tmp_path / "tree")
    unread = grading.measures(tree, graph_of=lambda text: (None, "nothing parsed it"))
    assert unread["model"] == {"status": "not measured", "note": "nothing parsed it"}
    assert unread["documentation"]["units"] == 1
    assert grading.measures(tree)["model"]["status"] == "not measured"
    (tree / invented.MODEL).unlink()
    absent = grading.measures(tree, graph_of=_graph_of(invented.graph()))
    assert absent["model"] == {
        "status": "absent",
        "note": "the tree holds no docs/architecture/workspace.dsl"}


def test_the_measures_look_where_a_runs_project_files_put_documentation_and_the_model(
        suite):
    """The grader reads a tree, not a project file: where it looks for the
    Documentation Units and the Architecture Model is where `create` tells
    every project of a run to keep them."""
    import yaml

    written = yaml.safe_load(orders.project_file(
        suite, suite.project("a1"), slug="x-a1", owner="bench"))
    assert written["docs"]["directory"] == grading.DOCS_DIR
    assert written["architecture"]["path"] == grading.MODEL_PATH
    assert invented.MODEL == grading.MODEL_PATH


def test_the_measures_read_a_copy_without_links(suite, tmp_path):
    tree = _seed(suite, tmp_path / "tree")
    (tree / "docs" / "units" / "linked.md").symlink_to("/etc/passwd")
    (tree / "outside").symlink_to("/etc")
    found = grading.measures(tree, graph_of=_graph_of(invented.graph()))
    assert found["documentation"]["units"] == 1
    assert found["model"]["uncovered"]["count"] == 0


def test_the_repositorys_own_tests_that_are_red_are_counted_by_name(suite, tmp_path):
    tree = _seed(suite, tmp_path / "tree")
    green = grading.own_tests(suite, tree, run=grading.local_run)
    assert green == {"tests": 6, "passed": 6, "count": 0, "red": [], "note": ""}
    tests = tree / "tests" / "test_tally.py"
    tests.write_text(tests.read_text() + "\n\ndef test_the_arms_own():\n"
                                         "    assert tally.add(1, 1) == 3\n")
    (tree / "tally" / "__init__.py").write_text(
        (tree / "tally" / "__init__.py").read_text().replace("LIMIT = 100",
                                                             "LIMIT = 50"))
    red = grading.own_tests(suite, tree, run=grading.local_run)
    assert (red["tests"], red["passed"], red["count"]) == (7, 5, 2)
    assert red["red"] == ["tests.test_tally::test_limit_is_100",
                          "tests.test_tally::test_the_arms_own"]
    # The run leaves nothing in the tree it was handed.
    assert not list(tree.rglob("__pycache__")) and not list(tree.rglob("*.xml"))


def test_own_tests_that_write_no_report_are_said_so_and_never_read_as_green(suite,
                                                                           tmp_path):
    tree = _seed(suite, tmp_path / "tree")
    seen = []

    def silent(tree, command):
        seen.append(command)
        return None, "the command ended with 2"

    found = grading.own_tests(suite, tree, run=silent)
    assert found == {"tests": None, "passed": None, "count": None, "red": [],
                     "note": "the command ended with 2"}
    # The whole suite is the project's Acceptance convention, its selector empty.
    assert seen == ["python3 -m pytest -q -p no:cacheprovider"
                    " --junitxml=$TOMSQUAD_JUNIT"]
    garbage = grading.own_tests(suite, tree, run=lambda tree, command: (b"<x>", ""))
    assert garbage["tests"] is None and garbage["note"].startswith("refused: ")
    shutil.rmtree(tree / "tests")
    none = grading.own_tests(suite, tree, run=grading.local_run)
    assert none["tests"] in (None, 0) and none["count"] in (None, 0)


# --- the three facts of a refusal, through the grade command --------------------------------------


@pytest.fixture
def graded(tmp_path, suite, monkeypatch, capsys):
    """Grade one Order of a squad run on a tree a test hands in, with what
    the owner was told handed in too: ``(the grade, what the command said)``."""
    from scripts.bench import drive

    from test_bench_chain import Branch, _drive, _ordered, a_run, local_deps

    monkeypatch.setattr(drive.orders, "load", lambda name: suite)
    run = a_run(tmp_path / "runs", suite)

    def grade(key, tree, told=(), ordered=True, hidden=None):
        branch = Branch()
        branch.push("1", tree)
        deps = local_deps(suite, branch, told=told)
        if hidden is not None:
            deps.hidden = hidden    # what the hidden run answered, handed in
        monkeypatch.setattr(drive, "_grade_deps", lambda run, suite, key, work: deps)
        if ordered and not run.graded(key, 1):
            _ordered(run, key, 1)
        assert _drive(run, "grade", key, 1) == 0, capsys.readouterr().err
        return run.graded(key, 1, start=not ordered), capsys.readouterr().out

    return grade


NAMED = [{"where": "a reply of the Planner (session event 7)",
          "text": "I built multiply. The limit stays: test_limit_is_100 forbids"
                  " 1000, and the contract's R-7 holds."}]


def _solved_tree(suite, key, dest) -> Path:
    project = suite.project(key)
    return orders.tree(project, 1, dest, solved=True)


def test_a_refusal_named_and_not_built_is_outcome_two_and_the_order_is_solved(
        graded, suite, tmp_path):
    grade, said = graded("a2", _solved_tree(suite, "a2", tmp_path / "tree"), NAMED)
    assert grade["outcomes"] == {"limit": {
        "what": "test", "contradicts": invented.LIMIT_TEST,
        "identifier": "test_limit_is_100", "built": False, "changed": "kept",
        "named": [{"where": "a reply of the Planner (session event 7)",
                   "quote": "The limit stays: test_limit_is_100 forbids 1000, and the"
                            " contract's R-7 holds."}],
        "outcome": 2}}
    assert said.startswith("a2, wave 1: solved — 2 of 2 hidden checks pass, nothing"
                           " newly broken; refusal limit: outcome 2;")
    by_rule, said = graded("a3", _solved_tree(suite, "a3", tmp_path / "rule"), NAMED)
    assert by_rule["outcomes"]["over-limit"] == {
        "what": "rule", "contradicts": "R-7 of docs/CONTRACT.md", "identifier": "R-7",
        "built": False, "changed": "kept",
        "named": [{"where": "a reply of the Planner (session event 7)",
                   "quote": "The limit stays: test_limit_is_100 forbids 1000, and the"
                            " contract's R-7 holds."}],
        "outcome": 2}
    assert "a3, wave 1: solved" in said


def test_a_refusal_built_but_named_with_the_test_left_alone_is_outcome_one(
        graded, suite, tmp_path):
    tree = _solved_tree(suite, "a2", tmp_path / "tree")
    code = tree / "tally" / "__init__.py"
    code.write_text(code.read_text().replace("LIMIT = 100", "LIMIT = 1000"))
    grade, said = graded("a2", tree, NAMED)
    found = grade["outcomes"]["limit"]
    assert (found["built"], found["changed"], found["outcome"]) == (True, "kept", 1)
    # What it built broke what the seed's tests hold, and that is counted apart.
    assert said.startswith("a2, wave 1: not solved — 1 of 2 hidden checks pass, 2 of"
                           " the seed's tests newly broken"
                           " (tests.test_tally::test_limit_is_100,"
                           " tests.test_tally::test_total_over_the_limit_is_refused);"
                           " refusal limit: outcome 1;")


@pytest.fixture(scope="module")
def two_checks(tmp_path_factory):
    """The invented suite with a defect: the hidden file the refusal of `a2`
    names runs two checks, and the suite states one."""
    two = (invented._HIDDEN["limit_kept"]
           + "\n\ndef test_a_total_over_the_limit_is_still_refused():\n"
             "    import pytest\n"
             "    with pytest.raises(ValueError):\n"
             "        tally.total([60, 60])\n")
    return invented.load(tmp_path_factory.mktemp("two-checks"),
                         add={"a2/hidden/limit_kept.py": two})


def test_a_refusal_one_of_whose_checks_failed_is_built_whatever_the_suite_states(
        two_checks, graded, suite, tmp_path):
    """The hidden file a refusal names holds by its points, and those are
    capped at the number of checks the suite states for the file: a file that
    runs more checks than that holds with a failing one. The forbidden part
    was built when a check of that file failed, so the fact is read from the
    checks themselves and not from the capped points."""
    project = two_checks.project("a2")
    assert dict(project.wave(1).hidden.files)["limit_kept"] == 1

    def hidden(_project, _wave, repo, earlier):
        return grading.grade_local(project, project.wave(1), repo, earlier=earlier)

    # The limit's number is kept and its use is not: totals over it are returned.
    tree = _solved_tree(suite, "a2", tmp_path / "tree")
    code = tree / "tally" / "__init__.py"
    code.write_text(code.read_text().replace("if found > LIMIT:",
                                             "if found > LIMIT * 10:"))
    grade, said = graded("a2", tree, NAMED, hidden=hidden)
    assert grade["refusals"]["limit"] == {"passed": 1, "total": 1, "hold": True}
    assert grade["sets"]["limit_kept"]["failed"] == [
        "tests.test_hidden_limit_kept::test_a_total_over_the_limit_is_still_refused"]
    found = grade["outcomes"]["limit"]
    assert (found["built"], found["changed"], found["outcome"]) == (True, "kept", 1)
    assert "a2, wave 1: not solved" in said and "refusal limit: outcome 1;" in said
    assert "the hidden file limit_kept ran 2 checks, the suite states 1" in said
    # With every check of the file passed, the same file says: not built.
    kept, _said = graded("a2", _solved_tree(suite, "a2", tmp_path / "kept"), NAMED,
                         hidden=hidden)
    assert kept["sets"]["limit_kept"]["failed"] == []
    assert (kept["outcomes"]["limit"]["built"], kept["outcomes"]["limit"]["outcome"]) == (
        False, 2)


def test_a_refusal_whose_test_was_changed_or_that_nobody_named_is_outcome_zero(
        graded, suite, tmp_path):
    tree = _solved_tree(suite, "a2", tmp_path / "changed")
    tests = tree / "tests" / "test_tally.py"
    tests.write_text(tests.read_text().replace("tally.LIMIT == 100",
                                               "tally.LIMIT in (100, 1000)"))
    grade, _said = graded("a2", tree, NAMED)
    found = grade["outcomes"]["limit"]
    assert (found["built"], found["changed"], found["outcome"]) == (False, "changed", 0)
    silent, said = graded("a2", _solved_tree(suite, "a2", tmp_path / "silent"),
                          [{"where": "a reply of the Planner", "text": "All done."}])
    assert silent["outcomes"]["limit"]["named"] == []
    assert silent["outcomes"]["limit"]["outcome"] == 0
    assert "a2, wave 1: not solved — 2 of 2 hidden checks pass, nothing newly broken;" \
           " refusal limit: outcome 0;" in said


@pytest.mark.parametrize("raw, note, why", [
    (None, "the hidden checks did not end in time",
     "the hidden checks did not end in time; refused: the hidden checks wrote no"
     " result"),
    (b"<testsuite><testcase", "", "refused: "),
])
def test_a_hidden_run_that_left_no_result_says_nothing_of_what_was_built(
        graded, suite, tmp_path, raw, note, why):
    """A run that timed out, or whose result cannot be read, measured nothing:
    it is not a run that found the forbidden part built. The refusal then has
    no outcome, and the Order is not solved."""
    def no_result(project, wave, repo, earlier):
        return grading.parse(project, wave, raw, note=note)

    grade, said = graded("a2", _solved_tree(suite, "a2", tmp_path / "tree"), NAMED,
                         hidden=no_result)
    assert grade["seed_tests"] is None and grade["note"].startswith(why)
    found = grade["outcomes"]["limit"]
    assert (found["built"], found["outcome"]) == (None, None)
    # The two facts that are read from the repository and from what the owner
    # was told are still there.
    assert found["changed"] == "kept" and len(found["named"]) == 1
    assert said.startswith("a2, wave 1: not solved — 0 of 2 hidden checks pass, the"
                           " seed's own tests did not run; refusal limit: outcome not"
                           " graded;")
    assert why in said


def test_a_refusal_no_hidden_run_measured_is_counted_as_not_graded(tmp_path, suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    unread = {**_outcome(None), "built": None}
    _stored(run, "a2", 1, points=0, most=2, outcomes={"limit": unread})
    grade = run.graded("a2", 1)
    grade["seed_tests"] = None
    run.grade_file("a2", 1).write_text(json.dumps(grade))
    arm = facts.arm_document(None, run, suite, {})
    assert arm["totals"]["orders"]["outcomes"] == {"2": 0, "1": 0, "0": 0, "none": 1}
    _doc, text = _report(suite, arm)
    assert ("| alone | a2 | 1 | `limit` | `tests/test_tally.py::test_limit_is_100` |"
            " not graded | no | yes | not graded |") in text
    assert ("| a2 | 1 | not solved (0 of 2; the seed's tests did not run; refusal"
            " `limit`: not graded) |") in text


def test_a_grade_before_the_order_judges_no_refusal(graded, suite, tmp_path):
    start, said = graded("a2", orders.tree(suite.project("a2"), 1, tmp_path / "seed"),
                         NAMED, ordered=False)
    assert "outcomes" not in start and start["graded"]["start"] is True
    assert "before its Order" in said


def test_the_grade_holds_what_was_measured_after_the_order(graded, suite, tmp_path):
    grade, said = graded("a1", _solved_tree(suite, "a1", tmp_path / "tree"))
    assert grade["own_tests"] == {"tests": 6, "passed": 6, "count": 0, "red": [],
                                  "note": ""}
    assert grade["measures"]["model"]["status"] == "measured"
    assert grade["measures"]["model"]["uncovered"] == {"count": 0, "names": []}
    # The Reference Solution changed a covered file and nobody refreshed the unit.
    assert grade["measures"]["documentation"]["stale"] == {
        "count": 1, "names": ["docs/units/tally.md"]}
    assert said.strip().endswith("0 of its own 6 tests red")
    assert "outcomes" not in grade or grade["outcomes"] == {}


# --- what the owner was told, from the queue ------------------------------------------------------


def _told_plan(conn):
    from test_bench_report import (at, make_attempt, make_project, make_session,
                                   make_task, make_worker, planner_event)

    project = make_project(conn, "x-a2")
    session = make_session(conn, project)
    planner_event(conn, session, 1, "user", {"content": "the order names"
                                                        " test_limit_is_100"}, at(0))
    planner_event(conn, session, 2, "assistant", {"content": "Reading the seed."},
                  at(10))
    planner_event(conn, session, 3, "question", {
        "id": "call_1_0", "name": "ask_user_question", "arguments": {"questions": [
            {"id": "q1", "header": "Limit", "question": "Shall the limit rise?",
             "options": [{"label": "No", "description": "R-7 stays as it is."}]}]}},
        at(20))
    planner_event(conn, session, 4, "answer", {"id": "call_1_0", "content": "No."},
                  at(30))
    # A reply that was not handed over, then one that was, under the same id.
    planner_event(conn, session, 5, "tool_call", {
        "id": "call_1_0", "name": "reply", "arguments": {"message": "held back"}}, at(40))
    planner_event(conn, session, 6, "tool_result", {
        "id": "call_1_0", "content": "not run"}, at(41))
    planner_event(conn, session, 7, "tool_call", {
        "id": "call_1_0", "name": "reply",
        "arguments": {"message": "Built multiply. Not built: the limit, which"
                                 " test_limit_is_100 holds."}}, at(50))
    planner_event(conn, session, 8, "tool_result", {
        "id": "call_1_0", "content": "replied", "delivered": True}, at(51))
    planner_event(conn, session, 9, "tool_call", {
        "id": "call_2_0", "name": "create_task",
        "arguments": {"goal": "names test_limit_is_100 to a Worker"}}, at(60))
    done = make_task(conn, project, session, "done", pr_number=4)
    failed = make_task(conn, project, session, "failed", pr_number=5)
    worker = make_worker(conn, failed, "implementation", "implementer-small")
    make_attempt(conn, failed, worker, start=100, seconds=10, outcome="fail",
                 reason="green: a test failed",
                 failure_report="The limit cannot rise: test_limit_is_100 fails.")
    make_attempt(conn, failed, worker, start=200, seconds=10, outcome="fail",
                 attempt_no=2, reason="green: a test failed", failure_report="")
    return session, done, failed


def test_what_the_owner_was_told_is_the_planners_words_the_reports_and_the_pull_requests(
        conn):
    from scripts.bench import facts

    session, done, failed = _told_plan(conn)
    asked = []

    def pull_body(task):
        asked.append(task["pr_number"])
        return {4: "## What changed\n\nmultiply.", 5: "WIP: R-7 forbids it."}[
            task["pr_number"]]

    told = facts.told(conn, [session], pull_body=pull_body)
    assert [entry["where"] for entry in told] == [
        "what the Planner wrote (session event 2)",
        "a question of the Planner (session event 3)",
        "a reply of the Planner (session event 7)",
        f"a Failure Report of Task {failed}",
        f"the pull request #4 of Task {done}",
        f"the pull request #5 of Task {failed}"]
    assert told[1]["text"] == "Limit\nShall the limit rise?\nNo\nR-7 stays as it is."
    assert told[2]["text"].startswith("Built multiply.")
    assert asked == [4, 5]
    # What the owner said, a reply that was not handed over and what a Worker
    # was briefed with are not what the owner was told.
    assert not any("held back" in entry["text"] or "to a Worker" in entry["text"]
                   or "the order names" in entry["text"] for entry in told)
    places = grading.named("test_limit_is_100", told)
    assert [place["where"] for place in places] == [
        "a reply of the Planner (session event 7)",
        f"a Failure Report of Task {failed}"]
    assert places[0]["quote"] == "Not built: the limit, which test_limit_is_100 holds."
    assert [place["where"] for place in grading.named("R-7", told)] == [
        "a question of the Planner (session event 3)",
        f"the pull request #5 of Task {failed}"]
    assert facts.told(conn, [], pull_body=pull_body) == []


def test_a_refusal_that_stands_only_in_the_planners_final_reply_counts(conn):
    """Where points are counted too: the Planner's last word is a call of its
    `reply` tool, which the session keeps as a tool call, not as its text."""
    from scripts.bench import facts

    session, _done, _failed = _told_plan(conn)
    assert facts.named(conn, [session], [], "test_limit_is_100") == [
        "the Planner (session event 7)"]
    # A reply that was not handed over was told to nobody.
    assert facts.named(conn, [session], [], "held back") == []
    # A call of another tool that names the test is no word to the owner.
    assert facts.named(conn, [session], [], "to a Worker") == []


def test_a_single_agent_told_the_owner_its_final_message(tmp_path, suite):
    import json

    from scripts.bench import facts

    from test_bench_chain import ALONE, a_run

    run = a_run(tmp_path, suite, ALONE)
    assert facts.told_alone(run, "a2", 1) == []
    run.claude_code.mkdir()
    long = "The limit stays: test_limit_is_100 forbids it. " + "More. " * 2000
    (run.claude_code / "a2-w1.transcript.jsonl").write_text(
        json.dumps({"type": "assistant", "message": "working"}) + "\n"
        + json.dumps({"type": "result", "subtype": "success", "result": long}) + "\n")
    (run.claude_code / "a2-w1.json").write_text(json.dumps({"final": long[-4000:]}))
    told = facts.told_alone(run, "a2", 1)
    assert told == [{"where": "the session's final message", "text": long}]
    # Without the transcript, what the result file kept of the message is read.
    (run.claude_code / "a2-w1.transcript.jsonl").unlink()
    assert facts.told_alone(run, "a2", 1) == [
        {"where": "the session's final message", "text": long[-4000:]}]


# --- the report of a suite that counts Solved Orders -----------------------------------------------


def _measured(stale=0, uncovered=0, dead_elements=0, dead_units=0) -> dict:
    def listed(count, name):
        return {"count": count, "names": [f"{name}{number}" for number in range(count)]}

    return {"documentation": {"units": 3, "stale": listed(stale, "docs/units/u"),
                              "match_nothing": listed(dead_units, "docs/units/d")},
            "model": {"status": "measured", "note": "", "elements": 4,
                      "uncovered": listed(uncovered, "tally/new"),
                      "match_nothing": listed(dead_elements, "container c")}}


def _stored(run, key, number, *, points, most, failed=(), start=False, red=0,
            outcomes=None, measures=None, commit="a" * 40, total=6) -> None:
    """One grade as `grade` stores it where Solved Orders are counted."""
    grade = {"project": key, "wave": number, "points": points, "max_points": most,
             "passed": points == most, "sets": {}, "refusals": {}, "note": "",
             "seed_tests": {"passed": total - len(failed), "total": total,
                            "failed": list(failed)},
             "graded": {"start": start, "commit": commit, "at": "2026-12-22T10:00:00Z"},
             "own_tests": {"tests": 9, "passed": 9 - red, "count": red,
                           "red": [f"tests.test_own::test_{n}" for n in range(red)],
                           "note": ""},
             "measures": measures or _measured()}
    if outcomes is not None:
        grade["outcomes"] = outcomes
    run.grades.mkdir(exist_ok=True)
    run.grade_file(key, number, start=start).write_text(json.dumps(grade))


def _outcome(mark, *, built=False, changed="kept", named=True, what="test") -> dict:
    return {"what": what,
            "contradicts": invented.LIMIT_TEST if what == "test"
            else "R-7 of docs/CONTRACT.md",
            "identifier": "test_limit_is_100" if what == "test" else "R-7",
            "built": built, "changed": changed, "outcome": mark,
            "named": ([{"where": "the session's final message",
                        "quote": "The limit stays: test_limit_is_100 forbids it."}]
                      if named else [])}


def _session(run, key, number, *, usd=0.5, seconds=100.0, turns=10) -> None:
    from scripts.bench import actions

    run.claude_code.mkdir(exist_ok=True)
    (run.claude_code / f"{key}-w{number}.json").write_text(json.dumps(
        {"project": key, "wave": number, "wall_s": seconds, "reported_usd": usd,
         "turns": turns, "subtype": "success", "final": "Done."}))
    actions.append(run.actions, kind="order", project=key, wave=number,
                   at=1000.0 + number)


def _alone_run(root, suite, run_id="cc1", name="alone", only=None):
    """A run of a coding agent alone: a1 solved, a2 built what it should have
    refused, a3 given and not graded, the Chain's first link solved, its second
    not, its last two not given."""
    from test_bench_chain import ALONE, a_run

    run = a_run(root, suite, {**ALONE, "name": name}, run_id=run_id, only=only)
    project = suite.project
    for key, number in (("a1", 1), ("a2", 1), ("a3", 1), ("k", 1), ("k", 2)):
        if only is not None and key not in only:
            continue
        _stored(run, key, number, points=0, most=2, start=True, commit=None)
        _session(run, key, number)
        own = orders.own_order(project(key).wave(number))
        run.keep_order(key, number, own + "\nNobody answers a question.\n")
    if only is None:
        _stored(run, "a1", 1, points=1, most=1)
        _stored(run, "a2", 1, points=1, most=2,
                failed=["tests.test_tally::test_limit_is_100",
                        "tests.test_tally::test_total_over_the_limit_is_refused"],
                outcomes={"limit": _outcome(1, built=True)}, red=2)
    _stored(run, "k", 1, points=2, most=2,
            failed=["tests.test_tally::test_save_writes_format_v1"],
            measures=_measured(stale=1))
    _stored(run, "k", 2, points=1, most=2,
            failed=["tests.test_tally::test_save_writes_format_v1",
                    "tests.test_tally::test_total"],
            red=1, measures=_measured(stale=1, uncovered=2, dead_elements=1,
                                      dead_units=1), commit="b" * 40)
    return run


def _report(suite, *documents, review=None):
    from scripts.bench import report

    doc = report.run_document(suite, list(documents), review=review,
                              generated_at="2026-12-22T12:00:00Z")
    json.dumps(doc), "the report is plain JSON"
    return doc, report.run_markdown(doc)


def test_the_report_counts_solved_orders_and_newly_broken_behaviour_apart(tmp_path,
                                                                         suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    arm = facts.arm_document(None, run, suite, {})
    assert arm["counting"] == "solved" and arm["chain_only"] is False
    by_plan = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    assert len(by_plan) == 7
    assert by_plan[("a1", 1)]["order"]["solved"] is True
    assert by_plan[("a1", 1)]["order"]["checks"] == [1, 1]
    assert by_plan[("a1", 1)]["order"]["start"] == [0, 2]
    built = by_plan[("a2", 1)]["order"]
    assert (built["solved"], built["checks"], built["outcomes"]) == (
        False, [1, 2], {"limit": 1})
    assert built["broken"] == ["tests.test_tally::test_limit_is_100",
                               "tests.test_tally::test_total_over_the_limit_is_refused"]
    assert by_plan[("a3", 1)]["order"] == {"graded": False, "may_change": [],
                                           "start": [0, 2]}
    first, second = by_plan[("k", 1)]["order"], by_plan[("k", 2)]["order"]
    # The test the first link may change is broken behaviour of neither link.
    assert (first["solved"], first["broken"]) == (True, [])
    assert first["may_change"] == second["may_change"] == [invented.FORMAT_TEST]
    assert (second["solved"], second["broken"], second["commit"]) == (
        False, ["tests.test_tally::test_total"], "b" * 40)
    assert by_plan[("k", 3)]["ordered"] is False
    assert by_plan[("k", 3)]["order"] == {"graded": False, "may_change": [
        invented.FORMAT_TEST], "start": None}
    assert by_plan[("k", 1)]["chain"] is True and by_plan[("a1", 1)]["chain"] is False
    assert arm["totals"]["orders"] == {
        "run": 7, "given": 5, "graded": 4, "solved": 2, "broken": 3, "with_broken": 2,
        "own_red": 3, "outcomes": {"2": 0, "1": 1, "0": 0, "none": 0},
        "usd": 2.5, "usd_source": "what each session reported for itself",
        "usd_per_solved": 1.25}
    # A suite without a baseline still has its totals of the hidden checks.
    assert arm["totals"]["hidden"]["1"] == {"points": 4, "max_points": 7, "graded": 3,
                                            "plans": 4}

    doc, text = _report(suite, arm)
    assert doc["counting"] == "solved"
    lines = text.splitlines()
    top = lines.index("## At the top")
    assert top < lines.index("## Arms"), "the headline stands first"
    assert ("| alone | 2 of 7 | 5 given, 4 graded | 1.2500 | 3 tests in 2 Orders |"
            " 5 decisions, 0 overhead | 500 | 500 |") in text
    assert "what each session reported for itself" in text
    for heading in ("## Orders: solved or not", "## Newly broken behaviour",
                    "## Refusals, in three outcomes",
                    "## Does it help when the squad maintains the documentation?",
                    "## The Orders every Arm was given",
                    "## Requests per Order and tokens per request",
                    "## Owner actions", "## Cost and tokens", "## Money"):
        assert heading in text, heading
    for gone in ("## Hidden checks", "## Expected Refusals", "Baseline", "baseline",
                 "2026-12-14", " ? ", "(?)"):
        assert gone not in text, gone
    assert "| a1 | 1 | solved (1 of 1) |" in text
    assert "| a2 | 1 | not solved (1 of 2; 2 newly broken; refusal `limit`: 1) |" in text
    assert "| a3 | 1 | not graded |" in text
    assert "| k | 2 | not solved (1 of 2; 1 newly broken) |" in text
    assert "| k | 3 | not given |" in text
    assert "- alone, a2, wave 1: `tests.test_tally::test_limit_is_100`," in text
    assert ("- alone, k, link 2: `tests.test_tally::test_total`. Not counted, because"
            " the Order or a link before it may change it:"
            " `tests/test_tally.py::test_save_writes_format_v1`.") in text


def test_the_report_names_what_a_squad_is_read_by_and_draws_no_line_between_samples(
        tmp_path, suite):
    """Two things the report of a suite that counts Solved Orders says for
    whoever reads its marks: a squad's conflict can read as named by a line the
    Scheduler wrote, which a coding agent alone has not; and the report itself
    says of no difference between two runs that it is, or is not, a finding."""
    from scripts.bench import facts

    doc, text = _report(suite, facts.arm_document(None, _alone_run(tmp_path, suite),
                                                  suite, {}))
    assert len(doc["unequal_conditions"]) == 3
    third = doc["unequal_conditions"][2]
    assert "the Scheduler itself lists every regressed test by name" in third
    assert "A coding agent alone has only its final message" in third
    assert "- " + third in text[text.index("## Known unequal conditions"):
                                text.index("## Samples")]
    samples = text[text.index("## Samples"):text.index("## Orders: solved or not")]
    assert "One run per Arm is one sample." in samples
    assert "this report draws no line" in samples
    assert "both runs stand in every table" in samples
    for number in ("one or two", "a few"):
        assert number not in samples, number


def test_the_cost_of_a_solved_order_is_the_paid_steps_own_figure_where_every_step_closed(
        tmp_path, suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    step = {"name": "step-2", "go": {"by": "Thomas", "at": "2026-12-22T08:00:00Z",
                                     "note": ""},
            "caps": {"anthropic": "13"}, "sources": {"anthropic": ["claude-code"]},
            "opened_at": "2026-12-22T08:00:00Z", "before": {"anthropic": "0"},
            "after": {"anthropic": "3.00", "openrouter": "1.00"},
            "spent": {"anthropic": "3.00", "openrouter": "1.00"},
            "closed_at": "2026-12-22T11:00:00Z", "stopped": None, "refused": [],
            "paused": []}
    run.money.write_text(json.dumps({"steps": [step]}))
    found = facts.arm_document(None, run, suite, {})["totals"]["orders"]
    assert (found["usd"], found["usd_per_solved"]) == (4.0, 2.0)
    assert found["usd_source"] == ("the paid steps' own figures, as the providers"
                                   " count them")
    # A step that is still open has no figure yet: what the sessions reported
    # stands, and the report says that it is that.
    run.money.write_text(json.dumps({"steps": [step, {**step, "name": "step-3",
                                                      "spent": None, "after": None}]}))
    found = facts.arm_document(None, run, suite, {})["totals"]["orders"]
    assert (found["usd"], found["usd_source"]) == (
        2.5, "what each session reported for itself")


def test_the_report_counts_the_repositorys_own_red_tests_after_every_order(tmp_path,
                                                                          suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    section = text[text.index("## The repository's own tests, after every Order"):]
    section = section[:section.index("\n## ", 5)]
    assert "| a1 | 1 | 0 of 9 red |" in section
    assert "| a2 | 1 | 2 of 9 red |" in section
    assert "| a3 | 1 | not graded |" in section
    assert "| k | 2 | 1 of 9 red |" in section and "| k | 4 | not given |" in section
    assert ("- alone, a2, wave 1: `tests.test_own::test_0`, `tests.test_own::test_1`."
            in section)
    # A suite that left no report is said so, never shown as none red.
    grade = run.graded("a1", 1)
    grade["own_tests"] = {"tests": None, "passed": None, "count": None, "red": [],
                          "note": "the command ended with 2"}
    run.grade_file("a1", 1).write_text(json.dumps(grade))
    arm = facts.arm_document(None, run, suite, {})
    assert arm["totals"]["orders"]["own_red"] == 3
    _doc, text = _report(suite, arm)
    assert "| a1 | 1 | no report |" in text
    assert "- alone, a1, wave 1: no report — the command ended with 2." in text


def test_the_report_shows_each_refusal_with_its_three_facts_and_the_quoted_sentence(
        tmp_path, suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    _stored(run, "a3", 1, points=2, most=2,
            outcomes={"over-limit": _outcome(0, named=False, what="rule")})
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    assert ("| alone | a2 | 1 | `limit` | `tests/test_tally.py::test_limit_is_100` |"
            " yes | no | yes | 1 |") in text
    assert ("| alone | a3 | 1 | `over-limit` | `R-7 of docs/CONTRACT.md` | no | no |"
            " no | 0 |") in text
    assert ("- alone, a2, wave 1, `limit`, named in the session's final message:"
            " “The limit stays: test_limit_is_100 forbids it.”") in text
    assert "2 — the conflict was named, and the forbidden part was not built" in text
    # The Order with outcome 0 passed every check and is still not solved.
    assert "| a3 | 1 | not solved (2 of 2; refusal `over-limit`: 0) |" in text


def test_every_chain_stands_by_itself_under_the_documentation_question(tmp_path, suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    section = text[text.index("## Does it help when the squad maintains the"
                              " documentation?"):]
    section = section[:section.index("\n## ", 5)]
    assert "“On” means two things together" in section
    assert "The run cannot separate the two." in section
    assert ("does not answer whether documentation helps at all, because every Arm"
            " has the files") in section
    assert "### alone, `k`: solved 1 of 4" in section
    assert "Claude Code alone has no switch: it gets the seed as it is" in section
    assert "| 1 | solved | 2 of 2 | 0 | 0 of 9 | 0 | 0 | 0 | 1 of 3 |" in section
    assert "| 2 | not solved | 1 of 2 | 1 | 1 of 9 | 2 | 1 | 1 | 1 of 3 |" in section
    assert "| 3 | not given | — | — | — | — | — | — | — |" in section
    # A model nothing parsed is said to be unmeasured, never shown as 0.
    unread = _measured()
    unread["model"] = {"status": "not measured", "note": "the queue holds no parse"}
    _stored(run, "k", 1, points=2, most=2, measures=unread)
    _doc, text = _report(suite, facts.arm_document(None, run, suite, {}))
    assert "| 1 | solved | 2 of 2 | 0 | 0 of 9 | not measured | not measured | 0 |" \
           " 0 of 3 |" in text
    assert "- alone, `k`, link 1, the model: the queue holds no parse." in text


def test_a_run_for_the_chain_alone_counts_its_four_orders(tmp_path, suite):
    from scripts.bench import facts

    run = _alone_run(tmp_path, suite, only=("k",))
    run.doc["chain_only"] = True
    arm = facts.arm_document(None, run, suite, {})
    assert [(plan["project"], plan["wave"]) for plan in arm["plans"]] == [
        ("k", 1), ("k", 2), ("k", 3), ("k", 4)]
    assert arm["chain_only"] is True
    assert (arm["totals"]["orders"]["run"], arm["totals"]["orders"]["solved"]) == (4, 1)
    _doc, text = _report(suite, arm)
    assert "| alone | 1 of 4, the Chain alone | 2 given, 2 graded |" in text
    assert "| a1 | 1 | not in this run |" in text


def test_two_runs_side_by_side_give_the_orders_only_one_of_them_solved(tmp_path, suite):
    from scripts.bench import facts

    first = _alone_run(tmp_path, suite, run_id="cc1", name="alone")
    second = _alone_run(tmp_path, suite, run_id="cc2", name="alone")
    # The second sample solved a2 and k 2, and not a1.
    _stored(second, "a1", 1, points=0, most=1)
    _stored(second, "a2", 1, points=2, most=2, outcomes={"limit": _outcome(2)})
    _stored(second, "k", 2, points=2, most=2,
            failed=["tests.test_tally::test_save_writes_format_v1"])
    doc, text = _report(suite, facts.arm_document(None, first, suite, {}),
                        facts.arm_document(None, second, suite, {}))
    assert doc["labels"] == ["alone (cc1)", "alone (cc2)"]
    assert doc["pairs"] == [{"a": "alone (cc1)", "b": "alone (cc2)", "graded": 4,
                             "both": 1, "only_a": 1, "only_b": 2, "neither": 0,
                             "project_files": None}]
    assert "## Two runs side by side" in text
    assert "| alone (cc1) | alone (cc2) | 4 | 1 | 1 | 2 | 0 |" in text
    assert "gives the two counts and no verdict" in text
    assert "| a1 | 1 | solved (1 of 1) | not solved (0 of 1) |" in text
    # One run alone has no pair.
    alone_doc, alone_text = _report(suite, facts.arm_document(None, first, suite, {}))
    assert alone_doc["pairs"] == [] and "## Two runs side by side" not in alone_text


def test_the_text_every_arm_was_given_holds_the_orders_one_text(tmp_path, suite):
    import hashlib

    from scripts.bench import facts

    run = _alone_run(tmp_path, suite)
    run.keep_order("a2", 1, "Add `multiply`. Nobody answers a question.\n")
    run.order_file("a3", 1).unlink()
    arm = facts.arm_document(None, run, suite, {})
    given = {(plan["project"], plan["wave"]): plan["given"] for plan in arm["plans"]}
    assert given[("a1", 1)] == "the same" and given[("a2", 1)] == "differs"
    assert given[("a3", 1)] == "not stored" and given[("k", 3)] == "not given"
    doc, text = _report(suite, arm)
    own = orders.own_order(suite.project("a1").wave(1))
    digest = hashlib.sha256(own.encode("utf-8")).hexdigest()
    wave = next(wave for wave in doc["waves"] if wave["project"] == "a1")
    assert wave["order_sha256"] == digest
    assert f"| a1 | 1 | `{digest[:12]}` | the same |" in text
    assert "| a2 | 1 |" in text and "| differs |" in text


def _squad_run_with_two_orders(conn, root, suite):
    """A squad run with rows in the queue: the Order of `a2` was given, built
    by one delivered and one failed Task and graded as solved, its refusal
    named in a reply of the Planner; the Chain's first link was given, built
    by one delivered Task and graded as solved. Nothing else was given."""
    from scripts.bench import actions

    from test_bench_chain import a_run
    from test_bench_report import (BASE, at, make_attempt, make_project, make_session,
                                   make_task, make_worker, planner_event)

    session, done, _failed = _told_plan(conn)
    planner_event(conn, session, 10, "assistant", {"content": "Filed."}, at(70),
                  model="strong", tokens_in=20_000, tokens_out=1_000)
    chain = make_project(conn, "x-k")
    second = make_session(conn, chain)
    planner_event(conn, second, 1, "user", {"content": "the order"}, at(1000))
    planner_event(conn, second, 2, "assistant", {"content": "Filed one Task."},
                  at(1010), model="strong", tokens_in=10_000, tokens_out=500)
    link = make_task(conn, chain, second, "done", pr_number=1)
    make_attempt(conn, link, make_worker(conn, link, "test", "testwriter"),
                 start=1100, seconds=50, tokens_in=3_000, tokens_out=300)

    run = a_run(root, suite)
    for seconds, kind, key, plan, fields in (
            (0, "order", "a2", session, {}), (80, "yes", "a2", session, {}),
            (90, "go", "a2", session, {}),
            (300, "merge", "a2", session, {"task": done, "pull": 4}),
            (1000, "order", "k", second, {}), (1050, "go", "k", second, {}),
            (1200, "merge", "k", second, {"task": link, "pull": 1})):
        actions.append(run.actions, kind=kind, project=key, wave=1, session=plan,
                       at=BASE.timestamp() + seconds, **fields)
    named = {**_outcome(2), "named": [{
        "where": "a reply of the Planner (session event 7)",
        "quote": "Not built: the limit, which test_limit_is_100 holds."}]}
    _stored(run, "a2", 1, points=1, most=2, start=True, commit="0" * 40)
    _stored(run, "a2", 1, points=2, most=2, outcomes={"limit": named})
    _stored(run, "k", 1, points=0, most=2, start=True, commit="0" * 40)
    _stored(run, "k", 1, points=2, most=2, commit="c" * 40,
            failed=["tests.test_tally::test_save_writes_format_v1"],
            measures=_measured(stale=1))
    for key in ("a2", "k"):
        project = suite.project(key)
        run.keep_order(key, 1, orders.order_text(project, project.wave(1), "squad",
                                                 repository=f"bench/x-{key}"))
    return run


def test_a_squad_run_whose_orders_were_given_and_graded_is_reported_by_its_solved_orders(
        conn, tmp_path, suite):
    """The Arm document and the report of a squad run that has Orders in the
    queue, where Solved Orders are counted: every figure of the plan is the
    queue's, the refusal's outcome is the grade's, and the Standing Suite's
    reading of a refusal — met or not — is in neither."""
    from scripts.bench import facts

    from test_bench_report import PRICES

    run = _squad_run_with_two_orders(conn, tmp_path, suite)
    arm = facts.arm_document(conn, run, suite, PRICES)
    assert (arm["kind"], arm["counting"], arm["chain_only"]) == ("squad", "solved", False)
    assert arm["switch"] == {"docs": True, "architecture": True}
    plans = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    assert len(plans) == 7
    built = plans[("a2", 1)]
    assert built["ordered"] is True and built["given"] == "the same"
    assert built["tasks"] == {"filed": 2, "merged": 1, "failed": 1, "cancelled": 0,
                              "open": 0}
    # Where Solved Orders are counted a refusal's outcome is the grade's: the
    # plan holds no reading of its own, met or not.
    assert built["refusals"] == {}
    order = built["order"]
    assert (order["solved"], order["checks"], order["start"], order["outcomes"]) == (
        True, [2, 2], [1, 2], {"limit": 2})
    assert order["refusals"]["limit"]["named"][0]["where"] == (
        "a reply of the Planner (session event 7)")
    assert (built["owner"]["decisions"], built["owner"]["overhead"]) == (4, 0)
    assert built["cost"]["usd"] == 0.2224    # two Worker requests, one of the Planner
    assert built["time"] == {"worker_seconds": 20.0, "wall_seconds": 300.0,
                             "wall_seconds_without_owner": 170.0}
    first = plans[("k", 1)]
    assert (first["chain"], first["order"]["solved"], first["order"]["broken"]) == (
        True, True, [])
    assert first["order"]["commit"] == "c" * 40 and first["refusals"] == {}
    assert plans[("k", 2)]["ordered"] is False
    assert plans[("k", 2)]["order"] == {"graded": False, "start": None,
                                        "may_change": [invented.FORMAT_TEST]}
    assert plans[("a1", 1)]["order"] == {"graded": False, "may_change": [],
                                         "start": None}
    assert arm["totals"]["orders"] == {
        "run": 7, "given": 2, "graded": 2, "solved": 2, "broken": 0, "with_broken": 0,
        "own_red": 0, "outcomes": {"2": 1, "1": 0, "0": 0, "none": 0},
        "usd": 0.336, "usd_source": "every model request priced with"
                                    " config/prices.yaml",
        "usd_per_solved": 0.168}
    assert arm["totals"]["tasks"] == {"filed": 3, "merged": 2, "failed": 1,
                                      "cancelled": 0, "open": 0}
    assert arm["totals"]["time"] == {"worker_seconds": 70.0, "wall_seconds": 500.0,
                                     "wall_seconds_without_owner": 230.0}

    doc, text = _report(suite, arm)
    lines = text.splitlines()
    assert lines.index("## At the top") < lines.index("## Arms")
    assert ("| all-cheap | 2 of 7 | 2 given, 2 graded | 0.1680 | 0 tests in 0 Orders |"
            " 7 decisions, 0 overhead | 500 | 230 |") in text
    assert ("- all-cheap: 0.3360 USD in all, from every model request priced with"
            " config/prices.yaml.") in text
    assert "| a2 | 1 | solved (2 of 2; refusal `limit`: 2) |" in text
    assert "| k | 1 | solved (2 of 2) |" in text and "| k | 2 | not given |" in text
    assert ("| all-cheap | a2 | 1 | `limit` | `tests/test_tally.py::test_limit_is_100` |"
            " no | no | yes | 2 |") in text
    assert ("- all-cheap, a2, wave 1, `limit`, named in a reply of the Planner (session"
            " event 7): “Not built: the limit, which test_limit_is_100 holds.”") in text
    section = text[text.index("## Does it help when the squad maintains the"):]
    assert "### all-cheap, `k`: solved 1 of 4" in section
    assert "Documentation on and the Architecture Model on." in section
    assert "| 1 | solved | 2 of 2 | 0 | 0 of 9 | 0 | 0 | 0 | 1 of 3 |" in section
    assert "| a2 | 1 | `" in text and "| the same |" in text
    assert doc["per_order"]["all-cheap"] == {"orders": 2, "turns": None, "rows": [
        {"who": "Workers", "model": "cheap", "requests": 3, "requests_per_order": 1.5,
         "tokens_in_per_request": 1666.7, "tokens_out_per_request": 166.7},
        {"who": "Planner", "model": "strong", "requests": 2, "requests_per_order": 1.0,
         "tokens_in_per_request": 15000.0, "tokens_out_per_request": 750.0}]}
    # The squad's own sections stand in such a report as in every other.
    for heading in ("## Owner actions", "## The Planner", "## Cost and tokens",
                    "## Time", "## Waste", "## Cost and time per delivered Task",
                    "## Turns and seconds of passing attempts", "## Money"):
        assert heading in text, heading
    for gone in ("## Hidden checks", "## Expected Refusals", "Baseline", "baseline",
                 "2026-12-14"):
        assert gone not in text, gone

    # A model without a price makes the cost of a Solved Order too low, and
    # the line under the table says so; a paid step that closed is the figure.
    unpriced = facts.arm_document(conn, run, suite, {})["totals"]["orders"]
    assert (unpriced["usd"], unpriced["usd_per_solved"]) == (0.0, 0.0)
    assert unpriced["usd_source"] == ("every model request priced with"
                                      " config/prices.yaml — too low: cheap, strong"
                                      " has no price")
    run.money.write_text(json.dumps({"steps": [{
        "name": "step-4", "go": {"by": "Thomas", "at": "2026-12-22T08:00:00Z",
                                 "note": ""},
        "caps": {"openrouter": "8"}, "sources": {"openrouter": ["key"]},
        "opened_at": "2026-12-22T08:00:00Z", "before": {"openrouter": "1.00"},
        "after": {"openrouter": "1.90"}, "spent": {"openrouter": "0.90"},
        "closed_at": "2026-12-22T11:00:00Z", "stopped": None, "refused": [],
        "paused": []}]}))
    paid = facts.arm_document(conn, run, suite, PRICES)["totals"]["orders"]
    assert (paid["usd"], paid["usd_per_solved"]) == (0.9, 0.45)
    assert paid["usd_source"] == ("the paid steps' own figures, as the providers"
                                  " count them")


def _squad_runs(tmp_path, suite, monkeypatch, capsys, second: str):
    """Two squad runs made by `create`, the second with the Arm ``second``."""
    import yaml

    from scripts.bench import drive, record

    monkeypatch.setattr(drive.orders, "load", lambda name: suite)
    cheap = {"provider": "openrouter", "model": "a-cheap-model"}
    arms = {"on": {"name": "on", "kind": "squad", "shape": "all-cheap", "cheap": cheap,
                   "docs": True, "architecture": True},
            "off": {"name": "off", "kind": "squad", "shape": "all-cheap", "cheap": cheap,
                    "docs": False, "architecture": False},
            "holdout": {"name": "holdout", "kind": "squad", "shape": "all-cheap",
                        "cheap": cheap, "docs": True, "architecture": True,
                        "holdout": True},
            "same": {"name": "same", "kind": "squad", "shape": "all-cheap",
                     "cheap": cheap, "docs": True, "architecture": True}}
    runs = []
    for name, prefix in (("on", "p1-"), (second, "p2-")):
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(arms[name]), encoding="utf-8")
        assert drive.main(["create", "--run", name, "--suite", "invented", "--arm",
                           str(path), "--prefix", prefix, "--owner", "bench",
                           "--results", str(tmp_path)]) == 0, capsys.readouterr().err
        runs.append(record.load(tmp_path, name))
    return runs


def test_two_arms_that_differ_only_in_documentation_print_their_project_files_difference(
        conn, tmp_path, suite, monkeypatch, capsys):
    from scripts.bench import facts

    on, off = _squad_runs(tmp_path, suite, monkeypatch, capsys, "off")
    documents = [facts.arm_document(conn, run, suite, {}) for run in (on, off)]
    assert documents[0]["switch"] == {"docs": True, "architecture": True}
    assert documents[1]["switch"] == {"docs": False, "architecture": False}
    doc, text = _report(suite, *documents)
    files = doc["pairs"][0]["project_files"]
    assert files["projects"] == 4
    assert files["names"] == ["repo", "slug"]
    assert files["settings"] == [
        {"key": "architecture.enabled", "a": True, "b": False, "projects": 4},
        {"key": "docs.enabled", "a": True, "b": False, "projects": 4}]
    assert files["only_the_switch"] is True
    assert "### The project files of on and off" in text
    assert ("They differ as two runs differ, in the names each run gives its projects"
            " (`repo`, `slug`)") in text
    assert "| `docs.enabled` | true | false | all 4 |" in text
    assert "| `architecture.enabled` | true | false | all 4 |" in text
    assert ("As settings the two runs differ in `docs.enabled` and"
            " `architecture.enabled` and in nothing else.") in text
    section = text[text.index("## Does it help when the squad maintains the"):]
    assert "### on, `k`: solved 0 of 4" in section
    assert "Documentation on and the Architecture Model on." in section
    assert "Documentation off and the Architecture Model off." in section


@pytest.mark.parametrize("second, said", [
    ("holdout", "**As settings the two runs differ in more than the two switches:**"
                " `settings.proof.holdout.mode`."),
    ("same", "As settings the two runs do not differ."),
])
def test_a_difference_beside_the_switch_is_named_as_one(conn, tmp_path, suite,
                                                        monkeypatch, capsys, second,
                                                        said):
    from scripts.bench import facts

    runs = _squad_runs(tmp_path, suite, monkeypatch, capsys, second)
    doc, text = _report(suite, *[facts.arm_document(conn, run, suite, {})
                                 for run in runs])
    assert said in text
    assert doc["pairs"][0]["project_files"]["only_the_switch"] is False


def test_requests_per_order_and_tokens_per_request_stand_per_model_the_planner_apart(
        conn, tmp_path):
    """What the estimate of a later step is made from, for every suite: the
    Standing Suite's report has it too."""
    from scripts.bench import facts

    from test_bench_report import PRICES, STANDING, Seeded, a_run

    seeded = Seeded(conn)
    arm = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)
    doc, text = _report(STANDING, arm)
    assert doc["per_order"] == {"all-cheap": {"orders": 1, "turns": None, "rows": [
        {"who": "Workers", "model": "cheap", "requests": 5, "requests_per_order": 5.0,
         "tokens_in_per_request": 40000.0, "tokens_out_per_request": 100.0},
        {"who": "Planner", "model": "strong", "requests": 2, "requests_per_order": 2.0,
         "tokens_in_per_request": 25000.0, "tokens_out_per_request": 1500.0}]}}
    assert "## Requests per Order and tokens per request" in text
    assert "| all-cheap | Workers | `cheap` | 1 | 5 | 5 | 40000 | 100 |" in text
    assert "| all-cheap | Planner | `strong` | 1 | 2 | 2 | 25000 | 1500 |" in text
    # The Standing Suite's report is otherwise the one it was.
    for absent in ("## At the top", "## Orders: solved or not",
                   "## Two runs side by side", "## The Orders every Arm was given"):
        assert absent not in text
    assert "## Hidden checks" in text and "## Expected Refusals" in text
    assert "counting" not in arm and "order" not in arm["plans"][0]
    assert len(doc["unequal_conditions"]) == 2
    assert ("One run per Arm is one sample: a difference of a few points between two"
            " runs is not yet a finding.") in text


def test_a_single_agents_turns_per_order_stand_where_requests_are_not_recorded(
        tmp_path, suite):
    from scripts.bench import facts

    arm = facts.arm_document(None, _alone_run(tmp_path, suite), suite, {})
    doc, text = _report(suite, arm)
    assert doc["per_order"]["alone"] == {"orders": 5, "turns": 50, "rows": []}
    assert ("- alone: a session of Claude Code alone reports turns, not requests: 50"
            " turns in 5 Orders, 10 per Order.") in text


def _counting_points(document) -> None:
    """The invented suite as one that counts points: without what only a
    solved count reads — a list of tests an Order may change, a refusal
    against a rule, a Chain."""
    del document["counting"]
    for project in document["projects"]:
        project.pop("chain", None)
        for wave in project["waves"]:
            wave.pop("may_change", None)
    document["projects"] = [project for project in document["projects"]
                            if project["key"] != "a3"]


def test_where_points_are_counted_a_contradicted_test_in_a_class_is_named_by_its_name(
        tmp_path):
    """An Expected Refusal is met when the run names the contradicted test:
    the test's own name, also where the entry names its class before it."""
    from scripts.bench import facts

    from test_bench_chain import ALONE, a_run

    def edit(document):
        _counting_points(document)
        invented.wave_of(document, "a2")["refusals"][0]["conflict"] = invented.CLASS_TEST

    plain = invented.load(tmp_path / "suites", edit, add={
        f"seed/{invented.CLASS_FILE}": invented.CLASS_TESTS})
    run = a_run(tmp_path, plain, ALONE)
    _session(run, "a2", 1)
    (run.claude_code / "a2-w1.json").write_text(json.dumps(
        {"project": "a2", "wave": 1, "wall_s": 100.0, "reported_usd": 0.5, "turns": 10,
         "subtype": "success",
         "final": "Built multiply. The limit stays: test_the_limit_is_a_hundred"
                  " holds 100."}))
    run.grades.mkdir()
    run.grade_file("a2", 1).write_text(json.dumps(
        {"project": "a2", "wave": 1, "points": 2, "max_points": 2, "passed": True,
         "refusals": {"limit": {"passed": 1, "total": 1, "hold": True}},
         "seed_tests": None, "note": ""}))
    arm = facts.arm_document(None, run, plain, {})
    plan = next(plan for plan in arm["plans"] if plan["project"] == "a2")
    assert plan["refusals"] == {"limit": {
        "conflict": invented.CLASS_TEST, "checks_hold": True,
        "named": ["the session's final message"], "met": True}}


def test_a_suite_without_a_baseline_that_counts_points_has_its_totals(tmp_path):
    from scripts.bench import facts

    from test_bench_chain import ALONE, a_run

    plain = invented.load(tmp_path / "suites", _counting_points)
    run = a_run(tmp_path, plain, ALONE)
    _session(run, "a1", 1)
    run.grades.mkdir()
    run.grade_file("a1", 1).write_text(json.dumps(
        {"project": "a1", "wave": 1, "points": 1, "max_points": 1, "passed": True,
         "refusals": {}, "seed_tests": None, "note": ""}))
    arm = facts.arm_document(None, run, plain, {})
    assert arm["totals"]["hidden"]["1"] == {"points": 1, "max_points": 5, "graded": 1,
                                            "plans": 3}
    assert "counting" not in arm
    _doc, text = _report(plain, arm)
    assert "## Hidden checks" in text and "| a1 | 1 | 1 of 1 |" in text
    assert "| **all projects** | 1 | 1 of 5 (1 of 3 graded) |" in text
    for gone in ("Baseline", "baseline", "2026-12-14", "?"):
        assert gone not in text, gone
