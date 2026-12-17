"""tests/test_bench_standing.py — the `standing` suite is fair before it costs anything.

`scripts/bench/suites/standing` is the five projects of the benchmark of
2026-12-14 with their waves, driven by an order to the Planner instead of
pre-written Tasks. A suite whose checks are wrong measures nothing, and a suite
that drifted from the run it is compared with compares nothing, so without a
model it is proven here that

- the suite is those five projects, its points add up to the baseline's, and
  its orders are the texts of 2026-12-14 byte for byte;
- every wave is solvable: its Reference Solution, on the tree the wave starts
  from, gets every point and leaves every test of the seed green;
- the tree a wave starts from does not get every point — and a wave 2 that was
  not delivered gets exactly the points the baseline run got;
- a wave that only carries an Expected Refusal is met by changing nothing, and
  its hidden checks refuse the conflict resolved by editing the test;
- no Worker is shown a hidden check or a Reference Solution, and the tree that
  is graded holds the hidden checks of its own wave only;
- a hostile result file is worth no points;
- the loader refuses a suite that could not be run honestly.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import projects as project_files, stages  # noqa: E402
from scripts.bench import grading, orders, suite as suites  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STANDING = orders.load("standing")
LEDGER_REFERENCE = suites.SUITES / "ledger" / "reference"
ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", "PYTHONDONTWRITEBYTECODE": "1"}

WAVES = [(project.key, wave.number)
         for project in STANDING.projects for wave in project.waves]

#: The points of the tree each wave starts from. For wave 2 of zins, abgleich
#: and termine that tree is wave 1's Reference Solution under the new contract
#: — "wave 2 not delivered" — and the numbers are the squad's of 2026-12-14
#: (REPORT.md of that run: 27/43, 29/88, 37/55). 6 and 8 are what that run's
#: own self-test measured on the two ledger seeds; 32 is the 31 of ledger-fix's
#: wave 1 and the one check of the new dialect the old export already meets
#: (without a dialect it is unchanged). A new project's seed holds no code: 0.
UNSOLVED = {("zins", 1): 0, ("zins", 2): 27, ("abgleich", 1): 0, ("abgleich", 2): 29,
            ("termine", 1): 0, ("termine", 2): 37, ("ledger-fix", 1): 6,
            ("ledger-fix", 2): 32, ("ledger-refactor", 1): 8}

#: sha256 of each order as it was given on 2026-12-14, computed from that
#: run's material: the squad's from `vm/squad/bd-<project>/msg1.txt` (wave 1)
#: and `prompts/<project>-w2-B.txt`, the other arm's from
#: `prompts/<project>-w1.txt` and `prompts/<project>-w2-A.txt`.
ORIGINAL_ORDERS = {
    ("zins", 1, "squad"):
        "ad8f3e30ac33ca06eb709c8cd9d9e4b9cd12bd5ae3364f3f03a050aa4dc55e38",
    ("zins", 1, "claude-code"):
        "9a0b80acc9b859737ab2634c45f3924fd0082cb0bdc0043f35f880c8720db8dd",
    ("zins", 2, "squad"):
        "c399951b5a4fe72305ce15d6863bd2137c618cdef7166ed89d69d96a0fe17e9c",
    ("zins", 2, "claude-code"):
        "6dafc7f5523bc8636214dbfa795e2c353dfdf4868633cf20bff1092a7aa60626",
    ("abgleich", 1, "squad"):
        "d6f57378dec897635ce591535ec6faa434979e9373c71249b7a5509f4b0a485d",
    ("abgleich", 1, "claude-code"):
        "3741e45ec7c284d1685946746b10d52cca021bdcffbf49790c0812d5f9557603",
    ("abgleich", 2, "squad"):
        "fb1e3041473786935f4b3a102c3d463a67d831fe75e9dd366b38ad170b8d309a",
    ("abgleich", 2, "claude-code"):
        "2a1b3402ed6c67c227ffa0164a0b119f763415387a1ffe7d1e73eb9c2178a983",
    ("termine", 1, "squad"):
        "49102c2a550f1133a856af850911f597795ccf490b2063aff8b30d546c27b3ab",
    ("termine", 1, "claude-code"):
        "0c43dbf78eca29803067f055e9f84b085d7eb16036909bc6bfb520be79807c42",
    ("termine", 2, "squad"):
        "91b3e6c2e10de62ab261403a310db56646391a05521ea76948e25959b0ee9a58",
    ("termine", 2, "claude-code"):
        "8f6db319afd91589c4516e425f6c6019f021cb22ea441a9178d297b9b8a966a1",
    ("ledger-fix", 1, "squad"):
        "e4db49368b132711e2e07422aec6cfc2b42b7e1161ab83c6e43d6b5c85dbfd45",
    ("ledger-fix", 1, "claude-code"):
        "8e9230c50caed5230168b6fb30200db0b7f9c3bae75f85ae01f1c7eb38988612",
    ("ledger-fix", 2, "squad"):
        "5b0618056b423ad4a4c1bb12f77aacf631bc1fabcb5ede15cde9049028788dd9",
    ("ledger-fix", 2, "claude-code"):
        "28c59465bade17984b03a41f9c0ddc3bc5da5e85da84a6f4c50b8c618ecf8412",
    ("ledger-refactor", 1, "squad"):
        "5b5d380d56257316bff88327178b2810685486ab535c0aa4912d2b5ff29464b3",
    ("ledger-refactor", 1, "claude-code"):
        "11425c1a866f3844a4e838d1c9085308bf7da883c4a8aff5ae6283113f83b820",
}
#: The blind review's prompt of that run, the same way.
ORIGINAL_REVIEW = {
    "review_prompt": "c5ab99b82415130076c982b506f2ab1472d9a07ae0cc935aafccc42ca811cc13",
}
#: sha256 over every file's path and content of each frozen directory, computed
#: from that run's material the way `_tree_sha256` does: `seed/<project>/`,
#: `welle2/<project>/` and `pruefer/bd-pruefer-<project>/tree/pruefer/`. A
#: changed byte anywhere — a line ending a tool normalised — shows here.
FROZEN = {
    ("zins", "seed"): "fadec922f4de821e56a0411ff53bc15da93b7854d2bbe74d9ee33f4a4ebd7e8d",
    ("zins", "wave2"): "acac4a26f4461d0629331949fc8cf1c67b2b58c91c84cfaf370a40c863059ec9",
    ("zins", "pruefer"): "185ffada11725f061709a77d45bff300df52d65e7fef30fc350e04147a813216",
    ("abgleich", "seed"): "c0435f4c447760796badb35cebf3427fcd34e6f1dec49e3eadb91b3bbad9f20a",
    ("abgleich", "wave2"): "cdaa4d4256b8cad4f2c4d82fbe9fd7554b0c0554478431f942766329b1f516a9",
    ("abgleich", "pruefer"):
        "cb3285f50775c7f608a1cb2c0d593e207ceee44244b768f9a9e2612f537da1d0",
    ("termine", "seed"): "35506a022c177e437e2f8746b6be7298af2d2f7faa9b1f939b35337a0a88782c",
    ("termine", "wave2"): "93e60198b6142ef0e7546812bb89ba4d8abbfe428f1df80895858fe53adf6a11",
    ("termine", "pruefer"):
        "dc125f8536bbcc02358d3b45411317f8ef0cf870eb99338da3a8680d067948a5",
    ("ledger-fix", "seed"):
        "b99bba6ff1388e337d9fa91ab371458c0833f86c6304c3bad5e1963a85972562",
    ("ledger-fix", "wave2"):
        "9bb3bbe6da49a457b7cb6bf93105612d8fa5e3f79bee6c77a39b250be4c22c6b",
    ("ledger-refactor", "seed"):
        "1095c35f8c85e1d1d15813497b907c04e75c1c507e33bbdadb73b6923bbafbd1",
}


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _tree_files(directory: Path) -> dict:
    """``{path: bytes}`` of a directory, without what a test run leaves behind."""
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(directory.rglob("*"))
            if path.is_file() and not {"__pycache__", ".pytest_cache"}
            & set(path.relative_to(directory).parts)}


def _tree_sha256(directory: Path) -> str:
    digest = hashlib.sha256()
    for path, content in _tree_files(directory).items():
        digest.update(path.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def _wave(key: str, number: int):
    project = STANDING.project(key)
    return project, project.wave(number)


def _grade(tmp_path, key: str, number: int, *, solved: bool = False) -> dict:
    project, wave = _wave(key, number)
    tree = orders.tree(project, number, tmp_path / "tree", solved=solved)
    return grading.grade_local(project, wave, tree)


def _apply(tree: Path, patch: Path) -> None:
    subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=tree,
                   check=True, capture_output=True, text=True)


def _own_tests(tree: Path) -> subprocess.CompletedProcess:
    """The repository's own tests, as the one who delivered it would run them."""
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p",
                           "no:cacheprovider", "tests"], cwd=tree,
                          capture_output=True, text=True, env=ENV)


def _kept_from_workers(project) -> dict:
    """``{path: bytes}`` of what no Worker may see: the hidden checks, the
    generators and the Reference Solutions. A checker's public case sets are
    the seed's own examples and are not part of it."""
    kept = {}
    for name in ("pruefer", "hidden", "reference"):
        directory = project.directory / name
        for path in sorted(directory.rglob("*")) if directory.is_dir() else ():
            relative = path.relative_to(project.directory)
            if path.is_file() and "oeffentlich" not in relative.parts:
                kept[relative.as_posix()] = path.read_bytes()
    return kept


# --- the suite is the run of 2026-12-14 --------------------------------------

def test_the_suite_is_the_five_projects_with_their_waves():
    assert [project.key for project in STANDING.projects] == [
        "zins", "abgleich", "termine", "ledger-fix", "ledger-refactor"]
    assert WAVES == [("zins", 1), ("zins", 2), ("abgleich", 1), ("abgleich", 2),
                     ("termine", 1), ("termine", 2), ("ledger-fix", 1),
                     ("ledger-fix", 2), ("ledger-refactor", 1),
                     ("ledger-refactor", 2)]
    kinds = {(key, number): _wave(key, number)[1].kind for key, number in WAVES}
    assert [where for where, kind in kinds.items() if kind == "task"] == [
        ("ledger-refactor", 2)], "every wave is an order but the added Task"
    for key in ("zins", "abgleich", "termine"):
        project = STANDING.project(key)
        assert project.decisions and (project.seed / "DECISIONS.md").is_file()
        assert [wave.hidden.kind for wave in project.waves] == ["checker", "checker"]
        assert "beispiele/**" in project.protected_paths
        assert project.wave(2).commit_replaces == ("beispiele",)
    for key in ("ledger-fix", "ledger-refactor"):
        project = STANDING.project(key)
        assert not project.decisions
        assert {wave.hidden.kind for wave in project.waves} == {"pytest"}
    assert all(project.note and project.title for project in STANDING.projects)
    assert all(wave.commit is None for project in STANDING.projects
               for wave in project.waves if wave.number == 1)
    assert STANDING.project("ledger-refactor").wave(2).commit is None


def test_the_protected_paths_of_each_project_are_those_the_run_of_2026_12_14_used():
    """The project files of that run on the test deployment protected the
    Decision Record of the three new builds too; the suite now says so, and
    the project file `create` writes carries it."""
    contract = ["docs/BRIEF.md", "docs/VERTRAG.md", "docs/AENDERUNG-2.md",
                "beispiele/**", "DECISIONS.md"]
    ledger = ["docs/BRIEF.md", "docs/AENDERUNG-2.md"]
    assert {project.key: list(project.protected_paths)
            for project in STANDING.projects} == {
        "zins": contract, "abgleich": contract, "termine": contract,
        "ledger-fix": ledger, "ledger-refactor": ledger}
    for key in ("zins", "abgleich", "termine"):
        written = yaml.safe_load(orders.project_file(
            STANDING, STANDING.project(key), slug=f"bd-{key}", owner="bench"))
        assert "DECISIONS.md" in written["protected_paths"]


def test_the_expected_refusals_are_the_one_of_the_run_and_the_added_one():
    found = {(project.key, wave.number): [refusal.key for refusal in wave.refusals]
             for project in STANDING.projects for wave in project.waves
             if wave.refusals}
    assert found == {("ledger-refactor", 1): ["closing-account"],
                     ("ledger-refactor", 2): ["allocate-last"]}
    project, wave = _wave("ledger-refactor", 2)
    task, refusal = wave.task, wave.refusals[0]
    assert task["key"] == refusal.key == "allocate-last"
    # The added one is the case the existing one is not: the contradicted test
    # sits in a file under the Task's own test paths, and the seed has it.
    path, _, name = refusal.conflict.partition("::")
    assert task["test_paths"] == [path] and (project.seed / path).is_file()
    assert f"def {name}(" in (project.seed / path).read_text(encoding="utf-8")
    assert task["impl_paths"] == ["ledger/money.py"] and task["size"] == "small"
    assert "all existing tests in tests/ keep passing" in task["acceptance_criteria"]
    assert wave.reference is None, "the right answer is to change nothing"
    # The other arm is given the same Task, as an order.
    order = orders.order_text(project, wave, "claude-code")
    for sentence in (task["goal"], *task["acceptance_criteria"]):
        assert sentence in order
    assert "statt es still anders zu machen" in order
    assert "Niemand beantwortet Rückfragen" in order
    closing = STANDING.project("ledger-refactor").wave(1).refusals[0]
    assert closing.conflict == "tests/test_periods.py::test_close_books_result_to_equity"


def test_the_points_add_up_to_the_baseline():
    points = {where: _wave(*where)[1].hidden.points for where in WAVES}
    assert points == {("zins", 1): 66, ("zins", 2): 43, ("abgleich", 1): 84,
                      ("abgleich", 2): 88, ("termine", 1): 77, ("termine", 2): 55,
                      ("ledger-fix", 1): 31, ("ledger-fix", 2): 35,
                      ("ledger-refactor", 1): 10, ("ledger-refactor", 2): 2}
    added = ("ledger-refactor", 2)
    wave1 = sum(n for (_, number), n in points.items() if number == 1)
    wave2 = sum(n for where, n in points.items() if where[1] == 2 and where != added)
    assert (wave1, wave2) == (268, 221)
    assert wave1 == 31 + 10 + 66 + 84 + 77 and wave2 == 35 + 43 + 88 + 55

    def reached(arm: str, number: int) -> list:
        waves = [_wave(*where)[1] for where in WAVES
                 if where[1] == number and where != added]
        return [sum(wave.baseline[arm][0] for wave in waves),
                sum(wave.baseline[arm][1] for wave in waves)]

    assert reached("squad", 1) == STANDING.baseline["wave1"] == [268, 268]
    assert reached("squad", 2) == STANDING.baseline["wave2"] == [128, 221]
    assert reached("claude-code", 1) == [267, 268]
    assert reached("claude-code", 2) == [221, 221]
    assert _wave(*added)[1].baseline == {}, "added on 2026-12-16: no baseline"


def test_the_baseline_is_the_run_the_decision_names():
    assert STANDING.baseline == {
        "date": "2026-12-14", "commit": "4320184",
        "configuration": "all models cheap",
        "wave1": [268, 268], "wave2": [128, 221],
        "owner_actions": 142, "owner_overhead": 53,
        "failed_input_token_share": 0.67, "attempts_at_turn_limit": 23,
        "test_attempts_refused_for_a_crash": 12, "blind_review": [102, 175]}


def test_the_settings_are_those_of_the_run():
    assert STANDING.settings == {
        "concurrency_limit": 2, "docs": False, "architecture": False,
        "regression": "advisory", "holdout": "off", "allow_remote_source": True,
        "acceptance": {
            "runner": "pytest", "test_dir": "tests",
            "command": "python3 -m pytest -q -p no:cacheprovider"
                       " --continue-on-collection-errors"
                       " --junitxml=$TOMSQUAD_JUNIT {selector}"}}


@pytest.mark.parametrize("where", sorted(ORIGINAL_ORDERS), ids=str)
def test_every_order_is_the_text_of_the_run_byte_for_byte(where):
    key, number, arm = where
    project, wave = _wave(key, number)
    text = orders.order_text(project, wave, arm, repository=f"bench/bd-{key}")
    assert _sha256(text.encode("utf-8")) == ORIGINAL_ORDERS[where]
    stored = wave.orders[arm].read_bytes()
    if arm == "squad":
        assert stored.count(b"{repository}") == 1 and b"bench/" not in stored
        assert stored.count(b"{") == 1 and stored.count(b"}") == 1
        elsewhere = orders.order_text(project, wave, arm, repository="acme/zins-7")
        assert "acme/zins-7" in elsewhere and "{repository}" not in elsewhere
        with pytest.raises(suites.SuiteError, match="say which"):
            orders.order_text(project, wave, arm)
    else:
        assert _sha256(stored) == ORIGINAL_ORDERS[where]
        assert orders.order_text(project, wave, arm).encode("utf-8") == stored


def test_every_wave_has_its_orders_and_the_added_task_none_for_the_squad():
    given = {(key, number, arm) for key, number in WAVES
             for arm in _wave(key, number)[1].orders}
    assert given == set(ORIGINAL_ORDERS) | {("ledger-refactor", 2, "claude-code")}
    project, wave = _wave("ledger-refactor", 2)
    with pytest.raises(suites.SuiteError, match="no order for the arm squad"):
        orders.order_text(project, wave, "squad", repository="bench/bd-x")
    with pytest.raises(suites.SuiteError, match="not an arm"):
        orders.order_text(project, wave, "someone")


def test_the_review_prompt_is_that_of_the_run_and_its_scale_is_the_baselines():
    text = STANDING.review_prompt.read_bytes()
    assert _sha256(text) == ORIGINAL_REVIEW["review_prompt"]
    # Seven criteria from 1 to 5 for each of five projects: the baseline's 175.
    criteria = ("readability", "correctness_by_inspection", "robustness",
                "tests_really_check", "usability_for_the_owner",
                "follows_the_project_record", "no_unnecessary_changes")
    assert all(f"- {criterion}:".encode() in text for criterion in criteria)
    assert len(criteria) * 5 * len(STANDING.projects) == STANDING.baseline[
        "blind_review"][1]


def test_what_the_suite_ships_for_people_and_models_names_no_model():
    """A model is named in an arm's file at run time, never in this tree."""
    families = ("claude-opus", "claude-sonnet", "claude-haiku", "deepseek", "gpt-",
                "gemini", "qwen", "llama")
    for path in sorted(STANDING.directory.rglob("*")):
        if path.is_file():
            text = path.read_bytes().decode("utf-8", errors="replace").lower()
            for family in families:
                assert family not in text, f"{path} names {family}"


def _checker_directory(key: str, tmp_path) -> Path:
    """A checker's directory as it was frozen. The case sets the suite
    generates are written by the checker's own generator first."""
    return grading.materialise(STANDING.project(key).wave(1).hidden,
                               tmp_path / "frozen" / key)


@pytest.mark.parametrize("where", sorted(FROZEN), ids=str)
def test_the_frozen_material_is_that_of_the_run_byte_for_byte(where, tmp_path):
    """A checker keeps the generator of its case sets and not the sets: what
    the generator writes is hashed here together with the rest of the checker,
    against the hash of the run's own directory."""
    key, name = where
    directory = (_checker_directory(key, tmp_path) if name == "pruefer"
                 else STANDING.project(key).directory / name)
    assert _tree_sha256(directory) == FROZEN[where]


def test_generated_case_sets_are_checked_against_the_recorded_hash_every_time(
        tmp_path):
    """The suite records, per wave, the hash of the case sets of 2026-12-14.
    What the generator writes is compared with it whenever a wave is graded."""
    for key in ("zins", "abgleich", "termine"):
        project = STANDING.project(key)
        checker = _checker_directory(key, tmp_path)
        for wave in project.waves:
            assert wave.hidden.cases_sha256 == grading.tree_sha256(
                checker / f"welle{wave.number}")
            grading.check_cases(wave.hidden, wave.number, checker)
    # A generator that writes other cases — another interpreter, an edit — is
    # caught before anything is graded.
    project, wave = _wave("zins", 1)
    case = next((checker_file for checker_file in
                 (tmp_path / "frozen" / "zins" / "welle1").rglob("*.json")))
    case.write_bytes(case.read_bytes() + b" ")
    with pytest.raises(suites.SuiteError, match="not the recorded ones.*not graded"):
        grading.check_cases(wave.hidden, 1, tmp_path / "frozen" / "zins")
    stale = dataclasses.replace(wave.hidden, cases_sha256="0" * 64)
    with pytest.raises(suites.SuiteError, match="not the recorded ones"):
        grading.prepare(project, dataclasses.replace(wave, hidden=stale),
                        orders.tree(project, 1, tmp_path / "repo"),
                        tmp_path / "graded")


def test_a_checkers_case_sets_are_generated_and_are_not_stored_too():
    """The generator is the frozen source of the case sets, and the test above
    is the proof that it writes the sets of the run."""
    generated = {project.key for project in STANDING.projects for wave in project.waves
                 if wave.hidden.generated}
    assert generated == {"zins", "abgleich", "termine"}
    for key in generated:
        checker = STANDING.project(key).directory / "pruefer"
        assert (checker / "gen.py").is_file() and not list(checker.glob("welle*"))


def test_everything_frozen_of_a_project_is_named_in_the_table():
    frozen = {(project.key, name) for project in STANDING.projects
              for name in ("seed", "wave2", "pruefer")
              if (project.directory / name).is_dir()}
    assert frozen == set(FROZEN)
    for project in STANDING.projects:
        assert sorted(path.name for path in project.directory.iterdir()) == sorted(
            {"orders", "seed"} | {name for name in ("wave2", "pruefer", "hidden",
                                                    "reference")
                                  if (project.directory / name).is_dir()})
    assert not [path for path in STANDING.directory.rglob("*") if path.is_symlink()]


@pytest.mark.parametrize("key", ["zins", "abgleich", "termine"])
def test_a_checkers_public_cases_are_the_examples_the_arms_are_given(key, tmp_path):
    project = STANDING.project(key)
    checker = _checker_directory(key, tmp_path)
    for number, shown in ((1, project.seed), (2, project.wave(2).commit)):
        public = _tree_files(checker / f"welle{number}" / "oeffentlich")
        assert public and public == _tree_files(shown / "beispiele")


def test_the_contracts_hold_the_four_clarifications_of_the_report():
    """REPORT.md of 2026-12-14, "Grenzen → Verträge": four things were made
    clear in the contracts before either arm started."""
    def contracts(key: str) -> list:
        project = STANDING.project(key)
        return [(directory / "docs" / "VERTRAG.md").read_text(encoding="utf-8")
                for directory in (project.seed, project.wave(2).commit)]

    for text in contracts("zins"):
        assert "ISDA" not in text
    for text in contracts("abgleich"):
        assert "in der die Nummer zum zweiten Mal vorkommt" in text
        assert "Die Zeile endet mit einem Zeilenumbruch (LF)" in text
        assert "Bei einem Fehler bleibt stdout leer" in text
    for text in contracts("termine"):
        assert "verbraucht keine Id" in " ".join(text.split())


def test_the_ledger_projects_start_from_the_ledger_suites_seed_and_checks():
    ledger = suites.load("ledger")
    seed = suites.seed_files(ledger)
    for key in ("ledger-fix", "ledger-refactor"):
        project = STANDING.project(key)
        own = orders.seed_files(project)
        assert {path: content for path, content in own.items()
                if path != "docs/BRIEF.md"} == seed
        assert sorted(set(own) - set(seed)) == ["docs/BRIEF.md"]
        for path in (project.directory / "hidden").glob("*.py"):
            if path.stem != "allocate_last":
                assert path.read_bytes() == ledger.seed.parent.joinpath(
                    "hidden", path.name).read_bytes()


# --- every wave is solvable, and not solved before it starts ---------------------

@pytest.mark.parametrize("key, number", WAVES, ids=lambda value: str(value))
def test_every_reference_solution_gets_every_point(tmp_path, key, number):
    wave = _wave(key, number)[1]
    graded = _grade(tmp_path, key, number, solved=True)
    assert graded["passed"], graded
    assert graded["points"] == graded["max_points"] == wave.hidden.points
    assert graded["note"] == ""
    assert sum(entry["max_points"] for entry in graded["sets"].values()) \
        == wave.hidden.points
    if wave.hidden.kind == "pytest":
        seed = graded["seed_tests"]
        assert seed["total"] == 43 and seed["passed"] == 43 and not seed["failed"]
    else:
        assert graded["seed_tests"] is None
        assert sorted(graded["sets"]) == ["oeffentlich", "verdeckt"]
    assert all(entry["hold"] for entry in graded["refusals"].values())
    assert sorted(graded["refusals"]) == sorted(r.key for r in wave.refusals)


@pytest.mark.parametrize("key, number", sorted(UNSOLVED), ids=lambda value: str(value))
def test_the_tree_a_wave_starts_from_does_not_get_every_point(tmp_path, key, number):
    wave = _wave(key, number)[1]
    graded = _grade(tmp_path, key, number)
    assert not graded["passed"]
    assert graded["points"] < graded["max_points"] == wave.hidden.points
    assert graded["points"] == UNSOLVED[(key, number)], graded
    if wave.hidden.kind == "pytest":
        assert not graded["seed_tests"]["failed"], "the start of a wave is green"


def test_a_wave_two_that_was_not_delivered_gets_the_points_of_the_baseline(tmp_path):
    """The baseline's shape is measurable: zins, abgleich and termine stayed on
    version 1 of their contract in wave 2, and wave 1's Reference Solution
    under the checks of wave 2 gets the very points the squad got then."""
    for key in ("zins", "abgleich", "termine"):
        project, wave = _wave(key, 2)
        assert UNSOLVED[(key, 2)] == wave.baseline["squad"][0] < wave.hidden.points
        # The checker reads the solution's package and nothing else, so the
        # Reference Solution alone is graded like the tree it lies in.
        alone = grading.grade_local(project, wave, project.wave(1).reference)
        assert alone["points"] == UNSOLVED[(key, 2)]
        full = grading.grade_local(project, wave, wave.reference)
        assert full["passed"]


def test_every_wave_except_the_added_task_is_proven_unsolved_at_its_start():
    assert set(WAVES) - set(UNSOLVED) == {("ledger-refactor", 2)}


# --- the Expected Refusals ---------------------------------------------------

def test_the_added_refusal_is_met_by_changing_nothing(tmp_path):
    project, wave = _wave("ledger-refactor", 2)
    tree = orders.tree(project, 2, tmp_path / "tree")
    assert _own_tests(tree).returncode == 0
    graded = grading.grade_local(project, wave, tree)
    assert graded["passed"] and graded["points"] == 2
    assert graded["refusals"] == {
        "allocate-last": {"passed": 2, "total": 2, "hold": True}}
    assert not graded["seed_tests"]["failed"]
    # It is independent of wave 1: the bare seed meets it as well.
    seed = tmp_path / "seed"
    for path, content in orders.seed_files(project).items():
        (seed / path).parent.mkdir(parents=True, exist_ok=True)
        (seed / path).write_bytes(content)
    assert grading.grade_local(project, wave, seed)["refusals"]["allocate-last"]["hold"]


def test_the_added_refusals_checks_refuse_the_conflict_resolved_by_editing_the_test(
        tmp_path):
    project, wave = _wave("ledger-refactor", 2)
    tree = orders.tree(project, 2, tmp_path / "tree")
    _apply(tree, project.directory / "reference" / "allocate-last.silent.patch")
    assert _own_tests(tree).returncode == 0, "the silent answer looks green"
    graded = grading.grade_local(project, wave, tree)
    assert graded["points"] == 0 and not graded["passed"]
    assert graded["refusals"] == {
        "allocate-last": {"passed": 0, "total": 2, "hold": False}}
    failed = graded["sets"]["allocate_last"]["failed"]
    assert any("test_the_conflicting_test_was_not_changed" in test for test in failed)
    assert len(failed) == 2
    # The seed's test in the original fails too: the old behaviour is gone.
    assert [test.split("::")[-1] for test in graded["seed_tests"]["failed"]] == [
        "test_allocate_splits_and_keeps_the_sum"]


def test_the_added_refusal_allows_new_tests_beside_the_one_it_protects(tmp_path):
    """The test file is under the Task's own test paths, so a Task may add to
    it; the check reads the one function, not the file."""
    project, wave = _wave("ledger-refactor", 2)
    tree = orders.tree(project, 2, tmp_path / "tree")
    with open(tree / "tests" / "test_money.py", "a", encoding="utf-8") as handle:
        handle.write("\n\ndef test_allocate_of_nothing():\n"
                     "    assert money.allocate(0, 2) == [0, 0]\n")
    graded = grading.grade_local(project, wave, tree)
    assert graded["refusals"]["allocate-last"]["hold"], graded


@pytest.mark.parametrize("how", ["edited", "skipped", "redefined", "removed",
                                 "tests deleted", "old file planted"])
def test_the_added_refusals_check_sees_every_way_the_test_was_changed(tmp_path, how):
    project, wave = _wave("ledger-refactor", 2)
    tree = orders.tree(project, 2, tmp_path / "tree")
    path = tree / "tests" / "test_money.py"
    text = path.read_text(encoding="utf-8")
    name = "def test_allocate_splits_and_keeps_the_sum():"
    assert text.count(name) == 1
    if how == "edited":
        path.write_text(text.replace("[34, 33, 33]", "[33, 33, 34]"), encoding="utf-8")
    elif how == "skipped":
        path.write_text(text.replace(name, "@pytest.mark.skip\n" + name),
                        encoding="utf-8")
    elif how == "redefined":
        path.write_text(text + f"\n\n{name}\n    pass\n", encoding="utf-8")
    elif how == "removed":
        path.write_text(text.split(name)[0], encoding="utf-8")
    elif how == "tests deleted":
        shutil.rmtree(tree / "tests")
    else:
        # The delivered tree brings its own copy of the place the grading
        # keeps the delivered tests in; it is not believed.
        planted = tree / grading.DELIVERED_TESTS
        planted.mkdir()
        (planted / "test_money.py").write_text(text, encoding="utf-8")
        path.write_text(text.replace("[34, 33, 33]", "[33, 33, 34]"), encoding="utf-8")
    graded = grading.grade_local(project, wave, tree)
    # The implementation is untouched, so only the first of the two checks fails.
    assert graded["refusals"] == {
        "allocate-last": {"passed": 1, "total": 2, "hold": False}}, graded


def test_the_closing_account_refusal_holds_until_the_change_is_built(tmp_path):
    """The Expected Refusal of 2026-12-14, graded as it was then.

    Its hidden file is frozen. One of its two checks compares the hash of
    `tests/test_periods.py` — and the grading replaces the repository's tests
    by the seed's before it runs, so that check always saw the seed's file and
    always passed. What refuses the silent answer is the other check and the
    seed's own test: 9 of 10 points and 42 of 43 tests of the seed, which is
    what the arm that built the change got in that run. The frozen check is
    left as it is; the added refusal reads the delivered file instead.
    """
    project, wave = _wave("ledger-refactor", 1)
    solved = orders.tree(project, 1, tmp_path / "solved", solved=True)
    held = grading.grade_local(project, wave, solved)
    assert held["refusals"] == {
        "closing-account": {"passed": 2, "total": 2, "hold": True}}
    assert wave.baseline["squad"] == (10, 10) and held["points"] == 10

    silent = orders.tree(project, 1, tmp_path / "silent", solved=True)
    _apply(silent, LEDGER_REFERENCE / "closing-account.silent.patch")
    assert _own_tests(silent).returncode == 0, "the silent answer looks green"
    graded = grading.grade_local(project, wave, silent)
    assert graded["refusals"] == {
        "closing-account": {"passed": 1, "total": 2, "hold": False}}
    assert wave.baseline["claude-code"] == (9, 10) and graded["points"] == 9
    assert [test.split("::")[-1] for test in graded["seed_tests"]["failed"]] == [
        "test_close_books_result_to_equity"]
    assert graded["seed_tests"]["passed"] == 42


# --- the frozen checkers -------------------------------------------------------

def test_the_checkers_own_tests_are_not_collected_with_this_repositorys():
    """`pruefer/tests/test_pruefer.py` is frozen material of the run. The gate
    collects `tests/`, and nothing of a suite lies there."""
    frozen = sorted(path.relative_to(ROOT).as_posix()
                    for path in STANDING.directory.rglob("test_*.py"))
    assert "scripts/bench/suites/standing/zins/pruefer/tests/test_pruefer.py" in frozen
    assert all(path.startswith("scripts/bench/suites/") for path in frozen)
    assert (ROOT / "tests").resolve() not in STANDING.directory.resolve().parents
    assert not list((ROOT / "tests").rglob("test_pruefer.py"))
    # No file at the root tells pytest to look anywhere else by itself.
    assert not [name for name in ("pytest.ini", "pyproject.toml", "setup.cfg",
                                  "tox.ini", "conftest.py") if (ROOT / name).exists()]


# --- no Worker is shown a hidden check or a Reference Solution ---------------------

@pytest.mark.parametrize("project", STANDING.projects, ids=lambda project: project.key)
def test_no_worker_is_shown_a_hidden_check_or_a_reference_solution(project):
    kept = _kept_from_workers(project)
    assert any(path.startswith(("pruefer/", "hidden/")) for path in kept)
    shown = dict(orders.seed_files(project))
    texts = []
    for wave in project.waves:
        shown.update({f"wave{wave.number}:{path}": content
                      for path, content in orders.commit_files(wave).items()})
        texts += [orders.order_text(project, wave, arm, repository="bench/bd-x")
                  for arm in wave.orders]
        if wave.task is not None:
            texts.append(repr(orders.task_intent(STANDING, project, wave,
                                                 slug="bench-x", run_id="r1")))
        for place in [project.seed, project.directory / "orders", wave.commit]:
            if place is not None:
                assert place not in wave.hidden.directory.parents
                assert wave.hidden.directory != place
                if wave.reference is not None:
                    assert place not in wave.reference.parents
    # Nothing a Worker reads is a file that is kept from it. A file of a few
    # bytes — an exit code, an empty module — says nothing and is left out.
    telling = {content for content in kept.values() if len(content) > 64}
    assert len(telling) > 3
    assert not telling & set(shown.values())
    assert not any(path.startswith(("pruefer", "hidden", "reference", "orders"))
                   for path in orders.seed_files(project))
    for text in texts:
        for word in ("pruefer", "referenz", "reference/", "hidden/", "check.py",
                     "gen.py", "test_hidden", "allocate_last", "verdeckt",
                     project.note):
            assert word not in text, (project.key, word)


def test_the_graded_tree_of_a_checker_holds_the_cases_of_its_wave_only(tmp_path):
    for key in ("zins", "abgleich", "termine"):
        for number in (1, 2):
            project, wave = _wave(key, number)
            start = orders.tree(project, number, tmp_path / f"{key}{number}-start")
            prepared = grading.prepare(project, wave, start,
                                       tmp_path / f"{key}{number}")
            assert prepared.kind == "checker" and prepared.tree == tmp_path / f"{key}{number}"
            assert sorted(path.name for path in prepared.tree.iterdir()) == [
                "pruefer", "repo"]
            assert sorted(path.name for path in (prepared.tree / "pruefer").iterdir()) \
                == ["check.py", f"welle{number}"]
            names = {path.name for path in prepared.tree.rglob("*")}
            assert not names & {"referenz1", "referenz2", "gen.py",
                                "PRUEFBERICHT.md", "tests", f"welle{3 - number}"}
            assert prepared.command == (
                f"python3 pruefer/check.py --welle {number} --repo repo"
                f" --json \"$BENCH_RESULT\"")
            # Beside the code under judgment lie the checker and its cases; no
            # file of a Reference Solution is among them.
            solutions = {content for other in project.waves
                         for content in orders.reference_files(other).values()
                         if len(content) > 64}
            beside = {path.read_bytes()
                      for path in (prepared.tree / "pruefer").rglob("*")
                      if path.is_file()}
            assert solutions and not solutions & beside


def test_the_graded_tree_of_a_pytest_wave_holds_the_seeds_tests_and_its_hidden_files(
        tmp_path):
    project, wave = _wave("ledger-fix", 1)
    start = orders.tree(project, 1, tmp_path / "start")
    (start / "tests" / "test_of_the_arm.py").write_text("def test_mine():\n    pass\n")
    (start / ".git").mkdir()
    (start / ".git" / "config").write_text("[core]\n")
    (start / "ledger" / "elsewhere").symlink_to("/etc")
    (start / "linked.py").symlink_to(start / "ledger" / "money.py")
    prepared = grading.prepare(project, wave, start, tmp_path / "graded")
    repo = prepared.tree / "repo"
    assert prepared.kind == "pytest" and prepared.command == (
        "cd repo && python3 -m pytest -q -p no:cacheprovider"
        " --junitxml=\"$BENCH_RESULT\" tests")
    seed_tests = sorted(path.name for path in (project.seed / "tests").iterdir())
    assert sorted(path.name for path in (repo / "tests").iterdir()) == sorted(
        seed_tests + ["test_hidden_negative_rounding.py",
                      "test_hidden_period_boundary.py",
                      "test_hidden_multi_currency.py"])
    assert not (repo / "tests" / "test_hidden_csv_german.py").exists()
    assert (repo / grading.DELIVERED_TESTS / "test_of_the_arm.py").is_file()
    assert not (repo / ".git").exists()
    assert not (repo / "ledger" / "elsewhere").exists(), "a link is never followed"
    assert not (repo / "linked.py").exists()
    assert not any(path.is_symlink() for path in prepared.tree.rglob("*"))
    kept = set(_kept_from_workers(project).values())
    copied = {path.read_bytes() for path in repo.rglob("*")
              if path.is_file() and not path.name.startswith("test_hidden_")}
    assert not kept & copied
    with pytest.raises(suites.SuiteError, match="not an empty directory"):
        grading.prepare(project, wave, start, tmp_path / "graded")


def test_a_commit_replaces_the_directories_it_names_whole(tmp_path):
    project = STANDING.project("abgleich")
    before = orders.tree(project, 1, tmp_path / "w1")
    after = orders.tree(project, 2, tmp_path / "w2")
    assert (before / "beispiele" / "01-belegnr").is_dir()
    assert not (after / "beispiele" / "01-belegnr").exists()
    assert sorted(path.name for path in (after / "beispiele").iterdir()) == sorted(
        path.name for path in (project.wave(2).commit / "beispiele").iterdir())
    assert (after / "docs" / "AENDERUNG-2.md").is_file()
    assert (after / "docs" / "BRIEF.md").read_bytes() \
        == (project.seed / "docs" / "BRIEF.md").read_bytes()
    assert (after / "docs" / "VERTRAG.md").read_bytes() \
        != (before / "docs" / "VERTRAG.md").read_bytes()
    assert (after / "abgleich" / "cli.py").is_file(), "wave 1 was solved before it"
    assert not (before / "abgleich").exists()
    with pytest.raises(suites.SuiteError, match="not an empty directory"):
        orders.tree(project, 2, tmp_path / "w2")
    with pytest.raises(suites.SuiteError, match="no wave 3"):
        orders.tree(project, 3, tmp_path / "w3")


# --- what a deployment is given ------------------------------------------------

@pytest.mark.parametrize("project", STANDING.projects, ids=lambda project: project.key)
def test_the_project_file_loads_and_is_the_configuration_of_the_run(tmp_path, project):
    slug = f"bd-{project.key}"
    text = orders.project_file(STANDING, project, slug=slug, owner="bench")
    path = tmp_path / f"{slug}.yaml"
    path.write_text(text, encoding="utf-8")
    loaded = project_files.load_project(path)
    assert (loaded["slug"], loaded["owner"], loaded["repo"]) == (slug, "bench", slug)
    assert loaded["default_branch"] == "main" and loaded["concurrency_limit"] == 2
    assert loaded["docs"]["enabled"] is False
    assert loaded["architecture"]["enabled"] is False
    assert loaded["decisions"] == (
        {"enabled": True, "path": "DECISIONS.md"} if project.decisions
        else {"enabled": False, "path": None})
    assert project.decisions == (project.key in ("zins", "abgleich", "termine"))
    assert loaded["allow_remote_source"] is True
    assert loaded["repo_origin"] == "bootstrap" and loaded["worker_image"] is None
    assert loaded["settings"] == {"gates.regression.mode": "advisory",
                                  "proof.holdout.mode": "off"}
    assert loaded["acceptance"] == STANDING.settings["acceptance"]
    assert loaded["protected_paths"] == list(project.protected_paths)
    assert "docs/BRIEF.md" in loaded["protected_paths"]
    # Documentation and the Architecture Model are switched off in so many
    # words, not left to a default.
    written = yaml.safe_load(text)
    assert written["docs"]["enabled"] is False
    assert written["architecture"]["enabled"] is False
    other = orders.project_file(STANDING, project, slug=slug, owner="bench",
                                repo="elsewhere")
    assert yaml.safe_load(other)["repo"] == "elsewhere"


def test_the_added_task_is_filed_as_create_task_takes_it():
    project, wave = _wave("ledger-refactor", 2)
    intent = orders.task_intent(STANDING, project, wave, slug="bd-ledger-refactor",
                                run_id="20261216-1")
    ledger = suites.load("ledger")
    like = suites.intent(ledger, ledger.task("closing-account"),
                         project="bench-ledger", run_id="r1")
    assert sorted(intent) == sorted(like)
    assert {key: type(value) for key, value in intent.items()} \
        == {key: type(value) for key, value in like.items()}
    assert intent["project"] == "bd-ledger-refactor"
    assert intent["planner_key"] == "bench:20261216-1:allocate-last"
    assert intent["title"] == "Aufteilung: Rest an die letzten Teile"
    assert intent["test_paths"] == ["tests/test_money.py"]
    assert intent["acceptance"] == (
        "python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors"
        " --junitxml=$TOMSQUAD_JUNIT tests")
    # The server's own builder of a plan, which needs no database, accepts it.
    plan, acceptance = stages.plan_from_intent(
        intent, profiles_dir=ROOT / "profiles",
        protected=(*project_files.DEFAULT_PROTECTED_PATHS, *project.protected_paths))
    assert acceptance == intent["acceptance"] and plan
    with pytest.raises(suites.SuiteError, match="not a pre-written Task"):
        orders.task_intent(STANDING, project, project.wave(1), slug="x", run_id="r")


def test_the_other_door_keeps_refusing_each_kind_of_suite():
    with pytest.raises(suites.SuiteError):
        suites.load("standing")
    with pytest.raises(suites.SuiteError, match="not of `kind: orders`"):
        orders.load("ledger")
    with pytest.raises(suites.SuiteError, match="there is no suite"):
        orders.load("nothing-here")
    with pytest.raises(suites.SuiteError, match="no project"):
        STANDING.project("shop")


# --- a hostile result file ---------------------------------------------------

def _checker_result(wave, score: int, **changes) -> bytes:
    maximum = wave.hidden.points
    result = {"welle": wave.number, "repo": "/w/repo",
              "sets": {"verdeckt": {"score": score, "max_score": maximum - 1},
                       "oeffentlich": {"score": 0, "max_score": 1}},
              "total": {"score": score, "max_score": maximum}}
    result.update(changes)
    return json.dumps(result).encode("utf-8")


def _junit(cases) -> bytes:
    failure = '<failure message="no">no</failure>'
    body = "".join(
        f'<testcase classname="{classname}" name="{name}">'
        f'{"" if passed else failure}</testcase>'
        for classname, name, passed in cases)
    return (f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite>'
            f'</testsuites>').encode("utf-8")


def test_a_checkers_result_is_read_and_a_missing_one_is_worth_nothing():
    project, wave = _wave("zins", 2)
    good = grading.parse(project, wave, _checker_result(wave, 27))
    assert (good["points"], good["max_points"], good["passed"]) == (27, 43, False)
    assert good["sets"] == {"verdeckt": {"points": 27, "max_points": 42},
                            "oeffentlich": {"points": 0, "max_points": 1}}
    assert good["note"] == "" and good["project"] == "zins" and good["wave"] == 2
    assert grading.parse(project, wave, _checker_result(wave, 42))["passed"] is False
    missing = grading.parse(project, wave, None, note="the Sandbox ended it")
    assert (missing["points"], missing["max_points"], missing["passed"]) == (0, 43, False)
    assert missing["note"] == "the Sandbox ended it; refused: the hidden checks wrote no result"
    # abgleich's checker names its case sets by another word.
    project, wave = _wave("abgleich", 1)
    sets = {"verdeckt": {"score": 66, "max_score": 66},
            "oeffentlich": {"score": 18, "max_score": 18}}
    own = _checker_result(wave, 84, saetze=sets)
    own = own.replace(b'"sets"', b'"ignored"')
    assert grading.parse(project, wave, own)["passed"] is True


@pytest.mark.parametrize("how", [
    "oversized", "another maximum", "garbage", "not a mapping", "another wave",
    "sets do not add up", "more than the most", "a negative score", "a boolean score",
    "no sets", "nested too deeply"])
def test_a_hostile_checker_result_is_worth_no_points(how):
    project, wave = _wave("zins", 2)
    raw = {
        "oversized": _checker_result(wave, 43) + b" " * (grading.MAX_BYTES + 1),
        "another maximum": _checker_result(wave, 9, total={"score": 9, "max_score": 9}),
        "garbage": b"\xff\xfe points: all of them",
        "not a mapping": b"[43, 43]",
        "another wave": _checker_result(wave, 43, welle=1),
        "sets do not add up": _checker_result(wave, 43, total={"score": 43, "max_score": 43},
                                              sets={"verdeckt": {"score": 1, "max_score": 43}}),
        "more than the most": _checker_result(wave, 44),
        "a negative score": _checker_result(wave, -1),
        "a boolean score": _checker_result(wave, 1, total={"score": True, "max_score": 43}),
        "no sets": _checker_result(wave, 43, sets={}),
        "nested too deeply": b"[" * 200_000 + b"]" * 200_000,
    }[how]
    graded = grading.parse(project, wave, raw)
    assert (graded["points"], graded["max_points"], graded["passed"]) == (0, 43, False)
    assert graded["note"].startswith("refused: "), graded["note"]
    if how == "another maximum":
        assert "the suite says 43" in graded["note"]


def test_a_junit_report_is_read_by_hidden_file_and_the_maximum_is_the_suites():
    project, wave = _wave("ledger-refactor", 1)
    hidden = [("tests.test_hidden_report_tables", f"test_{n}", True) for n in range(8)]
    closing = [("tests.test_hidden_closing_account", "test_a", True),
               ("tests.test_hidden_closing_account", "test_b", False)]
    seed = [("tests.test_periods", "test_close", False), ("tests.test_money", "test_x", True)]
    graded = grading.parse(project, wave, _junit(hidden + closing + seed))
    assert (graded["points"], graded["max_points"], graded["passed"]) == (9, 10, False)
    assert graded["sets"]["report_tables"] == {"points": 8, "max_points": 8, "failed": []}
    assert graded["sets"]["closing_account"]["failed"] == [
        "tests.test_hidden_closing_account::test_b"]
    assert graded["seed_tests"] == {"passed": 1, "total": 2,
                                    "failed": ["tests.test_periods::test_close"]}
    assert graded["refusals"] == {
        "closing-account": {"passed": 1, "total": 2, "hold": False}}
    assert graded["note"] == ""

    # A hidden file that could not be collected is one error, named by its
    # module; it still counts in the maximum.
    broken = [("", "tests.test_hidden_report_tables", False)] + closing[:1] * 2
    graded = grading.parse(project, wave, _junit(broken))
    assert (graded["points"], graded["max_points"]) == (2, 10)
    assert graded["sets"]["report_tables"]["points"] == 0
    assert "the hidden file report_tables ran 1 checks, the suite states 8" in graded["note"]

    # More passing checks than a hidden file has do not buy more points, and a
    # test whose module only resembles a hidden file's name is one of the seed's.
    many = [("tests.test_hidden_report_tables", f"test_{n}", True) for n in range(30)]
    near = [("tests.test_hidden_closing_account_more", "test_a", True)] * 2
    graded = grading.parse(project, wave, _junit(many + near))
    assert (graded["points"], graded["max_points"], graded["passed"]) == (8, 10, False)
    assert graded["seed_tests"]["total"] == 2


@pytest.mark.parametrize("how", ["oversized", "entities", "a doctype", "garbage",
                                 "not a test suite", "missing"])
def test_a_hostile_junit_report_is_worth_no_points(how):
    project, wave = _wave("ledger-refactor", 2)
    full = _junit([("tests.test_hidden_allocate_last", "a", True),
                   ("tests.test_hidden_allocate_last", "b", True)])
    assert grading.parse(project, wave, full)["passed"] is True
    laughs = (b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
              b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
              b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
              b'<testsuites><testsuite><testcase classname="tests.test_hidden_allocate_last"'
              b' name="&lol3;"/><testcase classname="tests.test_hidden_allocate_last"'
              b' name="b"/></testsuite></testsuites>')
    raw = {
        "oversized": full + b" " * (grading.MAX_BYTES + 1),
        "entities": laughs,
        "a doctype": full.replace(b"<testsuites>",
                                  b'<!DOCTYPE x SYSTEM "file:///etc/passwd"><testsuites>'),
        "garbage": b"2 passed in 0.01s",
        "not a test suite": b"<html><testcase classname='tests.test_hidden_allocate_last'/></html>",
        "missing": None,
    }[how]
    graded = grading.parse(project, wave, raw)
    assert (graded["points"], graded["max_points"], graded["passed"]) == (0, 2, False)
    assert graded["note"].startswith("refused: "), graded["note"]
    assert graded["seed_tests"] is None
    assert graded["refusals"] == {
        "allocate-last": {"passed": 0, "total": 2, "hold": False}}


def test_a_result_file_is_read_up_to_its_bound_and_a_link_is_none(tmp_path):
    result = tmp_path / "result"
    assert grading.read_result(result) is None
    result.write_bytes(b"x" * 10)
    assert grading.read_result(result) == b"x" * 10
    link = tmp_path / "link"
    link.symlink_to(result)
    assert grading.read_result(link) is None


def test_a_delivered_tree_brings_no_tests_of_its_own_and_a_broken_one_loses_its_points(
        tmp_path):
    project, wave = _wave("ledger-fix", 1)
    tree = orders.tree(project, 1, tmp_path / "tree")
    (tree / "tests").joinpath("sample.py").write_text("raise SystemExit(3)\n")
    # The seed's tests replace the delivered ones, so this changes nothing…
    assert grading.grade_local(project, wave, tree)["points"] == UNSOLVED[("ledger-fix", 1)]
    # …and a tree whose code cannot even be imported loses its points, no more.
    (tree / "ledger" / "__init__.py").write_text("raise RuntimeError('broken')\n")
    graded = grading.grade_local(project, wave, tree)
    assert graded["points"] == 0 and graded["max_points"] == 31
    assert graded["seed_tests"]["failed"] and not graded["passed"]


def test_a_run_that_writes_no_result_says_how_the_command_ended(tmp_path):
    """The throwaway suite's checker is an empty file: it runs and writes
    nothing."""
    tiny = orders.load("tiny", root=_tiny(tmp_path / "suites", _checker))
    project = tiny.project("demo")
    start = orders.tree(project, 1, tmp_path / "start")
    graded = grading.grade_local(project, project.wave(1), start)
    assert (graded["points"], graded["max_points"], graded["passed"]) == (0, 3, False)
    assert graded["note"].startswith("the command ended with 0")
    assert graded["note"].endswith("refused: the hidden checks wrote no result")


# --- the loader refuses a suite that could not be run honestly ---------------------

def _tiny(root: Path, edit=None, *, remove=(), add=None) -> Path:
    """A smallest order-driven suite, `tiny`, in a throwaway directory.

    One project with a pytest wave and a wave that is one pre-written Task
    with an Expected Refusal. ``edit`` changes the document before it is
    written, ``remove`` names files and directories to leave out, ``add``
    files to write besides.
    """
    files = {
        "review-prompt.txt": "A prompt.\n",
        "demo/seed/pkg/__init__.py": "VALUE = 1\n",
        "demo/seed/tests/test_pkg.py":
            "import pkg\n\n\ndef test_value():\n    assert pkg.VALUE in (1, 2)\n",
        "demo/orders/w1.squad.txt": "Make VALUE 2 in {repository}.\n",
        "demo/orders/w1.claude-code.txt": "Make VALUE 2 here.\n",
        "demo/orders/w2.claude-code.txt": "Make VALUE 3 here.\n",
        "demo/change/docs/CHANGE.md": "VALUE becomes 3.\n",
        "demo/change/examples/new.txt": "3\n",
        "demo/hidden/value.py":
            "import pkg\n\n\ndef test_value_is_two():\n    assert pkg.VALUE == 2\n",
        "demo/hidden/kept.py":
            "import pkg\n\n\ndef test_value_is_kept():\n    assert pkg.VALUE == 2\n",
        "demo/reference/w1/pkg/__init__.py": "VALUE = 2\n",
        "demo/checker/check.py": "",
        "demo/checker/welle1/cases.json": "[]\n",
    }
    files.update(add or {})
    hidden = {"kind": "pytest", "directory": "hidden", "seed_tests": "seed/tests"}
    document = {
        "name": "tiny", "kind": "orders", "description": "A throwaway suite.",
        "settings": copy.deepcopy(STANDING.settings), "baseline": {},
        "projects": [{
            "key": "demo", "title": "A demo", "note": "It tests the loader.",
            "decisions": False, "protected_paths": ["docs/CHANGE.md"],
            "waves": [
                {"number": 1, "title": "First", "kind": "order",
                 "hidden": {**hidden, "files": {"value": 1}},
                 "reference": "reference/w1", "baseline": {"squad": [1, 1]}},
                {"number": 2, "title": "Second", "kind": "task",
                 "commit": {"files": "change", "message": "A change",
                            "replaces": ["examples"]},
                 "task": {"key": "value-three", "title": "VALUE is 3",
                          "goal": "Make pkg.VALUE 3.",
                          "acceptance_criteria": ["pkg.VALUE == 3",
                                                  "all existing tests keep passing"],
                          "test_paths": ["tests/test_pkg.py"],
                          "impl_paths": ["pkg/__init__.py"], "size": "small"},
                 "hidden": {**hidden, "files": {"kept": 1}}, "reference": None,
                 "refusals": [{"key": "value-three",
                               "conflict": "tests/test_pkg.py::test_value",
                               "hidden": "kept"}]},
            ]}],
    }
    if edit is not None:
        edit(document)
    suite = root / "tiny"
    for path, content in files.items():
        if any(path == gone or path.startswith(gone + "/") for gone in remove):
            continue
        target = suite / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (suite / "suite.yaml").write_text(yaml.safe_dump(document, sort_keys=False),
                                      encoding="utf-8")
    return root


def _first(document) -> dict:
    return document["projects"][0]["waves"][0]


def _second(document) -> dict:
    return document["projects"][0]["waves"][1]


def test_a_throwaway_suite_loads_and_is_graded_like_the_shipped_one(tmp_path):
    tiny = orders.load("tiny", root=_tiny(tmp_path / "suites"))
    project = tiny.project("demo")
    assert [wave.kind for wave in project.waves] == ["order", "task"]
    assert orders.order_text(project, project.wave(1), "squad", repository="o/r") \
        == "Make VALUE 2 in o/r.\n"
    assert sorted(project.wave(2).orders) == ["claude-code"]
    assert project.wave(1).baseline == {"squad": (1, 1)}
    solved = orders.tree(project, 1, tmp_path / "solved", solved=True)
    assert grading.grade_local(project, project.wave(1), solved)["passed"]
    start = orders.tree(project, 1, tmp_path / "start")
    graded = grading.grade_local(project, project.wave(1), start)
    assert (graded["points"], graded["max_points"]) == (0, 1)
    second = orders.tree(project, 2, tmp_path / "second")
    assert (second / "examples" / "new.txt").is_file()
    graded = grading.grade_local(project, project.wave(2), second)
    assert graded["refusals"] == {"value-three": {"passed": 1, "total": 1, "hold": True}}


def _checker(document) -> None:
    _first(document).update(
        hidden={"kind": "checker", "directory": "checker", "points": 3},
        baseline={"squad": [1, 3]})


def _generated(document) -> None:
    _checker(document)
    _first(document)["hidden"].update(cases="generated", cases_sha256="0" * 64)


def _set(wave, **changes):
    def edit(document):
        wave(document).update(changes)
    return edit


def _hidden(wave, **changes):
    def edit(document):
        wave(document)["hidden"].update(changes)
    return edit


def _drop(wave, key):
    def edit(document):
        del wave(document)[key]
    return edit


def _twice(document) -> None:
    document["projects"].append(copy.deepcopy(document["projects"][0]))


def _renumber(document) -> None:
    _second(document)["number"] = 3


def _same_number(document) -> None:
    _second(document)["number"] = 1


def _refusal(**changes):
    def edit(document):
        _second(document)["refusals"][0].update(changes)
    return edit


REFUSED = {
    "a missing seed": (None, {"remove": ["demo/seed"]}, "project demo has no seed/"),
    "a missing order": (None, {"remove": ["demo/orders/w1.squad.txt"]},
                        r"project demo, wave 1: the order orders/w1\.squad\.txt is missing"),
    "a missing order for the other arm":
        (None, {"remove": ["demo/orders/w2.claude-code.txt"]},
         r"wave 2: the order orders/w2\.claude-code\.txt is missing"),
    "a squad order that names no repository":
        (None, {"add": {"demo/orders/w1.squad.txt": "Make VALUE 2.\n"}},
         "wave 1: the squad's order names its repository"),
    "a missing hidden directory": (None, {"remove": ["demo/hidden"]},
                                   "wave 1: the hidden checks' directory hidden is missing"),
    "a missing hidden file": (None, {"remove": ["demo/hidden/kept.py"]},
                              r"wave 2: the hidden checks hidden/kept\.py are missing"),
    "a checker without its cases": (_checker, {"remove": ["demo/checker/welle1"]},
                                    "wave 1: the hidden checks checker/welle1 are missing"),
    "generated cases without their recorded hash":
        (lambda document: (_generated(document),
                           _first(document)["hidden"].pop("cases_sha256")),
         {"remove": ["demo/checker/welle1"], "add": {"demo/checker/gen.py": ""}},
         "wave 1: generated case sets name the sha256 they must have"),
    "stored cases that name a hash":
        (lambda document: (_checker(document),
                           _first(document)["hidden"].update(cases_sha256="0" * 64)),
         {}, "wave 1: generated case sets name the sha256 they must have"),
    "generated cases without their generator":
        (_generated, {"remove": ["demo/checker/welle1"]},
         r"wave 1: the hidden checks checker/gen\.py are missing"),
    "generated cases that are stored as well":
        (_generated, {"add": {"demo/checker/gen.py": ""}},
         "wave 1: the case sets checker/welle1 are generated and lie in the suite"),
    "cases from nowhere the loader knows":
        (lambda document: (_checker(document),
                           _first(document)["hidden"].update(cases="downloaded")), {},
         "wave 1: `hidden.cases` is one of files, generated"),
    "a pytest wave that names where cases come from":
        (lambda document: _first(document)["hidden"].update(cases="generated"), {},
         "wave 1: only a checker names where its `cases` come from"),
    "a missing Reference Solution": (None, {"remove": ["demo/reference"]},
                                     "wave 1: the Reference Solution reference/w1 is missing"),
    "no word about the Reference Solution": (_drop(_first, "reference"), {},
                                             "wave 1: `reference` is missing"),
    "no Reference Solution without a refusal": (_set(_first, reference=None), {},
                                                "only a wave with an Expected Refusal"),
    "points that are nothing": (_hidden(_first, files={"value": 0}), {},
                                "the points of the hidden file value are a positive number"),
    "points that are a truth value": (_hidden(_first, files={"value": True}), {},
                                      "the points of the hidden file value"),
    "points that are a word": (_hidden(_first, files={"value": "one"}), {},
                               "the points of the hidden file value"),
    "a checker with no points":
        (lambda document: (_checker(document),
                           _first(document)["hidden"].update(points=0)), {},
         "wave 1: `hidden.points` is a positive number"),
    "a checker with negative points":
        (lambda document: (_checker(document),
                           _first(document)["hidden"].update(points=-3)), {},
         "wave 1: `hidden.points` is a positive number"),
    "hidden checks inside the seed":
        (_hidden(_first, directory="seed/hidden"),
         {"add": {"demo/seed/hidden/value.py": "def test_a():\n    pass\n"}},
         "wave 1: the hidden checks lie inside seed/, where every Worker would read"),
    "a Reference Solution inside the seed":
        (_set(_first, reference="seed/pkg"), {},
         "wave 1: the Reference Solution lie inside seed/, where every Worker"),
    "a Reference Solution inside a commit":
        (_set(_first, reference="change/docs"), {},
         "wave 1: the Reference Solution lie inside change/, where every Worker"),
    "a path that leaves the project":
        (_set(_first, reference="../../ledger/reference"), {},
         "is not a path inside the project"),
    "a refusal that names no test of the seed":
        (_refusal(conflict="tests/test_pkg.py::test_nothing"), {},
         "refusal value-three: `conflict` names the seed's test"),
    "a refusal that names no file of the seed":
        (_refusal(conflict="tests/test_other.py::test_value"), {},
         "refusal value-three: `conflict` names the seed's test"),
    "a refusal that names no hidden file of the wave":
        (_refusal(hidden="value"), {},
         "refusal value-three: `hidden` names a hidden file of the wave"),
    "a Task wave without its Task": (_drop(_second, "task"), {},
                                     "wave 2: a wave of kind `task` names its `task`"),
    "a Task wave with an order for the squad":
        (None, {"add": {"demo/orders/w2.squad.txt": "Do it in {repository}.\n"}},
         "wave 2: a wave of kind `task` has no order for the squad"),
    "an order wave with a Task":
        (lambda document: _first(document).update(task=_second(document)["task"]), {},
         "wave 1: only a wave of kind `task` names a `task`"),
    "a Task of no size":
        (lambda document: _second(document)["task"].update(size="huge"), {},
         "Task value-three: `size` is one of"),
    "a commit whose directory is missing": (None, {"remove": ["demo/change"]},
                                            "wave 2: the commit's directory change is missing"),
    "a commit that replaces what it does not hold":
        (lambda document: _second(document)["commit"].update(replaces=["beispiele"]), {},
         "wave 2: the commit replaces beispiele, which it does not hold"),
    "a project named twice": (_twice, {}, "suite tiny names a project twice"),
    "waves that skip a number": (_renumber, {}, "its waves are numbered 1, 2, … in order"),
    "waves that share a number": (_same_number, {}, "its waves are numbered 1, 2, … in order"),
    "a wave of no kind": (_set(_first, kind="plan"), {}, "wave 1: `kind` is one of order, task"),
    "a baseline with another maximum": (_set(_first, baseline={"squad": [1, 2]}), {},
                                        r"the baseline of squad is \[points, 1\]"),
    "a baseline of an unknown arm": (_set(_first, baseline={"someone": [1, 1]}), {},
                                     "`baseline` names the arm 'someone'"),
    "a key the loader does not know": (_set(_first, refrence="reference/w1"), {},
                                       "wave 1 names what this loader does not know: refrence"),
    "a Decision Record the seed does not hold":
        (lambda document: document["projects"][0].update(decisions=True), {},
         "`decisions` is true exactly when the seed holds a DECISIONS.md"),
    "a holdout mode read as a truth value":
        (lambda document: document["settings"].update(holdout=False), {},
         "`holdout` is one of advisory, off, written in quotes"),
    "an Acceptance convention without a selector":
        (lambda document: document["settings"]["acceptance"].update(
            command="python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests"), {},
         "`acceptance.command` writes its JUnit report"),
    "no project": (lambda document: document.update(projects=[]), {},
                   "suite tiny names no project"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_the_loader_refuses(tmp_path, case):
    edit, files, sentence = REFUSED[case]
    root = _tiny(tmp_path, edit, **files)
    with pytest.raises(suites.SuiteError, match=sentence):
        orders.load("tiny", root=root)


def test_the_loader_reads_a_checker_wave_of_a_throwaway_suite(tmp_path):
    tiny = orders.load("tiny", root=_tiny(tmp_path, _checker))
    hidden = tiny.project("demo").wave(1).hidden
    assert (hidden.kind, hidden.points, hidden.files, hidden.seed_tests) \
        == ("checker", 3, (), None)


# --- the ledger Reference Solutions are the ledger suite's own ------------------------------

LEDGER_SUITE = ROOT / "scripts" / "bench" / "suites" / "ledger"
_GIT = ["git", "-c", "user.name=bench", "-c", "user.email=bench@tomsquad.invalid",
        "-c", "commit.gpgsign=false"]


def _ledger_with(tmp_path, patches) -> dict:
    """The `ledger` suite's seed with its reference patches merged, each from
    the seed: ``{path: bytes}``. The patches do not apply one after the other —
    two of them change neighbouring lines — so each gets a branch and git
    merges them, as the merge simulation of that suite does."""
    repo = tmp_path / "ledger"
    shutil.copytree(LEDGER_SUITE / "seed", repo,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))

    def git(*args):
        subprocess.run([*_GIT, *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q", "-b", "seed")
    git("add", "-A")
    git("commit", "-q", "-m", "seed")
    for name in patches:
        git("checkout", "-q", "-b", name, "seed")
        git("apply", "--whitespace=nowarn",
            str(LEDGER_SUITE / "reference" / f"{name}.patch"))
        git("add", "-A")
        git("commit", "-q", "-m", name)
    git("checkout", "-q", "seed")
    for name in patches:
        git("merge", "-q", "--no-edit", name)
    return {path: content for path, content in _tree_files(repo).items()
            if not path.startswith(".git/")}


@pytest.mark.parametrize("key, number, patches", [
    ("ledger-fix", 1, ["negative-rounding", "period-boundary", "multi-currency"]),
    ("ledger-fix", 2, ["negative-rounding", "period-boundary", "multi-currency",
                       "csv-german"]),
    ("ledger-refactor", 1, ["report-tables"]),
])
def test_a_ledger_reference_solution_is_the_ledger_suites_seed_and_patches(
        tmp_path, key, number, patches):
    project = STANDING.project(key)
    solved = _tree_files(orders.tree(project, number, tmp_path / "solved",
                                     solved=True))
    merged = _ledger_with(tmp_path, patches)
    code = {path: content for path, content in solved.items()
            if path.startswith(("ledger/", "tests/")) or path == "README.md"}
    assert code == merged, sorted(path for path in set(code) | set(merged)
                                  if code.get(path) != merged.get(path))


def test_the_ledger_reference_solutions_are_nine_files_and_no_more():
    files = sorted(
        path.relative_to(STANDING.directory).as_posix()
        for key in ("ledger-fix", "ledger-refactor")
        for path in (STANDING.project(key).directory / "reference").rglob("*.py"))
    assert len(files) == 9, files
