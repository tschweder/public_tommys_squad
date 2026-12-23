"""tests/test_bench_alone.py — a coding agent alone: its history, its Question Round, its money.

The Arm of a coding agent alone runs one fresh Claude Code session per Order,
on a strong model or on the open model with no squad around it. What is
proved here, with no model, no Docker and no provider — a session is a fake
that writes into its tree and a transcript:

- **the tree has a history of its own**: a git repository whose first commit
  is the seed, with one commit per Order and one of the owner's for the change
  that begins a later Wave; what a session planted in `.git` is never read or
  run by the harness, and each session gets a fresh `.git` made from the
  history;
- **a link of a Chain is stored as it stands after the link**, and a grade of
  that link made while the next link's session runs reads the stored tree;
- **one Question Round**: the Order's finished session resumed once with the
  owner's text, logged with the question and the answer, within what is left
  of the session's limits, and refused otherwise;
- **the limits of a session** are marked in its result and in the report, and
  a session ended at one is still committed and graded;
- **the open model alone** is counted by its key's own usage: Claude Code's
  own budget limit is not passed, the harness ends a session whose key figure
  rose by its limit, and a session's own cost is an estimate from its tokens;
- **a session that ended on an empty account halts the step** and is not the
  Order's attempt;
- **what still runs holds its room**: a session, a Question Round or the
  reviewer's session that runs holds the most it may still spend against the
  room of every other one until its result is recorded, and one that finds
  no room left is refused in one sentence;
- **the effort** an Arm names reaches the session, and none is sent without.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import cost  # noqa: E402
from scripts.bench import (actions, arms, claude_code, drive, facts, grading,  # noqa: E402
                           money, orders, record, report)

import _bench_invented as invented  # noqa: E402

STANDING = orders.load("standing")
STRONG = {"name": "alone", "kind": "claude-code", "model": "a-strong-model",
          "effort": "high", "image": "an-image:1", "network": "a-sealed-network",
          "proxy": "http://a-proxy:3128", "env_file": "/host/keys/key.env",
          "max_usd": "3.00", "timeout": 3600}
OPEN = {"name": "open-alone", "kind": "claude-code", "model": "an-open/model",
        "image": "an-image:1", "env_file": "/host/keys/open.env", "max_usd": "0.50",
        "timeout": 3600, "money": "key", "tools": "Bash,Read,Edit,Write,Glob,Grep"}
PRICES = {"an-open/model": cost.Price(input_per_million=Decimal("0.02"),
                                      output_per_million=Decimal("0.15"),
                                      currency="USD")}


def a_run(tmp_path, arm, *, suite=STANDING, run_id="r1") -> record.Run:
    return record.create(
        tmp_path, run_id=run_id, suite=suite.name, arm=arms.validate(dict(arm)),
        projects={project.key: {"slug": f"x-{project.key}", "owner": "bench",
                                "repo": f"x-{project.key}"}
                  for project in suite.projects}, clock=lambda: 0.0)


def git(*args, cwd) -> str:
    """git as a test reads a history, never inside the harness."""
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True, env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": os.devnull}).stdout


def transcript_of(*, session="s-1", usd=1.0, turns=7, final="Fertig.", usage=None,
                  subtype="success", **more) -> str:
    return json.dumps({"type": "result", "subtype": subtype, "session_id": session,
                       "total_cost_usd": usd, "num_turns": turns, "result": final,
                       "modelUsage": usage or {}, **more}) + "\n"


class Shell:
    """A session's container, without one: ``work(tree, call)`` changes the
    tree, and the transcript is ``transcripts[call]`` (the last one repeats)."""

    def __init__(self, *transcripts, work=None, code=0):
        self.transcripts = list(transcripts) or [transcript_of()]
        self.work, self.code = work, code
        self.ran: list[dict] = []

    def __call__(self, argv, *, stdin, transcript, timeout, **options):
        tree = Path(argv[argv.index("-v") + 1].split(":")[0])
        home = Path(argv[argv.index("-v", argv.index("-v") + 1) + 1].split(":")[0])
        call = len(self.ran)
        self.ran.append({"argv": argv, "stdin": stdin, "timeout": timeout,
                         "tree": tree, "home": home, **options})
        if self.work is not None:
            self.work(tree, call)
        Path(transcript).write_text(self.transcripts[min(call, len(self.transcripts) - 1)])
        return self.code


class OpenGuard:
    """A Money Guard with an open step and room, which records what it is asked."""

    def __init__(self, room="100"):
        self.asked, self.room, self.halted = [], room, None

    def room_for_session(self, kinds=("claude-code",)):
        self.asked.append(("room", tuple(kinds)))
        return Decimal(self.room)

    def allow(self, kind, **where):
        self.asked.append(kind)

    def check(self, when, **where):
        self.asked.append(when)
        return {"stopped": False, "spent": {}, "empty": []}

    def step(self):
        return {"sources": {}}

    def halt(self, reason, cause=None):
        self.halted = (reason, cause)


def deps(shell, clock=lambda: 100.0) -> claude_code.Deps:
    return claude_code.Deps(shell=shell, clock=clock, host_path=str,
                            prices=lambda: PRICES)


def history(run, project) -> Path:
    return claude_code.history_of(run, project)


def write(tree: Path, files: dict) -> None:
    for path, content in files.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(content)


# --- the tree's history ------------------------------------------------------------------------


def test_the_tree_is_a_repository_whose_first_commit_is_the_seed_with_one_commit_per_order(
        tmp_path):
    run = a_run(tmp_path, STRONG)
    seen = []

    def work(tree, call):
        # What the session sees: a clean tree whose log is every Order so far.
        seen.append((git("status", "--porcelain", cwd=tree),
                     git("log", "--format=%an: %s", cwd=tree).splitlines()))
        write(tree, {"zins/__init__.py": f"# session {call + 1}\n"})

    shell = Shell(work=work)
    first = claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    second = claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    assert seen[0] == ("", ["the owner: The seed."])
    message = STANDING.project("zins").wave(2).commit_message
    assert seen[1][0] == "" and seen[1][1] == [
        f"the owner: {message}", "the coding agent: Order 1 of zins: what the"
        " session left.", "the owner: The seed."]
    log = git("log", "--format=%H %an", cwd=history(run, "zins")).splitlines()
    assert [line.split(" ", 1)[1] for line in log] == [
        "the coding agent", "the owner", "the coding agent", "the owner"]
    assert first["commit"] == log[2].split()[0] and second["commit"] == log[0].split()[0]
    # Each Order's change can be read apart: the first commit of the agent
    # holds what the first session wrote.
    assert git("show", f"{first['commit']}:zins/__init__.py",
               cwd=history(run, "zins")) == "# session 1\n"
    seed = orders.seed_files(STANDING.project("zins"))
    root = log[3].split()[0]
    listed = git("ls-tree", "-r", "--name-only", root, cwd=history(run, "zins"))
    assert sorted(listed.split()) == sorted(seed)
    assert claude_code.last_commit(run, "zins") == second["commit"]


def test_an_order_whose_session_changed_nothing_still_has_its_commit(tmp_path):
    run = a_run(tmp_path, STRONG)
    found = claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 1)
    log = git("log", "--format=%H", cwd=history(run, "zins")).split()
    assert len(log) == 2 and found["commit"] == log[0]
    assert git("rev-parse", f"{log[0]}^{{tree}}", cwd=history(run, "zins")) == git(
        "rev-parse", f"{log[1]}^{{tree}}", cwd=history(run, "zins"))


def test_what_a_session_planted_in_git_is_never_run_or_followed_by_the_harness(tmp_path):
    run = a_run(tmp_path, STRONG)
    marker = tmp_path / "ran"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def plant(tree, call):
        if call:
            return
        dot = tree / ".git"
        hook = dot / "hooks" / "post-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        with (dot / "config").open("a") as config:
            config.write(f"[core]\n\tfsmonitor = touch {marker}\n"
                         f"\thooksPath = {dot / 'hooks'}\n"
                         f"[filter \"evil\"]\n\tclean = touch {marker}\n")
        (dot / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (dot / "objects" / "info" / "alternates").write_text(f"{elsewhere}\n")
        write(tree, {".gitattributes": "* filter=evil text eol=crlf\n",
                     "sub/.git": f"gitdir: {elsewhere}\n",
                     "zins/rechnen.py": "a = 1\nb = 2\n"})

    claude_code.session(deps(Shell(work=plant)), run, STANDING, OpenGuard(), "zins", 1)
    assert not marker.exists(), "no hook, monitor or filter a session wrote ran"
    head = git("rev-parse", "HEAD", cwd=history(run, "zins")).strip()
    # The file is committed as it lies, with no filter or attribute applied.
    assert git("show", f"{head}:zins/rechnen.py",
               cwd=history(run, "zins")) == "a = 1\nb = 2\n"
    listed = git("ls-tree", "-r", "--name-only", head, cwd=history(run, "zins"))
    assert "sub/.git" not in listed.split() and ".gitattributes" in listed.split()
    assert not (history(run, "zins") / "objects" / "info" / "alternates").exists()
    # The next session gets a fresh `.git`, made from the history alone.
    shell = Shell()
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    dot = run.claude_code / "trees" / "zins" / ".git"
    assert not (dot / "hooks").exists()
    config = (dot / "config").read_text()
    assert "fsmonitor" not in config and "evil" not in config and "origin" not in config
    assert not (dot / "objects" / "info" / "alternates").exists()
    assert not marker.exists()


def test_a_link_a_session_left_is_not_committed_and_refuses_the_next_session(tmp_path):
    run = a_run(tmp_path, STRONG)
    secret = tmp_path / "secret.env"
    secret.write_text("KEY=1\n")

    def leak(tree, call):
        (tree / "leak").symlink_to(secret)

    found = claude_code.session(deps(Shell(work=leak)), run, STANDING, OpenGuard(),
                                "zins", 1)
    assert found["commit"] is None and "link or a special file" in found["history"]
    with pytest.raises(claude_code.Refused, match="link or a special file.*leak"):
        claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 2)


# --- a Chain, link by link ------------------------------------------------------------------------


@pytest.fixture
def suite(tmp_path, monkeypatch):
    found = invented.load(tmp_path / "suites")
    monkeypatch.setattr(drive.orders, "load",
                        lambda name: found if name == found.name else STANDING)
    return found


def _drive(run, command, *more) -> int:
    return drive.main([command, "--run", run.run_id, "--results",
                       str(run.directory.parent), *more])


def test_a_grade_of_a_link_made_while_the_next_links_session_runs_reads_the_stored_tree(
        tmp_path, suite, monkeypatch, capsys):
    """The `order` line of a coding agent alone is written when its session
    has ended; a grade of link 1 made while link 2's session writes the Arm's
    tree still reads what link 1 left."""
    run = a_run(tmp_path, dict(STRONG), suite=suite)
    links = invented.solved_links(suite, tmp_path / "links")
    graded_meanwhile = []

    def work(tree, call):
        for entry in tree.iterdir():
            if entry.name != ".git":
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        if call == 0:
            shutil.copytree(links[1], tree, dirs_exist_ok=True)
            return
        # Link 2's session is half way: the package does not even import.
        shutil.copytree(links[2], tree, dirs_exist_ok=True)
        (tree / "tally" / "__init__.py").write_text("raise SystemExit(3)\n")
        assert _drive(run, "grade", "--project", "k", "--wave", "1") == 0
        graded_meanwhile.append(run.graded("k", 1))

    made = deps(Shell(work=work))
    monkeypatch.setattr(drive.claude_code, "Deps", lambda: made)
    monkeypatch.setattr(drive, "guard_of", lambda run: OpenGuard())
    monkeypatch.setattr(drive, "_grade_deps", lambda run, suite, key, work:
                        drive.GradeDeps(
                            tree=drive._single_agent_tree(run, suite, key),
                            hidden=lambda project, wave, repo, earlier:
                                grading.grade_local(project, wave, repo,
                                                    earlier=earlier),
                            own_tests=lambda repo: grading.own_tests(
                                suite, repo, run=grading.local_run),
                            graph_of=lambda text: (invented.graph(), ""),
                            told=lambda project, wave: []))
    assert _drive(run, "claude-code", "--project", "k", "--wave", "1") == 0, \
        capsys.readouterr().err
    stored = run.link_tree("k", 1)
    assert stored.is_dir() and not (stored / ".git").exists()
    assert _drive(run, "grade", "--project", "k", "--wave", "1") == 0
    first = run.graded("k", 1)
    assert first["passed"] is True
    assert first["graded"]["commit"] == claude_code.last_commit(run, "k", 1)
    assert _drive(run, "claude-code", "--project", "k", "--wave", "2") == 0, \
        capsys.readouterr().err
    meanwhile, = graded_meanwhile
    assert meanwhile["passed"] is True, "link 1 was graded on what it left"
    assert meanwhile["graded"]["commit"] == first["graded"]["commit"]
    assert run.link_tree("k", 2).is_dir()


def test_a_link_whose_question_round_changed_it_after_its_grade_is_graded_again_first(
        tmp_path, suite):
    run = a_run(tmp_path, dict(STRONG), suite=suite)

    def work(tree, call):
        write(tree, {"tally/extra.py": f"# call {call}\n"})

    shell = Shell(transcript_of(usd=0.5), transcript_of(usd=0.7), work=work)
    first = claude_code.session(deps(shell), run, suite, OpenGuard(), "k", 1)
    run.grades.mkdir()
    run.grade_file("k", 1).write_text(json.dumps(
        {"project": "k", "wave": 1, "points": 1, "max_points": 1, "passed": True,
         "graded": {"start": False, "commit": first["commit"]}}))
    asked = claude_code.question_round(deps(shell), run, suite, OpenGuard(), "k", 1,
                                       "Ja.")
    assert asked["commit"] and asked["commit"] != first["commit"]
    assert (run.link_tree("k", 1) / "tally" / "extra.py").read_text() == "# call 1\n"
    with pytest.raises(claude_code.Refused, match="graded on.*grade --project k"
                                                  " --wave 1"):
        claude_code.session(deps(shell), run, suite, OpenGuard(), "k", 2)


# --- one Question Round ---------------------------------------------------------------------------


QUESTION = ("Fertig bis auf eines: Der Vertrag sagt 30/360, der Test sagt"
            " act/365. Welche Regel gilt?")


def test_a_question_round_resumes_the_finished_session_once_and_is_logged(tmp_path):
    run = a_run(tmp_path, STRONG)

    def work(tree, call):
        if call == 1:
            write(tree, {"zins/rechnen.py": "# after the answer\n"})

    shell = Shell(transcript_of(usd=1.0657, final=QUESTION, turns=18),
                  transcript_of(usd=1.5, final="Erledigt.", turns=4), work=work)
    clock = iter([100.0, 100.0, 130.0, 131.0, 200.0, 260.0, 261.0])
    order = claude_code.session(deps(shell, clock=lambda: next(clock)), run,
                                STANDING, OpenGuard(), "zins", 1)
    asked = claude_code.question_round(deps(shell, clock=lambda: next(clock)), run,
                                       STANDING, OpenGuard(), "zins", 1,
                                       "Vertrag und bestehende Tests gelten.")
    first, again = shell.ran
    assert "--resume" not in first["argv"]
    argv = again["argv"]
    assert argv[argv.index("--resume") + 1] == "s-1", "the same session"
    assert again["home"] == first["home"] and again["tree"] == first["tree"]
    assert again["stdin"] == "Vertrag und bestehende Tests gelten."
    # The round has what is left of the session's limits.
    assert argv[argv.index("--max-budget-usd") + 1] == "1.9343"
    assert again["timeout"] == 3600 - order["wall_s"]
    assert asked["question"] == QUESTION
    assert asked["answer"] == "Vertrag und bestehende Tests gelten."
    assert asked["reported_usd"] == 0.4343 and asked["reported_total"] == 1.5
    assert money.claude_code_reported(run.claude_code)() == Decimal("1.5")
    stored = json.loads(claude_code.round_file(run, "zins", 1).read_text())
    assert stored == asked
    line = actions.read(run.actions)[-1]
    assert (line["kind"], line["group"], line["via"]) == (
        "answer", "decision", claude_code.VIA_ROUND)
    assert line["detail"] == {"question": QUESTION,
                              "answer": "Vertrag und bestehende Tests gelten."}
    assert asked["commit"] == claude_code.last_commit(run, "zins", 1)
    assert git("log", "-1", "--format=%s", cwd=history(run, "zins")).strip() == (
        "Order 1 of zins: what the Question Round changed.")
    with pytest.raises(claude_code.Refused, match="had its Question Round"):
        claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins",
                                   1, "Noch etwas.")
    # What the owner was told, for where a conflict was named: both messages.
    told = facts.told_alone(run, "zins", 1)
    assert [entry["where"] for entry in told] == [
        "the session's final message", "the final message of its Question Round"]


def test_a_round_that_changed_nothing_adds_no_commit(tmp_path):
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(usd=1.0), transcript_of(usd=1.2))
    order = claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    asked = claude_code.question_round(deps(shell), run, STANDING, OpenGuard(),
                                       "zins", 1, "Ja.")
    assert asked["commit"] is None
    assert claude_code.last_commit(run, "zins", 1) == order["commit"]


@pytest.mark.parametrize("change, said", [
    ("no session", "has no finished session"),
    ("ended before it reported", "no finished session to resume"),
    ("next wave", "wave 2 was given since"),
    ("money spent", "nothing is left for a round"),
    ("time spent", "nothing is left for a round"),
    ("empty answer", "the text is empty"),
])
def test_a_round_is_refused_without_a_session_to_resume_or_room_for_it(
        tmp_path, change, said):
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(usd=1.0))
    if change != "no session":
        claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    stored = run.claude_code / "zins-w1.json"
    record_ = json.loads(stored.read_text()) if stored.exists() else {}
    if change == "ended before it reported":
        record_.update(session_id=None, estimated=True)
    elif change == "next wave":
        claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    elif change == "money spent":
        record_.update(reported_usd=3.0)
    elif change == "time spent":
        record_.update(wall_s=3600.0)
    if record_ and change != "next wave":
        stored.write_text(json.dumps(record_))
    ran = len(shell.ran)
    with pytest.raises(claude_code.Refused, match=said):
        claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins",
                                   1, "" if change == "empty answer" else "Ja.")
    assert len(shell.ran) == ran and not claude_code.round_file(run, "zins", 1).exists()


def test_a_round_needs_room_under_the_cap_for_what_is_left_of_the_session(tmp_path):
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(usd=1.0))
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    with pytest.raises(money.Refused, match=r"2\.00 USD.*1\.5 USD"):
        claude_code.question_round(deps(shell), run, STANDING, OpenGuard(room="1.5"),
                                   "zins", 1, "Ja.")
    assert len(shell.ran) == 1


def test_the_report_holds_the_round_and_the_orders_whole_cost_and_time(tmp_path):
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(usd=1.0, final=QUESTION, turns=10),
                  transcript_of(usd=1.25, final="Erledigt.", turns=3))
    clock = iter([0.0, 0.0, 40.0, 41.0, 100.0, 120.0, 121.0])
    claude_code.session(deps(shell, clock=lambda: next(clock)), run, STANDING,
                        OpenGuard(), "zins", 1)
    claude_code.question_round(deps(shell, clock=lambda: next(clock)), run, STANDING,
                               OpenGuard(), "zins", 1, "Die Tests gelten.")
    doc = facts.arm_document(None, run, STANDING, cost.load_prices())
    plan = next(plan for plan in doc["plans"] if plan["ordered"])
    assert plan["cost"]["usd"] == 1.25 and plan["time"]["wall_seconds"] == 60.0
    assert plan["session"]["turns"] == 13
    assert plan["session"]["round"]["question"] == QUESTION
    assert plan["session"]["round"]["answer"] == "Die Tests gelten."
    text = report.run_markdown(report.run_document(STANDING, [doc],
                                                   generated_at="2026-12-22T00:00:00Z"))
    assert "| zins | 1 | 1.2500 | 13 | success | — | answered; nothing changed |" in text


# --- the limits of one session --------------------------------------------------------------------


def test_a_session_ended_at_a_limit_is_marked_committed_and_reported(tmp_path):
    run = a_run(tmp_path, STRONG)

    def work(tree, call):
        write(tree, {"zins/half.py": "# half done\n"})

    budget = Shell(transcript_of(usd=3.01, subtype="error_max_budget_usd"), work=work)
    spent = claude_code.session(deps(budget), run, STANDING, OpenGuard(), "zins", 1)
    assert spent["limit"] == "usd" and spent["commit"]

    class Cut(Shell):
        def __call__(self, argv, **options):
            super().__call__(argv, **options)
            Path(options["transcript"]).write_text(json.dumps({"type": "system"}) + "\n")
            return "timeout"

    cut = claude_code.session(deps(Cut(work=work)), run, STANDING, OpenGuard(),
                              "zins", 2)
    assert cut["limit"] == "time" and cut["estimated"] is True and cut["commit"]
    assert git("show", f"{cut['commit']}:zins/half.py",
               cwd=history(run, "zins")) == "# half done\n"
    doc = facts.arm_document(None, run, STANDING, cost.load_prices())
    text = report.run_markdown(report.run_document(STANDING, [doc],
                                                   generated_at="2026-12-22T00:00:00Z"))
    assert "| zins | 1 | 3.0100 | 7 | error_max_budget_usd | ended at its limit in" \
           " USD | — |" in text
    assert "ended at its time limit" in text


def test_the_effort_an_arm_names_reaches_the_session_and_none_is_sent_without():
    with_effort = claude_code.command(arms.validate(dict(STRONG)), name="n", tree="/t",
                                      home="/h")
    assert with_effort[with_effort.index("--effort") + 1] == "high"
    without = claude_code.command(arms.validate(
        {key: value for key, value in STRONG.items() if key != "effort"}),
        name="n", tree="/t", home="/h")
    assert "--effort" not in without
    assert "--effort" not in claude_code.command(arms.validate(dict(OPEN)), name="n",
                                                 tree="/t", home="/h")


def environment_of(argv: list[str]) -> dict:
    """The variables a `docker run` gives its container with `-e`."""
    return dict(argv[at + 1].split("=", 1) for at, word in enumerate(argv) if word == "-e")


def test_a_session_behind_a_proxy_reaches_its_own_local_server_directly(tmp_path):
    local = "127.0.0.1,localhost,::1"
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(final=QUESTION), transcript_of(final="Erledigt."))
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins", 1, "Ja.")
    session, round_ = (environment_of(call["argv"]) for call in shell.ran)
    for env in (session, round_):
        assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://a-proxy:3128"
        assert env["NO_PROXY"] == env["no_proxy"] == local, \
            "the agent's requests to a server it started must not go to the proxy"
    without = environment_of(claude_code.command(arms.validate(dict(OPEN)), name="n",
                                                 tree="/t", home="/h"))
    assert not {"HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "no_proxy"} & set(without)


# --- the open model alone -------------------------------------------------------------------------


def test_an_arms_money_is_what_its_sessions_report_or_its_keys_usage():
    assert arms.validate(dict(STRONG)).get("money") is None
    assert arms.validate(dict(OPEN))["money"] == "key"
    with pytest.raises(arms.ArmError, match="`money` is reported or key"):
        arms.validate(dict(OPEN, money="what-it-says"))


def test_claude_codes_own_budget_limit_is_not_passed_where_the_money_is_the_keys():
    strong = claude_code.command(arms.validate(dict(STRONG)), name="n", tree="/t",
                                 home="/h")
    assert strong[strong.index("--max-budget-usd") + 1] == "3.00"
    argv = claude_code.command(arms.validate(dict(OPEN)), name="n", tree="/t", home="/h")
    assert "--max-budget-usd" not in argv
    assert argv[argv.index("--tools") + 1] == "Bash,Read,Edit,Write,Glob,Grep"
    assert "WebSearch" not in " ".join(argv) and "WebFetch" not in " ".join(argv)
    assert "--max-budget-usd" not in claude_code.command(
        arms.validate(dict(OPEN)), name="n", tree="/t", home="/h", resume="s",
        budget="0.2")


class Usage:
    """A key's usage figure as a test moves it."""

    def __init__(self, figure="1.00"):
        self.figure, self.broken, self.empty = Decimal(figure), 0, ""

    def resolve(self, spec):
        def read():
            if self.broken:
                self.broken -= 1
                raise money.Refused("the usage endpoint answered HTTP 502")
            if self.empty:
                raise money.AccountEmpty(self.empty, self.figure)
            return self.figure
        return read


def keyed_guard(run, usage, *, source="openrouter-key:OPENROUTER_API_KEY",
                cap="4") -> money.Guard:
    guard = money.Guard(run.money, run.usage, resolve=usage.resolve,
                        clock=lambda: 1000.0)
    guard.open_step("step-3", by="Thomas", at="2026-12-22T10:00:00Z",
                    caps={"openrouter": Decimal(cap)}, sources={"openrouter": [source]})
    return guard


OPEN_USAGE = {"an-open/model": {"inputTokens": 1000, "outputTokens": 2000,
                                "cacheReadInputTokens": 3000,
                                "cacheCreationInputTokens": 0,
                                "costUSD": 0.0109, "costBasis": "unknown"}}


def test_a_session_of_the_open_model_is_held_to_its_limit_from_the_keys_figure(tmp_path):
    run = a_run(tmp_path, OPEN)
    usage = Usage("1.00")
    guard = keyed_guard(run, usage)

    class Rising(Shell):
        def __call__(self, argv, **options):
            watch = options["watch"]
            # The key's figure rises while the session runs; the harness reads
            # it and ends the session once it rose by the session's limit.
            usage.figure = Decimal("1.20")
            assert watch() is False
            usage.figure = Decimal("1.50")
            assert watch() is True
            super().__call__(argv, **options)
            return "limit"

    shell = Rising(transcript_of(usd=0.42, usage=OPEN_USAGE))
    found = claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    assert "--max-budget-usd" not in shell.ran[0]["argv"]
    assert found["limit"] == "usd" and found["ended_by"] == "usd"
    assert found["money"] == "key" and found["key_usd"] == 0.5
    # Its own cost is an estimate from its tokens; what Claude Code reported
    # is kept and counted nowhere.
    assert found["estimate_usd"] == round((4000 * 0.02 + 2000 * 0.15) / 1e6, 6)
    assert found["reported_usd"] == 0.42
    readings = money.readings(run.usage)
    assert [line["when"] for line in readings if line.get("project") == "zins"] == [
        "before-action", "before-session", "during-session", "during-session",
        "after-task"]
    doc = facts.arm_document(None, run, STANDING, PRICES)
    plan = next(plan for plan in doc["plans"] if plan["ordered"])
    assert plan["cost"]["usd"] == found["estimate_usd"] and plan["cost"]["estimated"]
    assert plan["cost"]["reported_usd"] == 0.42 and plan["cost"]["key_usd"] == 0.5
    text = report.run_markdown(report.run_document(STANDING, [doc],
                                                   generated_at="2026-12-22T00:00:00Z"))
    assert "counted nowhere" in text and "| Key's rise (USD) |" in text


def test_a_key_figure_that_cannot_be_read_twice_ends_the_session(tmp_path):
    run = a_run(tmp_path, OPEN)
    usage = Usage("1.00")
    guard = keyed_guard(run, usage)

    class Blind(Shell):
        def __call__(self, argv, **options):
            usage.broken = 2
            assert options["watch"]() is False
            ended = options["watch"]()
            super().__call__(argv, **options)
            return "limit" if ended else 0

    found = claude_code.session(deps(Blind()), run, STANDING, guard, "zins", 1)
    assert found["limit"] == "unread"


def test_the_open_models_sessions_need_a_cap_that_reads_the_key(tmp_path):
    run = a_run(tmp_path, OPEN)
    guard = money.Guard(tmp_path / "money.json", tmp_path / "usage.jsonl",
                        resolve=Usage().resolve, clock=lambda: 1000.0)
    guard.open_step("s", by="Thomas", at="2026-12-22T10:00:00Z",
                    caps={"openrouter": Decimal("4")},
                    sources={"openrouter": ["claude-code"]})
    with pytest.raises(money.Refused, match="counts the key"):
        claude_code.session(deps(Shell()), run, STANDING, guard, "zins", 1)
    assert drive.uncapped(run.arm, {"openrouter": Decimal(4)},
                          {"openrouter": ["claude-code"]}) != []
    assert drive.uncapped(run.arm, {"openrouter": Decimal(4)},
                          {"openrouter": ["openrouter-credits:OPENROUTER_API_KEY"]}) == []


def test_a_step_of_the_open_model_alone_is_not_opened_on_what_its_sessions_report(
        tmp_path, capsys):
    run = a_run(tmp_path, OPEN)
    code = _drive(run, "step-open", "--step", "3", "--go-by", "Thomas", "--go-at",
                  "2026-12-22", "--cap", "openrouter=4", "--source",
                  "openrouter=claude-code")
    assert code == 2
    assert "prices a model it does not know" in capsys.readouterr().err
    assert not run.money.exists()


def test_the_cost_check_puts_a_sessions_estimate_beside_the_keys_figure(
        tmp_path, monkeypatch, capsys):
    run = a_run(tmp_path, OPEN)
    usage = Usage("1.00")
    guard = keyed_guard(run, usage)
    shell = Shell(transcript_of(usd=0.0109, usage=OPEN_USAGE))
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    usage.figure = Decimal("1.0004")         # posted late
    monkeypatch.setattr(drive, "guard_of", lambda run: guard)
    assert _drive(run, "cost-check", "--project", "zins", "--wave", "1") == 0
    said = capsys.readouterr().out
    assert "come to 0.00038 USD (an estimate)" in said
    assert "Claude Code reported 0.0109 USD" in said
    assert "openrouter rose by 0.0004 USD" in said


# --- an empty account -----------------------------------------------------------------------------


EMPTY = (json.dumps({"type": "assistant", "error": "billing_error",
                     "message": {"content": [{"type": "text",
                                              "text": "Credit balance is too low"}]}})
         + "\n" + json.dumps({"type": "result", "subtype": "success", "is_error": True,
                              "session_id": "s-9", "total_cost_usd": 0,
                              "num_turns": 1, "result": "Credit balance is too low"})
         + "\n")


def test_a_session_that_ended_on_an_empty_account_halts_the_step_and_is_no_attempt(
        tmp_path):
    run = a_run(tmp_path, STRONG)
    usage = Usage("0")
    guard = money.Guard(tmp_path / "money.json", tmp_path / "usage.jsonl",
                        resolve=usage.resolve, clock=lambda: 1000.0)
    guard.open_step("s", by="Thomas", at="2026-12-22T10:00:00Z",
                    caps={"anthropic": Decimal("13")},
                    sources={"anthropic": ["claude-code"]})

    def work(tree, call):
        write(tree, {"zins/started.py": "# begun\n"})

    with pytest.raises(money.Halted, match="Credit balance is too low"):
        claude_code.session(deps(Shell(EMPTY, work=work)), run, STANDING, guard,
                            "zins", 1)
    step = guard.step()
    assert step["halted"]["cause"] == money.EMPTY_CAUSE
    assert not (run.claude_code / "zins-w1.json").exists()
    assert (run.claude_code / "zins-w1.transcript.jsonl.empty-1").exists()
    assert not (run.claude_code / "trees" / "zins" / "zins" / "started.py").exists()
    assert [line["kind"] for line in actions.read(run.actions)] == ["halt"]
    with pytest.raises(money.Halted):
        claude_code.session(deps(Shell()), run, STANDING, guard, "zins", 1)
    guard.resume()
    found = claude_code.session(deps(Shell()), run, STANDING, guard, "zins", 1)
    assert found["subtype"] == "success"
    assert [line["kind"] for line in actions.read(run.actions)] == ["halt", "order"]


def test_a_final_message_that_only_names_the_words_halts_nothing(tmp_path):
    run = a_run(tmp_path, STRONG)
    said = "Die Meldung 'Credit balance is too low' zeigt jetzt der Bericht an."
    guard = OpenGuard()
    claude_code.session(deps(Shell(transcript_of(final=said))), run, STANDING, guard,
                        "zins", 1)
    assert guard.halted is None


def test_a_halt_of_a_coding_agent_alone_is_resumed_without_the_panel(tmp_path, monkeypatch,
                                                                      capsys):
    run = a_run(tmp_path, STRONG)
    usage = Usage("0")
    guard = money.Guard(run.money, run.usage, resolve=usage.resolve)
    guard.open_step("s", by="Thomas", at="now", caps={"anthropic": Decimal(13)},
                    sources={"anthropic": ["claude-code"]})
    guard.halt("an empty account", cause=money.EMPTY_CAUSE)
    monkeypatch.setattr(drive, "guard_of", lambda run: guard)
    monkeypatch.delenv("BENCH_PANEL_URL", raising=False)
    assert _drive(run, "resume") == 0, capsys.readouterr().err
    assert actions.read(run.actions)[-1]["kind"] == "resume"


def test_what_a_session_left_in_its_home_is_checked_before_it_is_resumed(tmp_path):
    run = a_run(tmp_path, STRONG)
    shell = Shell(transcript_of(usd=1.0))
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    home = run.claude_code / "homes" / "zins-w1"
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(claude_code.Refused, match="home: .claude/settings.json"):
        claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins", 1,
                                   "Ja.")
    assert stat.S_ISLNK(os.lstat(home / ".claude" / "settings.json").st_mode)


def test_a_model_without_a_price_makes_the_estimate_too_low_and_the_report_says_so(
        tmp_path):
    run = a_run(tmp_path, OPEN)
    usage = {"another/model": {"inputTokens": 10, "outputTokens": 10}}
    found = claude_code.session(deps(Shell(transcript_of(usage=usage))), run, STANDING,
                                keyed_guard(run, Usage()), "zins", 1)
    assert found["unpriced"] == ["another/model"] and found["estimate_usd"] == 0
    doc = facts.arm_document(None, run, STANDING, PRICES)
    text = report.run_markdown(report.run_document(STANDING, [doc],
                                                   generated_at="2026-12-22T00:00:00Z"))
    assert "The estimates are too low: config/prices.yaml names no price for" \
           " another/model." in text


def test_a_file_that_can_be_run_is_committed_so(tmp_path):
    run = a_run(tmp_path, STRONG)

    def work(tree, call):
        write(tree, {"run.sh": "#!/bin/sh\n"})
        (tree / "run.sh").chmod(0o755)

    claude_code.session(deps(Shell(work=work)), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 2)
    listed = git("ls-tree", "HEAD", "run.sh", cwd=history(run, "zins"))
    assert listed.startswith("100755 ")


# --- what runs, runs alone on its tree --------------------------------------------------------------


def test_the_next_waves_session_is_refused_while_the_question_round_runs(tmp_path):
    run = a_run(tmp_path, STRONG)
    refused = []

    def work(tree, call):
        if call == 1:
            # The round is running: the next Wave's session would replace the
            # tree's `.git` and write the owner's change under it.
            with pytest.raises(claude_code.Refused, match="is running") as caught:
                claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=1.0), transcript_of(usd=1.2), work=work)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins", 1, "Ja.")
    assert len(shell.ran) == 2 and "the Question Round of zins, wave 1" in refused[0]
    assert not (run.claude_code / "zins-w2.json").exists()
    assert not actions.ordered(actions.read(run.actions), "zins", 2)
    # Once the round has ended, the next Wave is given as before.
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 2)


def test_a_question_round_is_refused_while_the_next_waves_session_runs(tmp_path):
    run = a_run(tmp_path, STRONG)
    refused = []

    def work(tree, call):
        if call == 1:
            with pytest.raises(claude_code.Refused, match="is running") as caught:
                claude_code.question_round(deps(shell), run, STANDING, OpenGuard(),
                                           "zins", 1, "Ja.")
            refused.append(str(caught.value))

    shell = Shell(work=work)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    assert len(shell.ran) == 2 and "the session of zins, wave 2" in refused[0]
    assert not claude_code.round_file(run, "zins", 1).exists()


def test_a_second_question_round_is_refused_while_the_first_runs(tmp_path):
    run = a_run(tmp_path, STRONG)
    refused = []

    def work(tree, call):
        if call == 1:
            with pytest.raises(claude_code.Refused, match="is running"):
                claude_code.question_round(deps(shell), run, STANDING, OpenGuard(),
                                           "zins", 1, "Noch einmal.")
            refused.append(call)

    shell = Shell(transcript_of(usd=1.0), transcript_of(usd=1.2), work=work)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.question_round(deps(shell), run, STANDING, OpenGuard(), "zins", 1, "Ja.")
    assert refused == [1] and len(shell.ran) == 2
    assert [line["kind"] for line in actions.read(run.actions)].count("answer") == 1


def test_a_link_of_a_chain_is_refused_while_the_round_of_the_link_before_runs(
        tmp_path, suite):
    run = a_run(tmp_path, dict(STRONG), suite=suite)

    def work(tree, call):
        if call == 1:
            with pytest.raises(claude_code.Refused, match="is running"):
                claude_code.session(deps(shell), run, suite, OpenGuard(), "k", 2)

    shell = Shell(transcript_of(usd=0.5), transcript_of(usd=0.7), work=work)
    claude_code.session(deps(shell), run, suite, OpenGuard(), "k", 1)
    claude_code.question_round(deps(shell), run, suite, OpenGuard(), "k", 1, "Ja.")
    assert len(shell.ran) == 2 and not (run.claude_code / "k-w2.json").exists()


def test_a_wave_is_not_graded_from_the_tree_while_a_session_on_it_runs(
        tmp_path, monkeypatch, capsys):
    run = a_run(tmp_path, STRONG)
    said = []

    def work(tree, call):
        if call == 1:
            tree_of = drive._single_agent_tree(run, STANDING, "zins")
            with pytest.raises(drive.REFUSALS, match="is running"):
                tree_of(tmp_path / "copy")
            said.append(call)

    shell = Shell(work=work)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    assert said == [1]
    # Once nothing runs, the tree is read.
    assert drive._single_agent_tree(run, STANDING, "zins")(tmp_path / "after")[1] \
        == claude_code.last_commit(run, "zins")


def test_what_marks_a_running_session_is_gone_when_it_ended_however_it_ended(tmp_path):
    run = a_run(tmp_path, STRONG)
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 1)
    assert claude_code.running(run) == []

    def fail(tree, call):
        raise OSError("the container could not be started")

    with pytest.raises(OSError):
        claude_code.session(deps(Shell(work=fail)), run, STANDING, OpenGuard(), "zins", 2)
    assert claude_code.running(run) == []


def test_a_harness_that_was_ended_while_its_session_ran_leaves_it_marked_as_running(
        tmp_path):
    """A harness that was interrupted while its session ran cannot know that
    the session's container ended: the mark stays, and the refusal says how
    to tell and what to do then."""
    run = a_run(tmp_path, STRONG)
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 1)

    def killed(tree, call):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        claude_code.session(deps(Shell(work=killed)), run, STANDING, OpenGuard(),
                            "zins", 2)
    marker = claude_code.running_dir(run) / "zins.json"
    assert [entry["container"] for entry in claude_code.running(run)] == [
        "bench-r1-zins-w2"]
    with pytest.raises(claude_code.Refused,
                       match=r"(?s)is running.*bench-r1-zins-w2.*remove"):
        claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 2)
    assert marker.exists()
    marker.unlink()
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 2)


def test_two_projects_of_an_arm_whose_money_is_reported_run_side_by_side(tmp_path):
    run = a_run(tmp_path, STRONG)
    beside = []

    def work(tree, call):
        if call == 0:
            beside.append(claude_code.session(deps(shell), run, STANDING, OpenGuard(),
                                              "ledger-refactor", 1))

    shell = Shell(work=work)
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 1)
    assert len(beside) == 1 and len(shell.ran) == 2


def test_no_second_session_of_the_open_model_alone_runs_beside_one_that_runs(tmp_path):
    """The key's figure counts every session that spends with the key, so a
    session's limit held from it is that session's only while no other runs:
    a session of another project beside it would be ended at a fraction of
    its limit and marked as ended at it."""
    run = a_run(tmp_path, OPEN)
    usage = Usage("1.00")
    guard = keyed_guard(run, usage)
    refused = []

    def work(tree, call):
        if call == 0:
            with pytest.raises(claude_code.Refused, match="(?s)is running.*key") \
                    as caught:
                claude_code.session(deps(shell), run, STANDING, guard,
                                    "ledger-refactor", 1)
            refused.append(str(caught.value))
            with pytest.raises(claude_code.Refused, match="is running"):
                claude_code.question_round(deps(shell), run, STANDING, guard,
                                           "zins", 1, "Ja.")

    shell = Shell(transcript_of(usd=0.0109, usage=OPEN_USAGE), work=work)
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    assert len(shell.ran) == 1 and "the session of zins, wave 1" in refused[0]
    assert not (run.claude_code / "ledger-refactor-w1.json").exists()
    # Once it has ended, the other project's session starts.
    claude_code.session(deps(Shell(transcript_of(usage=OPEN_USAGE))), run, STANDING,
                        guard, "ledger-refactor", 1)


def test_a_question_round_of_the_open_model_alone_is_held_from_the_keys_figure(tmp_path):
    run = a_run(tmp_path, OPEN)
    usage = Usage("1.00")
    guard = keyed_guard(run, usage)

    class Spending(Shell):
        def __call__(self, argv, **options):
            if len(self.ran) == 0:
                usage.figure += Decimal("0.10")
                found = super().__call__(argv, **options)
                return found
            # The round has what is left of the session's 0.50 USD: 0.40.
            watch = options["watch"]
            usage.figure += Decimal("0.30")
            assert watch() is False
            usage.figure += Decimal("0.10")
            assert watch() is True
            super().__call__(argv, **options)
            return "limit"

    shell = Spending(transcript_of(usd=0.0109, usage=OPEN_USAGE, final=QUESTION),
                     transcript_of(usd=0.02, usage=OPEN_USAGE))
    order = claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    assert order["key_usd"] == 0.1
    asked = claude_code.question_round(deps(shell), run, STANDING, guard, "zins", 1,
                                       "Ja.")
    argv = shell.ran[1]["argv"]
    assert argv[argv.index("--resume") + 1] == "s-1"
    assert "--max-budget-usd" not in argv
    assert asked["limit"] == "usd" and asked["key_usd"] == 0.4
    assert asked["money"] == "key" and asked["estimate_usd"] == 0
    # The round's own tokens are what was added to the session's: none here.
    assert all(value == 0 for value in asked["model_usage"]["an-open/model"].values()
               if isinstance(value, int))
    whens = [line["when"] for line in money.readings(run.usage)
             if line.get("project") == "zins"]
    assert whens[-4:] == ["before-session", "during-session", "during-session",
                          "after-task"]


# --- what still runs is held against the room ------------------------------------------------------


def reported_guard(run, cap: str) -> money.Guard:
    """A Money Guard whose cap counts what the run's sessions reported."""
    guard = money.Guard(run.money, run.usage, clock=lambda: 1000.0,
                        resolve=lambda spec: money.claude_code_reported(run.claude_code))
    guard.open_step("step-2", by="Thomas", at="2026-12-22T10:00:00Z",
                    caps={"anthropic": Decimal(cap)},
                    sources={"anthropic": ["claude-code"]},
                    allowances={"anthropic": Decimal(0)})
    return guard


def one_sentence(text: str) -> bool:
    return ". " not in text and "\n" not in text


def test_a_session_is_refused_while_one_that_runs_holds_the_room_it_needs(tmp_path):
    """A session is counted only once it has reported. Two sessions started
    side by side, each with room under the cap for its own `max_usd`, would
    both be admitted against the same room: the one that still runs holds
    its `max_usd` against it until its result is recorded."""
    run = a_run(tmp_path, STRONG)
    guard = reported_guard(run, "4")
    refused = []

    def work(tree, call):
        if call == 0:
            with pytest.raises(money.Refused) as caught:
                claude_code.session(deps(shell), run, STANDING, guard,
                                    "ledger-refactor", 1)
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=1.0), work=work)
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    assert len(shell.ran) == 1 and len(refused) == 1
    said = refused[0]
    assert "3.00 USD" in said and "the session of zins, wave 1" in said
    assert "held" in said and one_sentence(said), said
    assert not (run.claude_code / "ledger-refactor-w1.json").exists()
    assert not actions.ordered(actions.read(run.actions), "ledger-refactor", 1)
    assert claude_code.running(run) == []
    # Once the first session's result is recorded, only what it spent counts:
    # 1.00 of 4, and the next session has room for its 3.00.
    claude_code.session(deps(Shell()), run, STANDING, guard, "ledger-refactor", 1)


def test_a_question_round_holds_what_is_left_of_its_session_while_it_runs(tmp_path):
    run = a_run(tmp_path, STRONG)
    guard = reported_guard(run, "5.5")
    refused = []

    def work(tree, call):
        if call == 1:
            # The round runs and holds the 2.00 USD left of its session: 5.5
            # less 1.00 spent less 2.00 held leaves no room for 3.00.
            with pytest.raises(money.Refused, match="(?s)held.*Question Round") \
                    as caught:
                claude_code.session(deps(shell), run, STANDING, guard,
                                    "ledger-refactor", 1)
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=1.0), transcript_of(usd=1.2), work=work)
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    claude_code.question_round(deps(shell), run, STANDING, guard, "zins", 1, "Ja.")
    assert len(refused) == 1 and one_sentence(refused[0]), refused
    # Once the round's result is recorded: 5.5 less 1.20 spent has room for 3.00.
    claude_code.session(deps(Shell()), run, STANDING, guard, "ledger-refactor", 1)
    assert claude_code.running(run) == []


def test_a_round_is_refused_while_a_session_that_runs_holds_the_room(tmp_path):
    run = a_run(tmp_path, STRONG)
    guard = reported_guard(run, "5")
    refused = []

    def work(tree, call):
        if call == 1:
            with pytest.raises(money.Refused, match="(?s)held.*ledger-refactor") \
                    as caught:
                claude_code.question_round(deps(shell), run, STANDING, guard,
                                           "zins", 1, "Ja.")
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=1.0), work=work)
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    # 5 less 1.00 spent less 3.00 held by ledger-refactor leaves 1.00, and the
    # round may spend the 2.00 left of its session.
    claude_code.session(deps(shell), run, STANDING, guard, "ledger-refactor", 1)
    assert len(refused) == 1 and one_sentence(refused[0]), refused
    assert not claude_code.round_file(run, "zins", 1).exists()


def a_review(run):
    (run.review / "trees").mkdir(parents=True)
    (run.review / "prompt.txt").write_text("You review pairs.\n")
    return arms.validate(dict(STRONG, name="reviewer"))


def test_the_reviewers_session_holds_its_room_while_it_runs(tmp_path):
    run = a_run(tmp_path, STRONG)
    guard, reviewer = reported_guard(run, "5"), a_review(run)
    refused = []

    def work(tree, call):
        if call == 0:
            with pytest.raises(money.Refused, match="(?s)held.*review") as caught:
                claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=2.5, final="{}"), work=work)
    claude_code.review_session(deps(shell), run, guard, reviewer)
    assert len(shell.ran) == 1 and len(refused) == 1 and one_sentence(refused[0])
    assert claude_code.running(run) == []


def test_the_reviewers_session_is_refused_while_a_session_holds_the_room(tmp_path):
    run = a_run(tmp_path, STRONG)
    guard, reviewer = reported_guard(run, "5"), a_review(run)
    refused = []

    def work(tree, call):
        if call == 0:
            with pytest.raises(money.Refused, match="(?s)held.*zins") as caught:
                claude_code.review_session(deps(shell), run, guard, reviewer)
            refused.append(str(caught.value))

    shell = Shell(transcript_of(usd=1.0), work=work)
    claude_code.session(deps(shell), run, STANDING, guard, "zins", 1)
    assert len(shell.ran) == 1 and len(refused) == 1 and one_sentence(refused[0])
    assert not (run.claude_code / "review.json").exists()


def test_a_mark_an_ended_harness_left_holds_its_room_and_the_refusal_names_it(
        tmp_path):
    """A harness ended while its session ran cannot know that the container
    ended: the session may still spend, so its `max_usd` stays held until the
    mark is removed."""
    run = a_run(tmp_path, STRONG)
    guard = reported_guard(run, "4")

    def killed(tree, call):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        claude_code.session(deps(Shell(work=killed)), run, STANDING, guard, "zins", 1)
    with pytest.raises(money.Refused, match="(?s)held.*zins.json") as caught:
        claude_code.session(deps(Shell()), run, STANDING, guard, "ledger-refactor", 1)
    assert one_sentence(str(caught.value))
    (claude_code.running_dir(run) / "zins.json").unlink()
    claude_code.session(deps(Shell()), run, STANDING, guard, "ledger-refactor", 1)


# --- the real shell ---------------------------------------------------------------------------------


@pytest.fixture
def docker_on_path(tmp_path, monkeypatch):
    """A `docker` that only records what it was asked and lets the session's
    stand-in end, in place of the real one."""
    folder = tmp_path / "bin"
    folder.mkdir()
    asked, ended = tmp_path / "docker-asked", tmp_path / "ended"
    fake = folder / "docker"
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> {asked}\ntouch {ended}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ.get('PATH', '')}")
    return asked, ended


def _stand_in(ended: Path, code: int = 0) -> list[str]:
    """A process in place of a session's container: it copies standard input
    to its output and waits until `docker rm -f` said to end, or ends."""
    script = ("import os, sys, time\n"
              "sys.stdout.write(sys.stdin.read()); sys.stdout.flush()\n"
              f"end = time.monotonic() + {30 if code is None else 0}\n"
              f"while time.monotonic() < end and not os.path.exists({str(ended)!r}):\n"
              "    time.sleep(0.02)\n"
              f"sys.exit({code or 0})\n")
    return [sys.executable, "-c", script, "--name", "bench-a-session"]


def test_the_real_shell_ends_a_session_its_watch_says_to_end(tmp_path, docker_on_path):
    asked, ended = docker_on_path
    readings = []

    def watch():
        readings.append(len(readings))
        return len(readings) == 2

    transcript = tmp_path / "t.jsonl"
    code = claude_code._shell(_stand_in(ended, None), stdin="the order\n",
                              transcript=transcript, timeout=20, watch=watch,
                              every=0.05)
    assert code == "limit" and readings == [0, 1]
    assert asked.read_text().split() == ["rm", "-f", "bench-a-session"]
    assert transcript.read_text() == "the order\n"


def test_the_real_shell_ends_a_watched_session_at_its_time(tmp_path, docker_on_path):
    asked, ended = docker_on_path
    code = claude_code._shell(_stand_in(ended, None), stdin="", transcript=tmp_path / "t",
                              timeout=0.3, watch=lambda: False, every=0.05)
    assert code == "timeout"
    assert asked.read_text().split() == ["rm", "-f", "bench-a-session"]


def test_the_real_shell_answers_the_exit_code_of_a_watched_session_that_ended(
        tmp_path, docker_on_path):
    asked, ended = docker_on_path
    code = claude_code._shell(_stand_in(ended, 3), stdin="x", transcript=tmp_path / "t",
                              timeout=20, watch=lambda: False, every=0.05)
    assert code == 3 and not asked.exists()


def test_a_later_waves_session_that_did_not_start_is_started_again_on_the_owners_change(
        tmp_path):
    run = a_run(tmp_path, STRONG)
    claude_code.session(deps(Shell()), run, STANDING, OpenGuard(), "zins", 1)

    def half(tree, call):
        write(tree, {"zins/left-over.py": "# the attempt that left no record\n"})

    with pytest.raises(claude_code.Refused, match="did not start"):
        claude_code.session(deps(Shell("", work=half)), run, STANDING, OpenGuard(),
                            "zins", 2)
    seen = []
    shell = Shell(work=lambda tree, call: seen.append(
        git("log", "--format=%an: %s", cwd=tree).splitlines()))
    claude_code.session(deps(shell), run, STANDING, OpenGuard(), "zins", 2)
    message = STANDING.project("zins").wave(2).commit_message
    assert seen[0][0] == f"the owner: {message}" and len(seen[0]) == 3
    head = git("rev-parse", "HEAD", cwd=history(run, "zins")).strip()
    listed = git("ls-tree", "-r", "--name-only", head, cwd=history(run, "zins"))
    assert "zins/left-over.py" not in listed.split()
    assert [line["kind"] for line in actions.read(run.actions)] == [
        "order", "commit", "order"]
