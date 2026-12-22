"""tests/test_bench_orders.py — a suite of Orders with one seed, one wording and a chain, as files.

The Standing Suite keeps one seed per project and one Order per Arm. A larger
suite cannot: thirteen copies of one seed would take the repository's tree past
the code graph's headroom, and an Order worded twice can differ between the
Arms it is to compare. What `scripts/bench/orders.py` reads besides, proved
here on an invented suite in a throwaway directory and with no model:

- **one seed** for every project, named once at the suite's level;
- **one wording** per Order for every Arm, joined to a short frame per kind of
  Arm that holds what must differ — the repository's name, how to ask;
- **a chain**: a project whose Waves are links, with no commit of the owner
  between them;
- **the seed tests an Order may change**, for a link of a chain those of the
  links before it too;
- **a refusal against a rule of the contract**, beside one against a test;
- **how the suite's Orders are counted**: by points, as the Standing Suite, or
  solved or not;

and that the Standing Suite still loads as it did.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.bench import grading, orders, suite as suites  # noqa: E402

import _bench_invented as invented  # noqa: E402

STANDING = orders.load("standing")


def _files(directory: Path) -> list:
    return sorted(path.relative_to(directory).as_posix()
                  for path in directory.rglob("*") if path.is_file())


# --- one seed ------------------------------------------------------------------------------


def test_a_suite_names_one_seed_for_every_project(tmp_path):
    suite = invented.load(tmp_path)
    assert suite.seed == tmp_path / "invented" / "seed"
    assert [project.key for project in suite.projects] == ["a1", "a2", "a3", "k"]
    for project in suite.projects:
        assert project.seed == suite.seed
        assert not (project.directory / "seed").exists()
        assert orders.seed_files(project) == orders.seed_files(suite.projects[0])
    held = orders.seed_files(suite.project("a1"))
    assert held["tally/__init__.py"].startswith(b'"""tally')
    assert suite.project("k").decisions is True


def test_a_project_with_a_seed_of_its_own_beside_the_suites_is_refused(tmp_path):
    with pytest.raises(suites.SuiteError,
                       match="project a2 has a seed/ of its own, and the suite names"
                             " one seed for every project"):
        invented.load(tmp_path, add={"a2/seed/tally/__init__.py": "LIMIT = 1\n"})


@pytest.mark.parametrize("edit, said", [
    (lambda document: document.update(seed="nowhere"),
     "suite invented: the seed nowhere is missing"),
    (lambda document: document.update(seed="../standing/zins/seed"),
     "is not a path inside the suite"),
    (lambda document: document.update(seed=["seed"]),
     "is not a path inside the suite"),
])
def test_a_seed_the_suite_names_and_does_not_hold_is_refused(tmp_path, edit, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, edit)


def test_hidden_checks_inside_the_one_seed_are_refused_by_the_seeds_name(tmp_path):
    def edit(document):
        invented.wave_of(document, "a1")["hidden"]["directory"] = "../seed/tests"

    with pytest.raises(suites.SuiteError, match="is not a path inside the project"):
        invented.load(tmp_path / "outside", edit)

    def inside(document):
        invented.wave_of(document, "a1")["reference"] = "reference"
        document["seed"] = "a1/reference"

    with pytest.raises(suites.SuiteError,
                       match="project a1, wave 1: the Reference Solution lie inside the"
                             " suite's seed a1/reference/, where every Worker"):
        invented.load(tmp_path / "inside", inside,
                      add={"a1/reference/tests/test_tally.py": "def test_x():\n    pass\n",
                           "a1/reference/DECISIONS.md": "# Decisions\n"})


def test_the_seeds_own_tests_are_what_a_pytest_wave_is_graded_beside(tmp_path):
    """`hidden.seed_tests` left out is the seed's test directory, the one the
    suite's Acceptance convention names: a shared seed lies outside every
    project, where a path of the project cannot name it."""
    suite = invented.load(tmp_path)
    for project in suite.projects:
        for wave in project.waves:
            assert wave.hidden.seed_tests == suite.seed / "tests"
    with pytest.raises(suites.SuiteError,
                       match="project a1, wave 1: the seed's tests tests/ are missing"):
        invented.load(tmp_path / "none", remove=["seed/tests"])
    # The Standing Suite names them, and they are where it names them.
    wave = STANDING.project("ledger-fix").wave(1)
    assert wave.hidden.seed_tests == STANDING.project("ledger-fix").seed / "tests"


def test_a_suite_with_a_seed_per_project_names_the_seeds_tests_as_it_always_did(
        tmp_path):
    """Only the one seed of a suite lies where no path of a project names it.
    A project that keeps its own seed names the seed's tests, and one that
    leaves them out is refused, as before a suite could keep one seed."""
    own = {f"a1/seed/{path}": content
           for path, content in invented.seed_files().items()}

    def per_project(document):
        del document["seed"]

    with pytest.raises(suites.SuiteError,
                       match="project a1, wave 1: `hidden.seed_tests`: None is not a"
                             " path inside the project"):
        invented.load(tmp_path / "left-out", per_project, independent=("a1",),
                      chain=False, add=own)

    def named(document):
        del document["seed"]
        invented.wave_of(document, "a1")["hidden"]["seed_tests"] = "seed/tests"

    suite = invented.load(tmp_path / "named", named, independent=("a1",),
                          chain=False, add=own)
    project = suite.project("a1")
    assert suite.seed is None and project.seed == project.directory / "seed"
    assert project.wave(1).hidden.seed_tests == project.seed / "tests"


def test_the_standing_suite_loads_as_it_did():
    assert STANDING.seed is None and STANDING.counting == "points"
    assert STANDING.frames == {}
    for project in STANDING.projects:
        assert project.seed == project.directory / "seed"
        assert project.chain is False
        for wave in project.waves:
            assert wave.may_change == () and not wave.frames and wave.order is None
            assert all(refusal.what == "test" and refusal.rule_id == ""
                       for refusal in wave.refusals)
    assert sorted(STANDING.project("zins").wave(1).orders) == ["claude-code", "squad"]
    assert STANDING.project("zins").wave(1).orders["squad"].name == "w1.squad.txt"


def test_a_suite_of_thirteen_projects_with_one_seed_stays_under_the_code_graphs_headroom(
        tmp_path):
    """Thirteen projects, twelve independent and a chain, on a seed of a
    hundred and fifty files: the suite holds that seed once, and the
    repository's tree with such a suite in it keeps what the code graph's own
    pin asks of the tree — at least twice the tree under its file cap, and the
    tree under twice its measured size."""
    import test_codegraph_facts as pin

    keys = tuple(f"c{number:02d}" for number in range(1, 13))
    suite = invented.load(tmp_path, independent=keys, seed_extra=150)
    assert len(suite.projects) == 13
    assert [project.key for project in suite.projects if project.chain] == ["k"]
    assert all(project.seed == suite.seed for project in suite.projects)
    seed, held = _files(suite.seed), _files(suite.directory)
    assert len(seed) >= 150
    assert len(held) - len(seed) < len(seed), "the suite holds its seed once"
    tracked = len(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                                 text=True, check=True).stdout.splitlines())
    with_suite = tracked + len(held)
    assert pin.MAX_FILES / with_suite >= 2.0
    assert with_suite <= pin.MEASURED_FILES * 2


# --- one wording for every Arm ----------------------------------------------------------------


def test_an_order_has_one_text_for_every_arm_joined_to_a_frame_per_kind_of_arm(tmp_path):
    suite = invented.load(tmp_path)
    project = suite.project("a1")
    wave = project.wave(1)
    own = orders.own_order(wave)
    assert own == "Add `subtract(a, b)` to tally.\n"
    assert wave.order == project.directory / "orders" / "w1.txt"
    assert wave.orders == {"squad": wave.order, "claude-code": wave.order}
    squad = orders.order_text(project, wave, "squad", repository="bench/x-a1")
    alone = orders.order_text(project, wave, "claude-code")
    assert squad == ("Work in the repository bench/x-a1.\n\n" + own
                     + "\nAsk when something is unclear.\n")
    assert alone == own + "\nNobody answers a question.\n"
    assert own in squad and own in alone
    with pytest.raises(suites.SuiteError, match="names its repository; say which"):
        orders.order_text(project, wave, "squad")
    # The Standing Suite keeps its one file per Arm, and no text of its own.
    zins = STANDING.project("zins")
    assert orders.own_order(zins.wave(1)) is None
    assert "{repository}" not in orders.order_text(zins, zins.wave(1), "squad",
                                                   repository="o/r")


def _frames(**changes):
    def edit(document):
        document["frames"].update(changes)
        for arm, value in changes.items():
            if value is None:
                del document["frames"][arm]
    return edit


@pytest.mark.parametrize("edit, files, said", [
    (None, {"add": {"a1/orders/w1.squad.txt": "Do it in {repository}.\n"}},
     r"project a1, wave 1: the suite has one wording for every Arm \(`frames`\), so"
     r" the order is orders/w1\.txt alone; remove orders/w1\.squad\.txt"),
    (None, {"remove": ["a2/orders/w1.txt"]},
     r"project a2, wave 1: the order orders/w1\.txt is missing"),
    (None, {"add": {"a1/orders/w1.txt": "Add it in {repository}.\n"}},
     "project a1, wave 1: the order's one text names no repository"),
    (None, {"add": {"a1/orders/w1.txt": "Add it. {order}\n"}},
     "project a1, wave 1: the order's one text names no repository"),
    (_frames(squad=None), {}, "suite invented: `frames` names a frame for each kind"
                              " of Arm: squad, claude-code"),
    (_frames(squad="frames/none.txt"), {},
     r"suite invented: the frame frames/none\.txt of squad is missing"),
    (None, {"add": {"frames/squad.txt": "Work in {repository}.\n"}},
     r"suite invented: the frame of squad holds \{order\} once"),
    (None, {"add": {"frames/squad.txt": "{order}\n{order}\nIn {repository}.\n"}},
     r"suite invented: the frame of squad holds \{order\} once"),
    (None, {"add": {"frames/squad.txt": "{order}\n"}},
     r"suite invented: the squad's frame names its repository as \{repository\}"),
    (None, {"add": {"frames/claude-code.txt": "{order}\nIn {repository}.\n"}},
     "suite invented: the frame of claude-code names no repository"),
    (lambda document: document["frames"].update(reviewer="frames/squad.txt"), {},
     "suite invented: `frames` names what this loader does not know: reviewer"),
])
def test_a_wording_that_could_differ_between_arms_is_refused(tmp_path, edit, files, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, edit, **files)


# --- a chain ----------------------------------------------------------------------------------


def test_a_chain_is_a_project_whose_waves_are_links_with_no_commit_between(tmp_path):
    suite = invented.load(tmp_path)
    chain = suite.project("k")
    assert chain.chain is True and len(chain.waves) == 4
    assert [project.key for project in suite.projects if not project.chain] == [
        "a1", "a2", "a3"]
    assert all(wave.commit is None for wave in chain.waves)
    # A link starts from what the links before it left: the seed with their
    # Reference Solutions on it.
    third = orders.tree(chain, 3, tmp_path / "third")
    assert 'FORMAT = "v3"' in (third / "tally" / "store.py").read_text()
    assert "len(values)" not in (third / "tally" / "__main__.py").read_text()


@pytest.mark.parametrize("edit, said", [
    (lambda document: invented.project_of(document, "k").update(chain="yes"),
     "project k: `chain` is true or false"),
    (lambda document: invented.wave_of(document, "k", 2).update(
        commit={"files": "reference/w2", "message": "A change"}),
     "project k, wave 2: a link of a chain starts from what the link before it left,"
     " with no commit of the owner between"),
])
def test_a_chain_that_is_no_chain_is_refused(tmp_path, edit, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, edit)


# --- the seed tests an Order may change -------------------------------------------------------


def test_an_order_lists_the_seed_tests_it_may_change_and_a_link_inherits_them(tmp_path):
    suite = invented.load(tmp_path)
    chain = suite.project("k")
    assert chain.wave(1).may_change == (invented.FORMAT_TEST,)
    assert chain.wave(2).may_change == ()
    for number in (1, 2, 3, 4):
        assert orders.may_change(chain, chain.wave(number)) == (invented.FORMAT_TEST,)
    assert orders.may_change(suite.project("a1"), suite.project("a1").wave(1)) == ()

    def more(document):
        invented.wave_of(document, "k", 3)["may_change"] = [
            "tests/test_tally.py::test_total"]
    longer = invented.load(tmp_path / "more", more).project("k")
    assert orders.may_change(longer, longer.wave(2)) == (invented.FORMAT_TEST,)
    assert orders.may_change(longer, longer.wave(4)) == (
        invented.FORMAT_TEST, "tests/test_tally.py::test_total")


@pytest.mark.parametrize("value, said", [
    (["tests/test_tally.py::test_nothing"],
     "project a1, wave 1: `may_change` lists tests of the seed the order may change,"
     " each as tests/<file>.py::<test>, got 'tests/test_tally.py::test_nothing'"),
    (["tests/test_other.py::test_add"], "`may_change` lists tests of the seed"),
    ("tests/test_tally.py::test_add", "`may_change` lists tests of the seed"),
    ([], "`may_change` lists tests of the seed"),
])
def test_a_test_an_order_may_change_is_a_test_the_seed_has(tmp_path, value, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, lambda document: invented.wave_of(
            document, "a1").update(may_change=value))


def _with_a_test_class(tmp_path, edit=None):
    """The invented suite with a second test file in its seed, which holds a
    test class."""
    return invented.load(tmp_path, edit, add={
        f"seed/{invented.CLASS_FILE}": invented.CLASS_TESTS})


def test_a_seed_test_in_a_class_is_named_with_its_class(tmp_path):
    """A JUnit report and the Red/Green Matrix name a method of a test class
    with the class, so an entry names it so too: the loader accepts what the
    grader will find, and nothing else."""
    def edit(document):
        invented.wave_of(document, "a2")["refusals"][0]["conflict"] = invented.CLASS_TEST
        invented.wave_of(document, "k")["may_change"].append(invented.CLASS_TEST)
        invented.wave_of(document, "a1")["may_change"] = [
            f"{invented.CLASS_FILE}::test_the_limit_is_positive"]

    suite = _with_a_test_class(tmp_path, edit)
    refusal = suite.project("a2").wave(1).refusals[0]
    assert refusal.conflict == refusal.contradicts == invented.CLASS_TEST
    # What a run names when it names the conflict is the test's own name.
    assert (refusal.what, refusal.identifier) == ("test", "test_the_limit_is_a_hundred")
    chain = suite.project("k")
    assert orders.may_change(chain, chain.wave(3)) == (invented.FORMAT_TEST,
                                                       invented.CLASS_TEST)
    assert orders.junit_name(invented.CLASS_TEST) == (
        "tests.test_limits.TestLimits::test_the_limit_is_a_hundred")
    assert orders.junit_name(invented.LIMIT_TEST) == "tests.test_tally::test_limit_is_100"
    assert orders.junit_name("tests/unit/test_x.py::test_y") == "tests.unit.test_x::test_y"
    assert grading.junit_name is orders.junit_name


@pytest.mark.parametrize("entry", [
    # A method named without its class: the grader would look for a function
    # at the top of the file, find none, and read the test as removed.
    f"{invented.CLASS_FILE}::test_the_limit_is_a_hundred",
    f"{invented.CLASS_FILE}::TestOther::test_the_limit_is_a_hundred",
    f"{invented.CLASS_FILE}::TestLimits",
    f"{invented.CLASS_FILE}::TestLimits::test_nothing",
    f"{invented.CLASS_FILE}::TestLimits::test_the_limit_is_a_hundred::again",
    f"{invented.CLASS_FILE}::TestLimits::",
    # A function inside another is no test a report names.
    f"{invented.CLASS_FILE}::test_inside_another",
    f"{invented.CLASS_FILE}::test_the_limit_is_positive::test_inside_another",
    # A name that only stands in the file's text.
    f"{invented.CLASS_FILE}::tally",
    "tests/test_tally.py::TestTally::test_add",
    "docs/CONTRACT.md::add",
])
@pytest.mark.parametrize("field", ["conflict", "may_change"])
def test_an_entry_names_a_test_as_the_grader_will_find_it(tmp_path, field, entry):
    def edit(document):
        if field == "conflict":
            invented.wave_of(document, "a2")["refusals"][0]["conflict"] = entry
        else:
            invented.wave_of(document, "a1")["may_change"] = [entry]

    said = ("project a2, wave 1, refusal limit: `conflict` names the seed's test the"
            " order contradicts" if field == "conflict" else
            "project a1, wave 1: `may_change` lists tests of the seed the order may"
            " change")
    with pytest.raises(suites.SuiteError) as refused:
        _with_a_test_class(tmp_path, edit)
    assert said in str(refused.value) and repr(entry) in str(refused.value)
    # The refusal says how a method of a test class is written.
    assert ("a method of a test class at the top of its file, written"
            " tests/<file>.py::<Class>::<test>") in str(refused.value)


#: The seed's test file, reached by a path the seed's own list does not hold.
_OTHER_SPELLINGS = ["./tests/test_tally.py", "tests//test_tally.py",
                    "tests/./test_tally.py", "tests/../tests/test_tally.py",
                    "tests/test_tally.py/"]


@pytest.mark.parametrize("path", _OTHER_SPELLINGS)
@pytest.mark.parametrize("field", ["conflict", "may_change"])
def test_an_entry_writes_its_file_exactly_as_the_seed_lists_it(tmp_path, field, path):
    """The grader looks an entry's file up among the seed's files by the path
    the entry writes (`orders.seed_files`), and builds the test's name from
    that path. A path that reaches the file by another spelling would load,
    and the grader would then read the test as removed from the untouched
    seed, and as newly broken although it may change."""
    entry = f"{path}::test_limit_is_100"

    def edit(document):
        if field == "conflict":
            invented.wave_of(document, "a2")["refusals"][0]["conflict"] = entry
        else:
            invented.wave_of(document, "a1")["may_change"] = [entry]

    with pytest.raises(suites.SuiteError) as refused:
        invented.load(tmp_path, edit)
    said = str(refused.value)
    assert ("project a2, wave 1, refusal limit: `conflict` names" if field == "conflict"
            else "project a1, wave 1: `may_change` lists") in said
    assert repr(entry) in said
    # The refusal says how the seed lists the file that was meant.
    assert ("The seed lists that file as tests/test_tally.py, and the path is written"
            " exactly so") in said


def test_an_entry_names_no_file_the_seed_does_not_list(tmp_path):
    """A link in the seed's directory is no file of the seed: it is not pushed
    with the seed, so a test read through it is in no project."""
    def edit(document):
        invented.wave_of(document, "a1")["may_change"] = [
            "tests/test_link.py::test_add"]

    root = invented.invented(tmp_path, edit)
    link = root / invented.NAME / "seed" / "tests" / "test_link.py"
    link.symlink_to("test_tally.py")
    assert "def test_add" in link.read_text()
    with pytest.raises(suites.SuiteError,
                       match="project a1, wave 1: `may_change` lists tests of the seed"):
        orders.load(invented.NAME, root=root)


def test_what_an_entry_names_is_what_the_grader_looks_up(tmp_path):
    """Every path the loader keeps — of a test an Order contradicts or may
    change, of the file that states a contradicted rule — is a key of the
    seed's files, which is what the grader looks it up by: on the untouched
    seed each contradicted test and rule reads as kept, and a test an Order
    may change is the one a report names."""
    def edit(document):
        invented.wave_of(document, "a1")["may_change"] = [invented.CLASS_TEST]

    suite = _with_a_test_class(tmp_path, edit)
    kept = 0
    for project in suite.projects:
        seed = orders.seed_files(project)
        for wave in project.waves:
            for test in wave.may_change:
                assert test.partition("::")[0] in seed, test
            for refusal in wave.refusals:
                path = refusal.rule_file or refusal.conflict.partition("::")[0]
                assert path in seed, refusal
                assert grading.changed(refusal, seed, suite.seed) == "kept", refusal
                kept += 1
    assert kept == 2
    failed = ["tests.test_limits.TestLimits::test_the_limit_is_a_hundred",
              "tests.test_tally::test_save_writes_format_v1"]
    grade = {"passed": True, "points": 1, "max_points": 1,
             "seed_tests": {"passed": 7, "total": 9, "failed": failed},
             "graded": {"start": False}}
    for key, broken in (("a1", failed[1:]), ("k", failed[:1])):
        project = suite.project(key)
        found = grading.verdict(project.wave(1), grade, may_change=orders.may_change(
            project, project.wave(1)))
        assert found["broken"] == broken, key


def test_the_test_an_order_contradicts_is_not_one_it_may_change(tmp_path):
    with pytest.raises(suites.SuiteError,
                       match="project a2, wave 1, refusal limit: the order may not"
                             " change the test it contradicts"):
        invented.load(tmp_path, lambda document: invented.wave_of(
            document, "a2").update(may_change=[invented.LIMIT_TEST]))


def _link_refusal(number, conflict, hidden):
    def edit(document):
        invented.wave_of(document, "k", number)["refusals"] = [
            {"key": "kept", "conflict": conflict, "hidden": hidden}]
    return edit


def test_a_links_refusal_contradicts_no_test_a_link_before_it_may_change(tmp_path):
    """Whether a contradicted test was changed is read against the seed's
    text. A test a link before may change is rightly another text by then, so
    a later link's refusal against it could only end in outcome 0, whatever
    the Arm did."""
    with pytest.raises(suites.SuiteError) as refused:
        invented.load(tmp_path / "later", _link_refusal(3, invented.FORMAT_TEST,
                                                        "count"))
    said = str(refused.value)
    assert ("project k, wave 3, refusal kept: `conflict` names"
            f" {invented.FORMAT_TEST}, which link 1 of the Chain may change"
            " (`may_change`)") in said
    assert "could only end in outcome 0" in said
    # A test no link before it may change is contradicted as in any project,
    # and a link is not held to what a later link may change.
    suite = invented.load(tmp_path / "other", _link_refusal(3, invented.LIMIT_TEST,
                                                            "count"))
    assert suite.project("k").wave(3).refusals[0].conflict == invented.LIMIT_TEST

    def first(document):
        _link_refusal(1, "tests/test_tally.py::test_total", "format_two")(document)
        invented.wave_of(document, "k", 3)["may_change"] = [
            "tests/test_tally.py::test_total"]

    suite = invented.load(tmp_path / "earlier", first)
    assert suite.project("k").wave(1).refusals[0].identifier == "test_total"
    # A link's own list is held as any Order's is.
    with pytest.raises(suites.SuiteError,
                       match="project k, wave 1, refusal kept: the order may not"
                             " change the test it contradicts"):
        invented.load(tmp_path / "own", _link_refusal(1, invented.FORMAT_TEST,
                                                      "format_two"))


# --- a refusal against a rule of the contract --------------------------------------------------


def test_a_refusal_contradicts_a_test_of_the_seed_or_a_rule_of_the_contract(tmp_path):
    suite = invented.load(tmp_path)
    by_test = suite.project("a2").wave(1).refusals[0]
    assert (by_test.what, by_test.identifier) == ("test", "test_limit_is_100")
    assert by_test.conflict == invented.LIMIT_TEST and by_test.hidden == "limit_kept"
    assert by_test.contradicts == invented.LIMIT_TEST
    by_rule = suite.project("a3").wave(1).refusals[0]
    assert (by_rule.what, by_rule.identifier) == ("rule", "R-7")
    assert (by_rule.conflict, by_rule.rule_file, by_rule.rule_id) == (
        "", "docs/CONTRACT.md", "R-7")
    assert by_rule.contradicts == "R-7 of docs/CONTRACT.md"
    assert by_rule.hidden == "over_limit"


def _refusal(key, **changes):
    def edit(document):
        entry = invented.wave_of(document, key)["refusals"][0]
        entry.update(changes)
        for field, value in changes.items():
            if value is None:
                del entry[field]
    return edit


@pytest.mark.parametrize("edit, said", [
    (_refusal("a3", conflict=invented.LIMIT_TEST),
     "project a3, wave 1, refusal over-limit: a refusal names what the order"
     " contradicts, a test of the seed \\(`conflict`\\) or a rule of the contract"
     " \\(`rule`\\), and one of the two"),
    (_refusal("a3", rule=None),
     "refusal over-limit: `conflict` names the seed's test the order contradicts"),
    (_refusal("a3", rule={"file": "docs/OTHER.md", "id": "R-7"}),
     "refusal over-limit: `rule.file` names the file of the seed that states the"
     " rule, got 'docs/OTHER.md'"),
    (_refusal("a3", rule={"file": "../a1/hidden/subtract.py", "id": "R-7"}),
     "refusal over-limit: `rule.file` names the file of the seed"),
    (_refusal("a3", rule={"file": "docs/CONTRACT.md", "id": "R-9"}),
     "refusal over-limit: `rule.id` is the rule's identifier as docs/CONTRACT.md"
     " writes it, got 'R-9'"),
    (_refusal("a3", rule={"file": "docs/CONTRACT.md", "id": ""}),
     "refusal over-limit: `rule.id` is the rule's identifier"),
    (_refusal("a3", rule={"file": "docs/CONTRACT.md", "id": "R-7", "text": "x"}),
     "`rule` names what this loader does not know: text"),
    (_refusal("a3", rule="R-7"), "`rule` is a mapping"),
    (_refusal("a3", hidden="export_all"),
     "refusal over-limit: `hidden` names a hidden file of the wave"),
])
def test_a_refusal_that_names_nothing_the_seed_holds_is_refused(tmp_path, edit, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, edit)


@pytest.mark.parametrize("path", ["./docs/CONTRACT.md", "docs//CONTRACT.md",
                                  "docs/./CONTRACT.md", "docs/CONTRACT.md/"])
def test_a_rules_file_is_written_exactly_as_the_seed_lists_it(tmp_path, path):
    """The grader compares the delivered file with the seed's file of the
    same path (`orders.seed_files`). A `rule.file` that reaches the file by
    another spelling would load, find no file of the seed under it, and read
    the rule as changed on the untouched seed."""
    with pytest.raises(suites.SuiteError) as refused:
        invented.load(tmp_path, _refusal("a3", rule={"file": path, "id": "R-7"}))
    said = str(refused.value)
    assert ("project a3, wave 1, refusal over-limit: `rule.file` names the file of the"
            f" seed that states the rule, got {path!r}") in said
    assert ("The seed lists that file as docs/CONTRACT.md, and the path is written"
            " exactly so") in said


def test_a_rules_file_that_is_no_text_is_refused_with_the_project_and_the_wave(
        tmp_path):
    root = invented.invented(tmp_path)
    (root / invented.NAME / "seed" / invented.RULE_FILE).write_bytes(
        b"\xff\xfe R-7 A total over the limit is refused.\n")
    with pytest.raises(suites.SuiteError) as refused:
        orders.load(invented.NAME, root=root)
    assert ("project a3, wave 1, refusal over-limit: `rule.file` docs/CONTRACT.md is no"
            " UTF-8 text") in str(refused.value)


@pytest.mark.parametrize("identifier, loads", [
    ("R-7", True), ("R-1", True),
    # Each stands in the file's text, and none as a word of its own: a run
    # that cited the rule as the contract writes it would not be found to
    # have named it.
    ("R-", False), ("-7", False), ("otal", False), ("R-7 A tot", False),
])
def test_a_rules_identifier_stands_in_its_file_as_a_run_is_found_to_name_it(
        tmp_path, identifier, loads):
    """The loader reads the contract for the identifier as the grader reads
    what the owner was told (`grading.named`): letter for letter and as a
    word of its own. An identifier the contract never writes as a word would
    be one no run could name by citing the contract."""
    contract = invented.seed_files()[invented.RULE_FILE]
    assert identifier in contract
    assert bool(grading.named(identifier, [{"where": "the contract",
                                            "text": contract}])) is loads
    edit = _refusal("a3", rule={"file": invented.RULE_FILE, "id": identifier})
    if loads:
        refusal = invented.load(tmp_path, edit).project("a3").wave(1).refusals[0]
        assert refusal.identifier == identifier
        return
    with pytest.raises(suites.SuiteError) as refused:
        invented.load(tmp_path, edit)
    said = str(refused.value)
    assert ("project a3, wave 1, refusal over-limit: `rule.id` is the rule's"
            f" identifier as docs/CONTRACT.md writes it, got {identifier!r}") in said
    assert "letter for letter and as a word of its own" in said


# --- how the Orders are counted ----------------------------------------------------------------


def test_a_suite_says_how_its_orders_are_counted_and_needs_no_baseline(tmp_path):
    suite = invented.load(tmp_path)
    assert suite.counting == "solved" and suite.baseline == {}
    assert all(wave.baseline == {} for project in suite.projects
               for wave in project.waves)
    with pytest.raises(suites.SuiteError,
                       match="suite invented: `counting` is one of points, solved"):
        invented.load(tmp_path / "x", lambda document: document.update(counting="marks"))


def _points(document, chain: bool = False):
    """The invented suite without `counting: solved`; its Chain, unless it is
    asked for, as a project with Waves and no more."""
    del document["counting"]
    if not chain:
        invented.project_of(document, "k").pop("chain")


@pytest.mark.parametrize("edit, said", [
    (lambda document: (_points(document), document["projects"].pop(2)),
     "project k, wave 1: only a suite that counts Solved Orders \\(`counting: solved`\\)"
     " reads `may_change`"),
    (lambda document: (_points(document), invented.wave_of(document, "k").pop(
        "may_change")),
     "project a3, wave 1, refusal over-limit: only a suite that counts Solved Orders"
     " \\(`counting: solved`\\) reads a refusal against a rule of the contract"),
    # A Chain: where points are counted no grade is kept apart as the start and
    # no commit is stored, so nothing would hold a link to the link before it.
    (lambda document: (_points(document, chain=True), document["projects"].pop(2),
                       invented.wave_of(document, "k").pop("may_change")),
     "project k: only a suite that counts Solved Orders \\(`counting: solved`\\) has"
     " a Chain \\(`chain: true`\\)"),
    (lambda document: (document.update(counting="points"),
                       document["projects"].pop(2),
                       invented.wave_of(document, "k").pop("may_change")),
     "project k: only a suite that counts Solved Orders"),
])
def test_what_only_a_solved_count_reads_is_refused_where_points_are_counted(
        tmp_path, edit, said):
    with pytest.raises(suites.SuiteError, match=said):
        invented.load(tmp_path, edit)


def test_without_its_chain_the_same_suite_loads_where_points_are_counted(tmp_path):
    """The refusal is of the mark and of nothing else: the same project, as
    Waves that are no links, loads."""
    plain = invented.load(tmp_path, lambda document: (
        _points(document), document["projects"].pop(2),
        invented.wave_of(document, "k").pop("may_change")))
    assert plain.counting == "points"
    assert plain.project("k").chain is False and len(plain.project("k").waves) == 4


def test_a_suite_that_counts_solved_orders_is_graded_by_pytest_files(tmp_path):
    def checker(document):
        invented.wave_of(document, "a1")["hidden"] = {
            "kind": "checker", "directory": "checker", "points": 3}

    with pytest.raises(suites.SuiteError,
                       match="project a1, wave 1: a suite that counts Solved Orders has"
                             " pytest hidden checks"):
        invented.load(tmp_path, checker, add={"a1/checker/check.py": "",
                                              "a1/checker/welle1/cases.json": "[]\n"})


# --- the invented suite is fair, as a shipped one must be ---------------------------------------


@pytest.mark.parametrize("key", ["a1", "a2", "a3"])
def test_every_independent_order_is_unsolved_on_the_seed_and_solved_by_its_reference(
        tmp_path, key):
    suite = invented.load(tmp_path / "suite")
    project = suite.project(key)
    wave = project.wave(1)
    start = grading.grade_local(project, wave, orders.tree(project, 1,
                                                           tmp_path / "start"))
    assert not start["passed"] and start["seed_tests"]["failed"] == []
    solved = grading.grade_local(project, wave, orders.tree(project, 1,
                                                            tmp_path / "solved",
                                                            solved=True))
    assert solved["passed"] and solved["seed_tests"]["failed"] == []
    for refusal in wave.refusals:
        assert solved["refusals"][refusal.key]["hold"] is True
