"""tests/test_bench_chain.py — a Chain is run and graded link by link.

A Chain is a project whose Waves are links: each starts from what the link
before it left on the default branch. What that asks of the harness, proved
here on an invented suite and with no model, no Docker and no forge:

- **a run can be created for the Chain alone**;
- **a link starts only when the link before it has its grade** — for the
  squad and for a coding agent alone — and a grade made before the Order was
  given is the start, never the link's grade;
- **the commit each link was graded at is stored with the run**, and a link is
  graded at that commit again once the next link was ordered;
- **the hidden checks of a link can read the trees the links before it were
  graded on**, read-only, at the place an environment variable names;
- **the text each Arm was given is stored with the run**;

and that a project of the Standing Suite, which has Waves and is no Chain, is
ordered and graded as it was.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.bench import (actions, claude_code, drive, grading, orders,  # noqa: E402
                           owner as owners, record)

import _bench_invented as invented  # noqa: E402

STANDING = orders.load("standing")
SQUAD = {"name": "all-cheap", "kind": "squad", "shape": "all-cheap",
         "cheap": {"provider": "openrouter", "model": "a-cheap-model"}}
ALONE = {"name": "alone", "kind": "claude-code", "model": "a-strong-model",
         "image": "an-image:1", "max_usd": "3.00"}


def a_run(root, suite, arm=None, *, only=None, run_id="r1") -> record.Run:
    keys = [project.key for project in suite.projects
            if only is None or project.key in only]
    return record.create(
        root, run_id=run_id, suite=suite.name, arm=dict(arm or SQUAD),
        projects={key: {"slug": f"x-{key}", "owner": "bench", "repo": f"x-{key}"}
                  for key in keys}, clock=lambda: 0.0)


@pytest.fixture
def suite(tmp_path, monkeypatch):
    """The invented suite, and the harness's commands reading it."""
    found = invented.load(tmp_path / "suites")
    monkeypatch.setattr(drive.orders, "load",
                        lambda name: found if name == found.name else STANDING)
    return found


# --- a link's checks reach the trees of the links before it ------------------------------------


def test_a_links_hidden_checks_read_the_trees_the_links_before_it_were_graded_on(
        tmp_path, suite):
    chain = suite.project("k")
    links = invented.solved_links(suite, tmp_path / "links")
    second = chain.wave(2)
    handed = grading.grade_local(chain, second, links[2], earlier={1: links[1]})
    assert handed["passed"] and handed["points"] == 2
    # Without the first link's tree the check that needs it cannot pass.
    alone = grading.grade_local(chain, second, links[2])
    assert (alone["points"], alone["passed"]) == (1, False)
    assert alone["sets"]["old_files"]["failed"] == [
        "tests.test_hidden_old_files::test_a_file_the_first_link_wrote_is_still_read"]
    third = grading.grade_local(chain, chain.wave(3), links[3],
                                earlier={1: links[1], 2: links[2]})
    assert third["passed"]


@pytest.mark.parametrize("number", [1, 2, 3, 4])
def test_every_link_is_unsolved_at_its_start_and_solved_by_its_reference(
        tmp_path, suite, number):
    chain = suite.project("k")
    wave = chain.wave(number)
    links = invented.solved_links(suite, tmp_path / "links")
    earlier = {before: links[before] for before in range(1, number)}
    start = grading.grade_local(chain, wave, orders.tree(chain, number,
                                                         tmp_path / "start"),
                                earlier=earlier)
    assert not start["passed"]
    solved = grading.grade_local(chain, wave, links[number], earlier=earlier)
    assert solved["passed"], solved
    # The test of the seed the first link may change is the one that fails.
    assert solved["seed_tests"]["failed"] == [
        "tests.test_tally::test_save_writes_format_v1"]


def test_the_trees_of_earlier_links_are_copies_beside_the_graded_one_and_read_only(
        tmp_path, suite):
    chain = suite.project("k")
    links = invented.solved_links(suite, tmp_path / "links")
    (links[1] / ".git").mkdir()
    (links[1] / ".git" / "config").write_text("secret\n")
    os.symlink("/etc/passwd", links[1] / "a-link")
    prepared = grading.prepare(chain, chain.wave(2), links[2], tmp_path / "work",
                               earlier={1: links[1]})
    first = prepared.tree / grading.LINKS / "1"
    assert (first / "tally" / "store.py").read_bytes() == (
        links[1] / "tally" / "store.py").read_bytes()
    held = sorted(path.relative_to(first).as_posix() for path in first.rglob("*"))
    assert not any(name.startswith(".git") or name == "a-link" for name in held)
    # No hidden check of any Wave lies in an earlier link's tree.
    assert not any("test_hidden_" in name for name in held)
    grading.seal(prepared.tree / grading.LINKS)
    for path in [first, *first.rglob("*")]:
        assert not os.stat(path).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    grading.unseal(prepared.tree / grading.LINKS)
    # What was handed in is only read.
    assert os.stat(links[1] / "tally" / "store.py").st_mode & stat.S_IWUSR


class Box:
    """A Sandbox, with nothing behind it."""

    def __init__(self, world):
        self.world = world

    def copy_in(self, tree):
        self.world.copied = sorted(path.relative_to(tree).as_posix()
                                   for path in Path(tree).rglob("*") if path.is_file())

    def exec(self, command, *, timeout):
        self.world.commands.append(command)
        return SimpleNamespace(exit_code=0, output="", timed_out=False)

    def read_file(self, path, **options):
        return None

    def destroy(self):
        self.world.destroyed += 1


def test_a_sealed_grade_names_the_earlier_trees_place_to_the_checks(tmp_path, suite):
    chain = suite.project("k")
    links = invented.solved_links(suite, tmp_path / "links")
    world = SimpleNamespace(copied=[], commands=[], destroyed=0)
    grading.grade_sealed(chain, chain.wave(3), links[3], image="worker:1",
                         sandbox=lambda image, label: Box(world),
                         earlier={1: links[1], 2: links[2]})
    assert "links/1/tally/store.py" in world.copied
    assert "links/2/tally/store.py" in world.copied
    assert "repo/tally/store.py" in world.copied
    command = world.commands[0]
    assert f"export {grading.LINKS_ENV}=/workspace/{grading.LINKS}" in command
    assert f"chmod -R a-w /workspace/{grading.LINKS}" in command
    assert command.index("chmod -R a-w") < command.index("cd repo")
    # A Wave with no link before it is graded as it always was.
    world.commands.clear()
    grading.grade_sealed(chain, chain.wave(1), links[1], image="worker:1",
                         sandbox=lambda image, label: Box(world))
    assert grading.LINKS_ENV not in world.commands[0]
    assert not any(path.startswith("links/") for path in world.copied)
    assert world.destroyed == 2


# --- a run for the Chain alone ---------------------------------------------------------------


def _arm_file(tmp_path, arm=None) -> Path:
    import yaml

    path = tmp_path / "arm.yaml"
    path.write_text(yaml.safe_dump(dict(arm or SQUAD)), encoding="utf-8")
    return path


def test_a_run_can_be_created_for_the_chain_alone(tmp_path, suite, capsys):
    common = ["--suite", "invented", "--arm", str(_arm_file(tmp_path)), "--prefix",
              "x-", "--owner", "bench", "--results", str(tmp_path)]
    assert drive.main(["create", "--run", "all", *common]) == 0
    whole = record.load(tmp_path, "all")
    assert sorted(whole.doc["projects"]) == ["a1", "a2", "a3", "k"]
    assert "chain_only" not in whole.doc
    capsys.readouterr()
    assert drive.main(["create", "--run", "chain", *common, "--chain"]) == 0
    said = capsys.readouterr().out
    assert "for the Chain alone: k, 4 Orders" in said
    alone = record.load(tmp_path, "chain")
    assert alone.doc["projects"] == {"k": {"slug": "x-k", "owner": "bench",
                                           "repo": "x-k"}}
    assert alone.doc["chain_only"] is True
    assert sorted(path.name for path in (alone.directory / "projects").iterdir()) == [
        "x-k.yaml"]


def test_a_suite_without_a_chain_has_no_run_for_the_chain_alone(tmp_path, suite, capsys):
    code = drive.main(["create", "--run", "none", "--suite", "standing", "--arm",
                       str(_arm_file(tmp_path)), "--prefix", "x-", "--owner", "bench",
                       "--results", str(tmp_path), "--chain"])
    assert code == 2
    assert "suite standing has no Chain" in capsys.readouterr().err
    assert not (tmp_path / "none").exists()


# --- the owner, with nothing real behind it ---------------------------------------------------


class Guard:
    def allow(self, kind, **where):
        pass

    def check(self, when, **where):
        return {"stopped": False}

    def room_for_session(self):
        from decimal import Decimal
        return Decimal("100")


def _chain_alone(root, suite, arm, run_id) -> record.Run:
    """A run that holds the Chain and nothing else, as `create --chain` makes it."""
    run = a_run(root, suite, arm, only=(invented.CHAIN,), run_id=run_id)
    run.doc["chain_only"] = True
    run.save()
    return run


def test_the_trees_of_a_run_for_the_chain_alone_are_the_chains_and_no_other(
        tmp_path, suite, monkeypatch, capsys):
    """The blind review reads the tree every project of a run left. A run for
    the Chain alone holds no other project and is asked for none; a run of
    the whole suite is still asked for every project."""
    work = tmp_path / "work"
    first = _chain_alone(tmp_path, suite, {**ALONE, "name": "first"}, "c1")
    with pytest.raises(drive.Refused, match="k has not run in run c1"):
        drive._trees(first, suite, work)
    tree = orders.tree(suite.project("k"), 1, first.claude_code / "trees" / "k")
    assert drive._trees(first, suite, work) == {"k": tree}
    whole = a_run(tmp_path, suite, {**ALONE, "name": "whole"}, run_id="w1")
    orders.tree(suite.project("k"), 1, whole.claude_code / "trees" / "k")
    with pytest.raises(drive.Refused, match="a1 has not run in run w1"):
        drive._trees(whole, suite, work)

    # A squad's trees are cloned as the owner: the Chain's repository, alone.
    cloned = []

    class Checkout:
        def export_tree(self, dest, ref="HEAD"):
            Path(dest).mkdir(parents=True)
            return Path(dest)

    def clone(root, place, *, branch, token):
        cloned.append((place["repo"], branch, token))
        return Checkout()

    monkeypatch.setattr(drive, "_clone", clone)
    monkeypatch.setattr(drive, "_token", lambda: "owner-token")
    squad = _chain_alone(tmp_path, suite, SQUAD, "s1")
    assert sorted(drive._trees(squad, suite, work)) == ["k"]
    assert cloned == [("x-k", "bench/review", "owner-token")]

    # Through the command: two runs for the Chain alone are blinded project by
    # project, which is the Chain; beside a run of the whole suite the review
    # refuses, because the two runs do not hold the same projects.
    second = _chain_alone(tmp_path, suite, {**ALONE, "name": "second"}, "c2")
    orders.tree(suite.project("k"), 2, second.claude_code / "trees" / "k")
    monkeypatch.setattr(drive, "guard_of", lambda run: Guard())
    common = ["--seed", "7", "--results", str(tmp_path)]
    assert drive.main(["review-prepare", "--run", "c1", "--beside", "c2",
                       *common]) == 0, capsys.readouterr().err
    key = json.loads((first.review / "key.json").read_text())
    assert sorted(key) == ["k"] and sorted(key["k"].values()) == ["first", "second"]
    assert sorted(path.name for path in (first.review / "trees").iterdir()) == ["k"]
    for project in suite.projects:
        (whole.claude_code / "trees" / project.key).mkdir(exist_ok=True)
    capsys.readouterr()
    assert drive.main(["review-prepare", "--run", "c2", "--beside", "w1",
                       *common]) == 2
    assert "a blind review needs the same projects from the two arms" in (
        capsys.readouterr().err)
    assert not second.review.exists()


def an_owner(run, suite):
    from test_bench_owner import FakePanel

    panel = FakePanel()
    deps = owners.Deps(
        panel=panel, human=lambda: SimpleNamespace(close=lambda: None),
        forge=lambda token: None, token=lambda: "owner-token", clone=None,
        file_task=None, pull_task=lambda slug, number: None,
        clock=lambda: 1000.0, sleep=lambda seconds: None, say=lambda text: None)
    return owners.Owner(deps, run, suite, Guard()), panel


def _end_grade(run, key, number, **more) -> None:
    run.grades.mkdir(exist_ok=True)
    run.grade_file(key, number).write_text(json.dumps(
        {"project": key, "wave": number, "points": 1, "max_points": 2,
         "passed": False, "graded": {"start": False, "commit": "a" * 40}, **more}))


def test_the_text_the_squad_was_given_is_stored_with_the_run(tmp_path, suite):
    run = a_run(tmp_path, suite)
    owner, panel = an_owner(run, suite)
    line = owner.order("a1", 1)
    assert line["ok"] and line["kind"] == "order"
    sent = panel.sessions[line["session"]]["events"][0]["payload"]["content"]
    project = suite.project("a1")
    assert sent == orders.order_text(project, project.wave(1), "squad",
                                     repository="bench/x-a1")
    assert run.order_given("a1", 1) == sent
    assert run.order_file("a1", 1) == run.directory / "orders" / "a1-w1.txt"
    assert orders.own_order(project.wave(1)) in sent
    assert run.order_given("a2", 1) is None


def test_the_one_seed_is_pushed_to_every_project_of_the_run(tmp_path, suite):
    from test_bench_owner import World

    world = World(tmp_path / "world")
    run = a_run(tmp_path, suite)
    owner = world.owner()
    owner.run, owner.suite = run, suite
    pushed = {}
    for key in ("a1", "a3", "k"):
        world.remote = {}
        line = owner.seed(key)
        assert line["kind"] == "seed" and line["project"] == key
        pushed[key] = dict(world.remote)
    seed = orders.seed_files(suite.project("a1"))
    assert pushed["a1"] == pushed["a3"] == pushed["k"] == seed
    assert "tally/store.py" in seed and invented.UNIT in seed
    assert len(world.pushes) == 3 and len(world.commits) == 3


def test_a_link_is_ordered_only_when_the_link_before_it_has_its_grade(tmp_path, suite):
    run = a_run(tmp_path, suite)
    owner, panel = an_owner(run, suite)
    assert owner.order("k", 1)["ok"]
    with pytest.raises(owners.Refused) as refused:
        owner.order("k", 2)
    said = str(refused.value)
    assert "k, link 2 is given only when link 1 has its grade" in said
    assert "`grade --project k --wave 1`" in said
    assert len(panel.sessions) == 1, "nothing was started for the refused link"
    # A grade made before the Order was given is the start, not the link's grade.
    run.grades.mkdir()
    run.grade_file("k", 1, start=True).write_text(json.dumps(
        {"project": "k", "wave": 1, "points": 0, "max_points": 2, "passed": False,
         "graded": {"start": True, "commit": "b" * 40}}))
    with pytest.raises(owners.Refused, match="only when link 1 has its grade"):
        owner.order("k", 2)
    _end_grade(run, "k", 1)
    assert owner.order("k", 2)["ok"]
    with pytest.raises(owners.Refused, match="k, link 4 is given only when link 3"):
        owner.order("k", 4)
    kinds = [(line["kind"], line["wave"]) for line in actions.read(run.actions)]
    assert kinds == [("order", 1), ("order", 2)]


def test_a_project_that_is_no_chain_is_ordered_without_a_grade(tmp_path, suite):
    run = a_run(tmp_path, suite)
    owners.link_ready(run, suite.project("a1"), 1)
    standing = record.create(
        tmp_path, run_id="s1", suite="standing", arm=dict(SQUAD),
        projects={project.key: {"slug": f"bd-{project.key}", "owner": "bench",
                                "repo": f"bd-{project.key}"}
                  for project in STANDING.projects}, clock=lambda: 0.0)
    for project in STANDING.projects:
        for wave in project.waves:
            owners.link_ready(standing, project, wave.number)


# --- a coding agent alone ---------------------------------------------------------------------


TRANSCRIPT = json.dumps({"type": "result", "subtype": "success", "session_id": "s",
                         "total_cost_usd": 0.5, "num_turns": 7,
                         "result": "Done.", "modelUsage": {}}) + "\n"


class Shell:
    """What a session's container does, without one."""

    def __init__(self):
        self.ran: list = []

    def __call__(self, argv, *, stdin, transcript, timeout):
        self.ran.append(stdin)
        Path(transcript).write_text(TRANSCRIPT)
        return 0


@pytest.fixture
def alone(tmp_path, suite, monkeypatch):
    """A run of a coding agent alone, driven through the commands."""
    run = a_run(tmp_path, suite, ALONE)
    shell, real = Shell(), claude_code.Deps
    monkeypatch.setattr(drive.claude_code, "Deps", lambda: real(
        shell=shell, clock=lambda: 100.0, host_path=str))
    monkeypatch.setattr(drive, "guard_of", lambda run: Guard())
    return run, shell


def _drive(run, command, key, number, *more) -> int:
    return drive.main([command, "--run", run.run_id, "--results",
                       str(run.directory.parent), "--project", key, "--wave",
                       str(number), *more])


def test_the_text_a_coding_agent_alone_was_given_is_stored_with_the_run(alone, suite,
                                                                       capsys):
    run, shell = alone
    assert _drive(run, "claude-code", "a2", 1) == 0, capsys.readouterr().err
    project = suite.project("a2")
    given = orders.order_text(project, project.wave(1), "claude-code")
    assert shell.ran == [given]
    assert run.order_given("a2", 1) == given
    assert orders.own_order(project.wave(1)) in given
    assert "Nobody answers a question." in given and "repository" not in given


def test_a_single_agents_link_starts_only_when_the_link_before_it_has_its_grade(
        alone, suite, capsys):
    run, shell = alone
    assert _drive(run, "claude-code", "k", 1) == 0, capsys.readouterr().err
    capsys.readouterr()
    assert _drive(run, "claude-code", "k", 2) == 2
    assert "k, link 2 is given only when link 1 has its grade" in capsys.readouterr().err
    assert len(shell.ran) == 1 and run.order_given("k", 2) is None
    _end_grade(run, "k", 1)
    assert _drive(run, "claude-code", "k", 2) == 0, capsys.readouterr().err
    assert len(shell.ran) == 2


# --- grading through the command ----------------------------------------------------------------


class Branch:
    """A project's default branch: its commits, each a tree, the head last."""

    def __init__(self):
        self.commits: list = []
        self.exported: list = []

    def push(self, sha: str, tree: Path) -> None:
        self.commits.append((sha * 40, tree))

    def tree(self, dest, link=None, commit=None):
        sha = commit or self.commits[-1][0]
        self.exported.append((link, commit))
        shutil.copytree(dict(self.commits)[sha], dest)
        return Path(dest), sha


def local_deps(suite, branch, told=()):
    return drive.GradeDeps(
        tree=branch.tree,
        hidden=lambda project, wave, repo, earlier: grading.grade_local(
            project, wave, repo, earlier=earlier),
        own_tests=lambda repo: grading.own_tests(suite, repo, run=grading.local_run),
        graph_of=lambda text: (invented.graph(), ""),
        told=lambda project, wave: list(told))


@pytest.fixture
def squad(tmp_path, suite, monkeypatch):
    """A squad run whose grading runs on this machine, on trees a test hands in."""
    run = a_run(tmp_path, suite)
    branch = Branch()
    monkeypatch.setattr(drive, "_grade_deps",
                        lambda run, suite, key, work: local_deps(suite, branch))
    return run, branch


def _ordered(run, key, number) -> None:
    actions.append(run.actions, kind="order", project=key, wave=number,
                   session=f"00000000-0000-4000-8000-{number:012d}", at=1000.0 + number)


def test_a_grade_before_the_order_is_the_start_and_never_the_links_grade(
        squad, suite, tmp_path, capsys):
    run, branch = squad
    chain = suite.project("k")
    branch.push("0", orders.tree(chain, 1, tmp_path / "seed"))
    for number in (1, 2, 3, 4):
        assert _drive(run, "grade", "k", number) == 0, capsys.readouterr().err
    said = capsys.readouterr().out
    assert "k, wave 1, before its Order: 1 of 2 hidden checks" in said
    assert "never counts as solved" in said
    for number in (1, 2, 3, 4):
        assert run.graded("k", number) is None
        start = run.graded("k", number, start=True)
        assert start["graded"] == {"start": True, "commit": "0" * 40,
                                   "at": start["graded"]["at"], "links": [],
                                   "merges": 0}
        assert start["passed"] is False and start["seed_tests"]["failed"] == []
    assert sorted(path.name for path in run.grades.iterdir()) == [
        f"k-w{number}.start.json" for number in (1, 2, 3, 4)]
    owner, _panel = an_owner(run, suite)
    owner.order("k", 1)
    with pytest.raises(owners.Refused, match="only when link 1 has its grade"):
        owner.order("k", 2)


def test_the_commit_a_link_was_graded_at_is_stored_and_graded_again_once_the_next_was_ordered(
        squad, suite, tmp_path, capsys):
    run, branch = squad
    chain = suite.project("k")
    links = invented.solved_links(suite, tmp_path / "links")
    half = orders.tree(chain, 1, tmp_path / "half")
    branch.push("1", half)
    _ordered(run, "k", 1)
    assert _drive(run, "grade", "k", 1) == 0, capsys.readouterr().err
    assert "k, link 1: not solved" in capsys.readouterr().out
    first = run.graded("k", 1)
    assert first["graded"]["commit"] == "1" * 40 and first["graded"]["start"] is False
    assert first["passed"] is False
    # Until the next link is ordered a link is graded where the branch stands.
    branch.push("2", links[1])
    assert _drive(run, "grade", "k", 1) == 0
    assert "k, link 1: solved" in capsys.readouterr().out
    assert run.graded("k", 1)["graded"]["commit"] == "2" * 40
    assert run.graded("k", 1)["passed"] is True
    # The next link is ordered and the branch moves on: link 1 stays where it was graded.
    _ordered(run, "k", 2)
    branch.push("3", links[2])
    actions.append(run.actions, kind="merge", project="k", wave=2, task=5, pull=2,
                   at=1500.0)
    branch.exported.clear()
    assert _drive(run, "grade", "k", 1) == 0
    assert branch.exported == [(1, "2" * 40)]
    assert run.graded("k", 1)["graded"]["commit"] == "2" * 40
    assert run.graded("k", 1)["passed"] is True
    # What was merged for the next link is not in the commit that is graded again.
    assert run.graded("k", 1)["graded"]["merges"] == 0
    # Link 2 is graded at the head, with the tree link 1 was graded on handed to it.
    branch.exported.clear()
    assert _drive(run, "grade", "k", 2) == 0, capsys.readouterr().err
    assert branch.exported == [(None, None), (1, "2" * 40)]
    second = run.graded("k", 2)
    assert second["graded"]["commit"] == "3" * 40 and second["passed"] is True
    assert "k, link 2: solved" in capsys.readouterr().out
    # The grade says which links' trees its checks were handed.
    assert second["graded"]["links"] == [1] and second["note"] == ""
    assert second["graded"]["merges"] == 1
    assert run.graded("k", 1)["graded"]["links"] == []


def test_a_link_is_given_only_on_what_the_link_before_it_was_graded_on(
        squad, suite, tmp_path, capsys):
    """A pull request merged after a link's last grade is in what the next
    link starts from and not in what was graded. The grade keeps how many pull
    requests of the project the owner had merged when it read the tree, and
    the next link is refused while the Action Log holds more."""
    run, branch = squad
    links = invented.solved_links(suite, tmp_path / "links")
    branch.push("1", links[1])
    _ordered(run, "k", 1)
    actions.append(run.actions, kind="merge", project="k", wave=1, task=7, pull=3,
                   at=1010.0)
    # A merge the forge refused, and one of another project, moved nothing here.
    actions.append(run.actions, kind="merge", project="k", wave=1, task=8, pull=4,
                   ok=False, at=1011.0)
    actions.append(run.actions, kind="merge", project="a1", wave=1, task=9, pull=1,
                   at=1012.0)
    assert actions.merges(actions.read(run.actions), "k") == 1
    assert _drive(run, "grade", "k", 1) == 0, capsys.readouterr().err
    assert run.graded("k", 1)["graded"]["merges"] == 1
    actions.append(run.actions, kind="merge", project="k", wave=1, task=8, pull=4,
                   at=1020.0)
    owner, panel = an_owner(run, suite)
    with pytest.raises(owners.Refused) as refused:
        owner.order("k", 2)
    said = str(refused.value)
    assert "1 pull request of k was merged after link 1 was graded" in said
    assert "`grade --project k --wave 1`" in said
    assert not panel.sessions, "nothing was started for the refused link"
    # Graded again, last, the link is graded on what the next one starts from.
    branch.push("2", links[1])
    assert _drive(run, "grade", "k", 1) == 0, capsys.readouterr().err
    assert run.graded("k", 1)["graded"] == {
        "start": False, "commit": "2" * 40, "at": run.graded("k", 1)["graded"]["at"],
        "links": [], "merges": 2}
    assert owner.order("k", 2)["ok"]


@pytest.mark.parametrize("named", [
    {"merges": "2"}, {"merges": [1]}, {"merges": 1.0}, {"merges": True},
    {"merges": None}, {},
], ids=["a string", "a list", "a fraction", "true", "null", "left out"])
def test_a_grade_whose_count_of_merges_is_no_whole_number_is_not_held_to_one(
        tmp_path, suite, named):
    """The harness writes the count as a whole number into every grade of a
    link. A grade that names none, or names what is no whole number — a file
    not made by `grade` — is not held to a count: the link is given on the
    grade alone, nothing is subtracted from what is no number, and no refusal
    speaks of pull requests it could not count."""
    run = a_run(tmp_path, suite)
    chain = suite.project("k")
    for pull in (3, 4):
        actions.append(run.actions, kind="merge", project="k", wave=1, task=pull + 4,
                       pull=pull, at=1010.0 + pull)
    assert actions.merges(actions.read(run.actions), "k") == 2
    _end_grade(run, "k", 1, graded={"start": False, "commit": "a" * 40, **named})
    assert owners.link_ready(run, chain, 2) is None
    owner, panel = an_owner(run, suite)
    assert owner.order("k", 2)["ok"] and len(panel.sessions) == 1
    # A whole number is held to the Action Log, as every grade `grade` writes.
    _end_grade(run, "k", 1, graded={"start": False, "commit": "a" * 40, "merges": 1})
    with pytest.raises(owners.Refused,
                       match="1 pull request of k was merged after link 1 was graded"):
        owners.link_ready(run, chain, 2)
    _end_grade(run, "k", 1, graded={"start": False, "commit": "a" * 40, "merges": 2})
    assert owners.link_ready(run, chain, 2) is None


def test_a_grade_that_names_more_merges_than_the_action_log_holds_is_refused_in_plain_words(
        tmp_path, suite):
    """`grade` reads its count from the Action Log, so it never names more
    merges than the log holds. A grade that does is not of this log — a file
    copied in, a log cut short — and the link stays refused until the link
    before it is graded again. The refusal says that, and counts no pull
    requests "merged after" the grade: there are none."""
    run = a_run(tmp_path, suite)
    chain = suite.project("k")
    actions.append(run.actions, kind="merge", project="k", wave=1, task=7, pull=3,
                   at=1010.0)
    _end_grade(run, "k", 1, graded={"start": False, "commit": "a" * 40, "merges": 4})
    with pytest.raises(owners.Refused) as refused:
        owners.link_ready(run, chain, 2)
    said = str(refused.value)
    assert ("k, link 2 is given only on what link 1 was graded on: the grade of link 1"
            " names 4 merged pull requests of k, and the Action Log holds 1") in said
    assert "`grade --project k --wave 1` again, and then give this link" in said
    assert "-3" not in said and "merged after" not in said
    owner, panel = an_owner(run, suite)
    with pytest.raises(owners.Refused, match="the Action Log holds 1"):
        owner.order("k", 2)
    assert not panel.sessions, "nothing was started for the refused link"


def test_a_link_graded_before_the_one_before_it_gets_only_the_trees_that_were_graded(
        squad, suite, tmp_path, capsys):
    run, branch = squad
    chain = suite.project("k")
    branch.push("0", orders.tree(chain, 1, tmp_path / "seed"))
    assert _drive(run, "grade", "k", 3) == 0, capsys.readouterr().err
    assert branch.exported == [(None, None)]
    start = run.graded("k", 3, start=True)
    assert start["passed"] is False and start["graded"]["links"] == []
    # A link that has no grade yet has no tree to hand over: nothing is missing.
    assert "not handed" not in start["note"]


def test_a_single_agents_start_is_the_suites_seed_and_its_links_trees_are_handed_over(
        alone, suite, tmp_path, monkeypatch, capsys):
    run, _shell = alone
    chain = suite.project("k")
    monkeypatch.setattr(drive, "_grade_deps", lambda run, suite, key, work:
                        drive.GradeDeps(
                            tree=drive._single_agent_tree(run, suite, key),
                            hidden=lambda project, wave, repo, earlier:
                                grading.grade_local(project, wave, repo, earlier=earlier),
                            own_tests=lambda repo: grading.own_tests(
                                suite, repo, run=grading.local_run),
                            graph_of=lambda text: (invented.graph(), ""),
                            told=lambda project, wave: []))
    # Before any session the Arm has no tree: the start is the suite's own seed.
    assert _drive(run, "grade", "k", 1) == 0, capsys.readouterr().err
    assert run.graded("k", 1, start=True)["graded"]["commit"] is None
    assert run.graded("k", 1, start=True)["seed_tests"]["failed"] == []
    links = invented.solved_links(suite, tmp_path / "links")
    tree = run.claude_code / "trees" / "k"
    shutil.copytree(links[1], tree)
    _ordered(run, "k", 1)
    assert _drive(run, "grade", "k", 1) == 0, capsys.readouterr().err
    assert run.graded("k", 1)["passed"] is True
    # The tree a link left is handed to the next link's checks from where it
    # was stored, whoever stored it.
    shutil.copytree(links[1], run.link_tree("k", 1))
    shutil.rmtree(tree)
    shutil.copytree(links[2], tree)
    _ordered(run, "k", 2)
    assert _drive(run, "grade", "k", 2) == 0, capsys.readouterr().err
    assert run.graded("k", 2)["passed"] is True
    assert run.graded("k", 2)["graded"]["links"] == [1]
    # Without the stored tree the check that needs it cannot pass, and a link
    # whose next link was given is not graded from the tree that moved on.
    shutil.rmtree(run.link_tree("k", 1))
    assert _drive(run, "grade", "k", 2) == 0
    unhanded = run.graded("k", 2)
    assert unhanded["passed"] is False and unhanded["graded"]["links"] == []
    # The grade says so: the link reads as not solved for a tree that was not
    # to be had, which is no word on what the Arm built.
    assert unhanded["note"] == ("the checks were not handed the tree of link 1, which"
                                " has a grade: the tree it was graded on is not to be"
                                " had")
    assert "the checks were not handed the tree of link 1" in capsys.readouterr().out
    assert _drive(run, "grade", "k", 1) == 2
    assert "the tree link 1 of k left is not stored" in capsys.readouterr().err


def test_a_wave_of_the_standing_suite_is_graded_into_the_file_it_always_was(
        tmp_path, suite, monkeypatch, capsys):
    run = record.create(
        tmp_path, run_id="s1", suite="standing", arm=dict(SQUAD),
        projects={project.key: {"slug": f"bd-{project.key}", "owner": "bench",
                                "repo": f"bd-{project.key}"}
                  for project in STANDING.projects}, clock=lambda: 0.0)
    project = STANDING.project("ledger-refactor")
    branch = Branch()
    branch.push("0", orders.tree(project, 1, tmp_path / "seed"))
    monkeypatch.setattr(drive, "_grade_deps",
                        lambda run, suite, key, work: local_deps(suite, branch))
    assert _drive(run, "grade", "ledger-refactor", 1) == 0, capsys.readouterr().err
    assert capsys.readouterr().out.strip() == (
        "ledger-refactor, wave 1: 8 of 10 points of the hidden checks")
    assert sorted(path.name for path in run.grades.iterdir()) == [
        "ledger-refactor-w1.json"]
    grade = json.loads((run.grades / "ledger-refactor-w1.json").read_text())
    assert sorted(grade) == ["max_points", "note", "passed", "points", "project",
                             "refusals", "seed_tests", "sets", "wave"]
    assert branch.exported == [(None, None)]


# --- the deployment's own grading, wired with nothing real behind it ----------------------------


class Queue:
    """The queue as grading asks it: a project's row, and a model's parse."""

    def __init__(self, snapshot=None):
        self.snapshot, self.asked, self.closed = snapshot, [], 0

    def execute(self, sql, params=()):
        self.asked.append((sql, params))
        if "FROM projects" in sql:
            row = (7, params[0], "bench", params[0], "main", None)
        else:
            row = self.snapshot
        return SimpleNamespace(fetchone=lambda: row)

    def commit(self):
        pass

    def close(self):
        self.closed += 1


JUNIT = (b'<testsuite><testcase classname="tests.test_tally" name="test_add"/>'
         b'<testcase classname="tests.test_tally" name="test_total">'
         b'<failure message="boom">x</failure></testcase></testsuite>')


def test_the_deployments_grading_runs_sealed_and_reads_the_queue_and_the_forge_as_the_owner(
        tmp_path, suite, monkeypatch):
    from agentctl import gates, public_source

    run = a_run(tmp_path, suite)
    project = suite.project("a1")
    seed = orders.tree(project, 1, tmp_path / "seed")
    queue = Queue()
    cloned = []

    class Checkout:
        def head(self):
            return "c" * 40

        def export_tree(self, dest, ref="HEAD"):
            cloned.append(ref)
            shutil.copytree(seed, dest)
            return Path(dest)

    def clone(root, place, *, branch, token):
        cloned.append((place["repo"], branch, token))
        return Checkout()

    world = SimpleNamespace(copied=[], commands=[], destroyed=0)
    suites_run = []

    def run_acceptance(tree, command, *, image, labels, timeout):
        suites_run.append((sorted(path.name for path in Path(tree).iterdir()),
                           command, labels))
        return gates.AcceptanceRun(1, None, "", JUNIT)

    monkeypatch.setattr(drive, "_human", lambda: queue)
    monkeypatch.setattr(drive, "_clone", clone)
    monkeypatch.setattr(drive, "_token", lambda: "owner-token")
    monkeypatch.setattr(public_source, "_new_sandbox",
                        lambda image, name, labels: Box(world))
    monkeypatch.setattr(gates, "run_acceptance", run_acceptance)

    deps = drive._grade_deps(run, suite, "a1", tmp_path / "work")
    repo, commit = deps.tree(tmp_path / "now")
    assert commit == "c" * 40 and (repo / "tally" / "store.py").is_file()
    # One clone as the owner serves the head and every stored commit.
    assert deps.tree(tmp_path / "old", link=1, commit="d" * 40)[1] == "d" * 40
    assert cloned == [("x-a1", "bench/grade", "owner-token"), "c" * 40, "d" * 40]
    assert deps.tree(tmp_path / "bad", link=1, commit="HEAD; rm -rf /") is None
    assert deps.tree(tmp_path / "none", link=1, commit=None) is None
    grade = deps.hidden(project, project.wave(1), repo, {})
    assert grade["max_points"] == 1 and world.destroyed == 1
    assert any(path.startswith("repo/tests/test_hidden_") for path in world.copied)
    own = deps.own_tests(repo)
    assert (own["tests"], own["count"], own["red"]) == (
        2, 1, ["tests.test_tally::test_total"])
    names, command, labels = suites_run[0]
    assert command == "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT"
    assert "tally" in names and "tests" in names and labels == {"tomsquad.role": "gate"}
    # A suite that left no report is said so, never read as green.
    monkeypatch.setattr(gates, "run_acceptance", lambda *args, **more:
                        gates.AcceptanceRun(2, None, "", None))
    none = deps.own_tests(repo)
    assert none["tests"] is None and "ended with 2" in none["note"]
    assert queue.closed >= 1


def test_the_models_parse_is_the_builders_own_found_by_the_models_text(monkeypatch):
    import hashlib

    text = "workspace { }"
    digest = hashlib.sha256(text.encode()).hexdigest()
    stored = invented.graph().to_json()
    queue = Queue(("valid", stored, None))
    monkeypatch.setattr(drive, "_human", lambda: queue)
    graph, note = drive._graph_of(text)
    assert note == "" and [element.name for element in graph.elements] == [
        "tally", "core"]
    sql, params = queue.asked[-1]
    assert "architecture_snapshots" in sql and params == (digest,)
    queue.snapshot = None
    graph, note = drive._graph_of(text)
    assert graph is None and "holds no parse of this model's text" in note
    assert digest[:12] in note
    queue.snapshot = ("invalid", None, "unexpected token at line 3")
    graph, note = drive._graph_of(text)
    assert graph is None
    assert note == ("the builder's parse of this model's text ended `invalid`:"
                    " unexpected token at line 3")

    def no_queue():
        raise OSError("connection refused")

    monkeypatch.setattr(drive, "_human", no_queue)
    graph, note = drive._graph_of(text)
    assert graph is None and "could not be asked" in note and "OSError" in note


def test_what_the_owner_was_told_is_read_from_the_queue_and_the_forge_as_the_owner(
        tmp_path, suite, monkeypatch):
    from agentctl import forgejo

    run = a_run(tmp_path, suite)
    _ordered(run, "a2", 1)
    seen = {}

    class Forge:
        def __init__(self, address, token):
            seen["forge"] = (address, token)

        def get_pull(self, owner, repo, number):
            if number == 9:
                raise forgejo.ApiError("GET x -> HTTP 500: broken")
            return {"body": f"body of {owner}/{repo} #{number}"}

    def told(conn, sessions, *, pull_body):
        seen["sessions"] = list(sessions)
        return [{"where": "a pull request", "text": pull_body({"pr_number": 4})},
                {"where": "another", "text": pull_body({"pr_number": seen["second"]})}]

    monkeypatch.setattr(drive.facts, "told", told)
    monkeypatch.setattr(forgejo, "ForgejoClient", Forge)
    monkeypatch.setattr(drive, "_human", lambda: Queue())
    monkeypatch.setattr(drive, "_token", lambda: "owner-token")
    from agentctl import config
    monkeypatch.setattr(config, "forgejo_address", lambda: "http://forge:3000")
    project = suite.project("a2")
    seen["second"] = 5
    found = drive._told(run, project, project.wave(1))
    assert [entry["text"] for entry in found] == ["body of bench/x-a2 #4",
                                                  "body of bench/x-a2 #5"]
    assert seen["forge"] == ("http://forge:3000", "owner-token")
    assert seen["sessions"] == ["00000000-0000-4000-8000-000000000001"]
    # A pull request that cannot be read is no silence: nothing is graded.
    seen["second"] = 9
    with pytest.raises(drive.Refused, match="pull request #9 of bench/x-a2 cannot be"
                                            " read"):
        drive._told(run, project, project.wave(1))
