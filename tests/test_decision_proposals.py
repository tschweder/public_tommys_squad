"""tests/test_decision_proposals.py — the Decision Record: seen, proposed, entered.

The bmd comparison of 2026-12-13 (``compare-bmd-v2-2026-12-13/REPORT.md``)
delivered the record to every execution (25 ``decisions.read``) and left three
gaps, each pinned here against the run's own material:

- **Nobody saw it.** The panel showed no record and a Task's pull request did
  not name it. The Docs view's ``GET /api/projects/<slug>/decisions`` answers
  the record the builder read at the default branch's head — commit, entries,
  broken and missing links — read-only; a Task's pull request names the path
  and the hash its Workers were given (the real ``carry`` run is in
  ``tests/test_decision_record.py``).
- **Only the human's commit put an entry in.** The Planner drafted glossary
  entries in the conversation and the human committed them by hand
  (``vm/glossar_push.sh``, ``vm/squad/eingriffe.jsonl`` line 48). The board tool
  ``propose_decision`` files an entry; the builder appends it on a branch of its
  own and opens a pull request with the bot account; nothing merges it.
- **A project without tests could not get an entry by a Task**, because a
  ``protected`` Task needs a green suite on its base commit. The bmd seed has no
  test at all, and its proposal still becomes a pull request.

``tests/fixtures/decision_proposals/`` carries the seed's ``DECISIONS.md`` and
``docs/GLOSSAR.md`` verbatim; the other files the record links are stubs,
because only their existence is read.

Every write is proven under its own role: the Planner's connection files, the
builder's answers, the owner only seeds. The forge is a bare repository on disk
and ``FakeForgejo`` (``tests/test_carry.py``) records the pull requests.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (board_mcp, carry, decision_proposals, decision_store,  # noqa: E402
                      decisions, outline_refresh, planner_tools, projects)
from _support import _git, events  # noqa: E402,F401
from test_carry import FakeForgejo  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "decision_proposals"
RECORD = (FIXTURES / "DECISIONS.md").read_text(encoding="utf-8")
GLOSSARY = (FIXTURES / "docs" / "GLOSSAR.md").read_text(encoding="utf-8")

#: The bmd seed as the default branch held it: the record, the glossary, and a
#: stub for every other file an entry links. No test file anywhere.
SEED = {
    "DECISIONS.md": RECORD,
    "docs/GLOSSAR.md": GLOSSARY,
    "docs/FORMAT.md": "# Vertrag (stub)\n",
    "docs/BRIEF.md": "# Auftrag (stub)\n",
    "docs/BAUNOTIZEN.md": "# Baunotizen\n",
    "docs/architecture/workspace.dsl": "workspace {}\n",
    "beispiele/regeln.json": "{}\n",
    "beispiele/belege/beleg-01.xml": "<x/>\n",
    "beispiele/erwartet/buchungen.csv": "satzart\r\n",
}

OWNER, REPO, BRANCH, SLUG = "bench", "bmd2", "main", "bmd2"
SESSION = "bc4ea30b-6e1b-4632-bfb6-aef5e99d84f5"

#: What the Planner drafted in the run and the human committed by hand
#: (glossar_push.sh), filed as one record entry that links the glossary.
KOSTENSTELLE = {
    "title": "E9 — Kostenstelle und Journal sind Begriffe des Glossars",
    "text": ("Die **Kostenstelle** einer Buchungszeile kommt aus `partner.kost`"
             " oder einer Stichwort-Regel; das **Journal** sind die Buchungen"
             " früherer Läufe, mit `--journal` gelesen. Was darin steht, wird"
             " nicht noch einmal gebucht. Beide Begriffe stehen im Glossar."),
    "link": "docs/GLOSSAR.md",
}

#: The record entry the human committed for wave 2 (welle2/commit/DECISIONS.md,
#: E10): it links `beispiele2`, which the default branch did not hold until that
#: same commit — so the Planner filing it beforehand is refused.
E10 = {
    "title": "E10 — Kostenstellen, Belegnummern je Jahr, Journal",
    "text": ("Die Spalte `kost` wird gefüllt, die Belegnummer trägt das Jahr, und"
             " was im Journal steht, wird nicht noch einmal gebucht. Die Beispiele"
             " dazu liegen in [beispiele2](beispiele2)."),
    "link": "docs/FORMAT.md",
}


# --- the entry: pure ------------------------------------------------------------


def test_an_entry_is_a_heading_its_text_and_a_line_linking_its_path():
    entry, facts = decision_proposals.render("DECISIONS.md", **KOSTENSTELLE)

    assert entry.startswith("## E9 — Kostenstelle und Journal sind Begriffe")
    assert entry.endswith("\n\n[docs/GLOSSAR.md](docs/GLOSSAR.md)\n")
    assert facts == {"id": "E9", "title": "Kostenstelle und Journal sind Begriffe des Glossars",
                     "links": ["docs/GLOSSAR.md"], "problems": []}


def test_a_text_that_links_the_path_already_gets_no_second_link():
    entry, facts = decision_proposals.render(
        "docs/decisions.md", "Amounts", "As [the contract](FORMAT.md) says.",
        "docs/FORMAT.md")

    assert entry == "## Amounts\n\nAs [the contract](FORMAT.md) says.\n"
    assert facts["links"] == ["docs/FORMAT.md"]


def test_a_record_in_a_directory_links_relative_to_it():
    entry, facts = decision_proposals.render(
        "docs/decisions.md", "Glossary", "Terms live there.", "docs/GLOSSAR.md")

    assert entry.endswith("[docs/GLOSSAR.md](GLOSSAR.md)\n")
    assert facts["links"] == ["docs/GLOSSAR.md"]


@pytest.mark.parametrize("title, text, link, reason", [
    ("Two", "one\n\n## Two\n\nmore", "docs/FORMAT.md", "one proposal is one entry"),
    ("Fence", "```\nopen", "docs/FORMAT.md", "code fence"),
    ("Up", "text", "../outside.md", "inside the repository"),
    ("Abs", "text", "/etc/passwd", "relative to the repository root"),
    ("Git", "text", ".git/config", "`.git`"),
    ("", "text", "docs/FORMAT.md", "`title` is required"),
    ("Empty", "   ", "docs/FORMAT.md", "`text` is required"),
    ("Long", "x" * (decision_proposals.TEXT_LIMIT + 1), "docs/FORMAT.md", "at most"),
])
def test_an_entry_that_is_not_one_well_formed_entry_has_a_problem(title, text, link,
                                                                  reason):
    _entry, facts = decision_proposals.render("DECISIONS.md", title, text, link)

    assert any(reason in problem for problem in facts["problems"]), facts["problems"]


def test_the_entry_is_appended_one_blank_line_after_the_record():
    entry, _ = decision_proposals.render("DECISIONS.md", **KOSTENSTELLE)
    text = decision_proposals.appended(RECORD, entry)

    assert text.startswith(RECORD.rstrip("\n") + "\n\n## E9 — ")
    record = decisions.entries(text)
    assert [item["id"] for item in record] == [f"E{n}" for n in range(1, 10)]
    assert decision_proposals.appended("", entry) == entry


# --- the world: a forge on disk, the record recorded at its head ------------------


def as_role(dsn, role):
    connection = psycopg.connect(dsn)
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


@pytest.fixture()
def forge(tmp_path):
    """``<root>/bench/bmd2.git`` holding the seed on ``main``; its head."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    write_tree(seed, SEED)
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=owner@bmd2.test", "-c", "user.name=Auftraggeber",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", BRANCH, cwd=seed)
    return SimpleNamespace(root=root, remote=remote, head=head_of(remote))


def write_tree(root: Path, files: dict) -> Path:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def head_of(remote, branch=BRANCH) -> str | None:
    proc = _git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=remote)
    return proc.stdout.strip() if proc.returncode == 0 else None


def file_at(remote, ref, path) -> str:
    return subprocess.run(["git", "show", f"{ref}:{path}"], cwd=remote,
                          capture_output=True, check=True).stdout.decode("utf-8")


@pytest.fixture()
def world(conn, fresh_db, forge, tmp_path, monkeypatch):
    """The bmd2 project opted in, its outline and record recorded at the head."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, decisions_path,"
        " protected_paths) VALUES (%s, %s, %s, %s, 'DECISIONS.md',"
        " ARRAY['DECISIONS.md']) RETURNING id",
        (SLUG, OWNER, REPO, BRANCH)).fetchone()[0]
    conn.commit()
    record_head(conn, project_id, forge.head, SEED, tmp_path, monkeypatch)
    deps = SimpleNamespace(root=tmp_path / "checkouts", forge_url=str(forge.root),
                           git_user="tomsquad-bot", git_token="bot-token",
                           forge=FakeForgejo())
    planner = as_role(fresh_db, "tomsquad_planner")
    builder = as_role(fresh_db, "tomsquad_builder")
    try:
        yield SimpleNamespace(project=project_id, deps=deps, planner=planner,
                              builder=builder, forge=forge, dsn=fresh_db)
    finally:
        planner.close()
        builder.close()


def record_head(conn, project_id, head, files, tmp_path, monkeypatch):
    """What the builder records at a default-branch head: outline and record."""
    outline_refresh._attempted.clear()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: head)
    monkeypatch.setattr(outline_refresh, "export",
                        lambda project, commit, work: write_tree(Path(work) / "tree",
                                                                 files))
    project = SimpleNamespace(id=project_id, slug=SLUG, owner=OWNER, repo=REPO,
                              default_branch=BRANCH)
    outline_refresh.refresh(conn, project, tmp_path / "outline")
    outline_refresh._attempted.clear()


def propose(world, entry=KOSTENSTELLE, session=SESSION) -> int:
    return decision_proposals.propose(world.planner, project=SLUG, session=session,
                                      **entry)


def proposal(world, proposal_id) -> dict:
    return decision_proposals.get(world.builder, proposal_id)


# --- filing: the Planner's side --------------------------------------------------


def test_a_valid_proposal_is_one_pending_row_checked_against_the_recorded_head(world):
    proposal_id = propose(world)

    row = proposal(world, proposal_id)
    assert row["state"] == "pending"
    assert (row["path"], row["commit_sha"], row["link"]) == (
        "DECISIONS.md", world.forge.head, "docs/GLOSSAR.md")
    assert row["entry"] == decision_proposals.render("DECISIONS.md", **KOSTENSTELLE)[0]
    assert row["session"] == SESSION


def test_a_link_to_a_file_the_head_does_not_hold_is_refused_at_filing(world):
    """Beleg: wave 2's E10 links `beispiele2`, which only the human's commit added."""
    with pytest.raises(decision_proposals.ProposalRefused) as refused:
        propose(world, E10)

    assert f"`beispiele2` names no file at commit {world.forge.head[:12]}" in str(
        refused.value)
    missing = {**KOSTENSTELLE, "link": "docs/KOSTENSTELLEN.md"}
    with pytest.raises(decision_proposals.ProposalRefused, match="KOSTENSTELLEN"):
        propose(world, missing)
    assert world.planner.execute("SELECT count(*) FROM decision_proposals"
                                 ).fetchone()[0] == 0


def test_an_id_the_record_already_holds_is_refused(world):
    taken = {**KOSTENSTELLE, "title": "E3 — Die Begriffe stehen im Glossar"}

    with pytest.raises(decision_proposals.ProposalRefused, match="already holds an entry E3"):
        propose(world, taken)


def test_a_project_that_keeps_no_record_or_was_not_read_yet_is_refused(world, conn):
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES ('plain', 'x', 'y')")
    conn.execute("INSERT INTO projects (slug, owner, repo, decisions_path)"
                 " VALUES ('fresh', 'x', 'z', 'DECISIONS.md')")
    conn.commit()

    with pytest.raises(decision_proposals.ProposalRefused, match="keeps no Decision Record"):
        decision_proposals.propose(world.planner, project="plain", session=SESSION,
                                   **KOSTENSTELLE)
    with pytest.raises(decision_proposals.ProposalRefused, match="has not read"):
        decision_proposals.propose(world.planner, project="fresh", session=SESSION,
                                   **KOSTENSTELLE)
    with pytest.raises(decision_proposals.ProposalRefused, match="unknown project"):
        decision_proposals.propose(world.planner, project="nope", session=SESSION,
                                   **KOSTENSTELLE)


def test_the_session_cap_counts_every_filed_proposal(world):
    for number in range(decision_proposals.PROPOSALS_PER_SESSION):
        propose(world, {**KOSTENSTELLE, "title": f"E{20 + number} — Begriff {number}"})

    with pytest.raises(decision_proposals.ProposalRefused, match="cap is"):
        propose(world, {**KOSTENSTELLE, "title": "E30 — one more"})
    propose(world, {**KOSTENSTELLE, "title": "E31 — another session"},
            session="another")


# --- answering: the builder's side -----------------------------------------------


def test_a_valid_proposal_becomes_a_branch_and_a_pull_request_by_the_bot(world):
    proposal_id = propose(world)

    assert decision_proposals.answer_proposals(world.builder, world.deps) == 1

    row = proposal(world, proposal_id)
    branch = f"decisions/proposal-{proposal_id}"
    assert (row["state"], row["branch"], row["base_commit"]) == (
        "opened", branch, world.forge.head)
    (pull,) = world.deps.forge.created
    assert (pull["base"]["ref"], pull["head"]["ref"]) == (BRANCH, branch)
    assert (row["pr_number"], row["pr_url"]) == (pull["number"], pull["html_url"])
    assert pull["title"] == f"Decision Record: {KOSTENSTELLE['title']}"
    assert "Merge this pull request in the forge to accept" in pull["body"]
    assert "untrusted model text" in pull["body"]

    # The branch changes the record and nothing else: the entry is appended.
    remote = world.forge.remote
    changed = _git("diff", "--name-only", world.forge.head, branch, cwd=remote)
    assert changed.stdout.split() == ["DECISIONS.md"]
    assert file_at(remote, branch, "DECISIONS.md") == decision_proposals.appended(
        RECORD, row["entry"])
    assert file_at(remote, branch, "docs/GLOSSAR.md") == GLOSSARY
    # Nothing is merged: the default branch is where the seed left it, and the
    # fake forge has no merge to call.
    assert head_of(remote) == world.forge.head
    assert not hasattr(world.deps.forge, "merge_pull")


def test_a_project_without_tests_gets_its_record_entry_this_way(world):
    """The bmd seed has no test file: a `protected` Task could not run there."""
    assert not any(name.startswith("tests/") or "test_" in name for name in SEED)
    proposal_id = propose(world)

    decision_proposals.answer_proposals(world.builder, world.deps)

    row = proposal(world, proposal_id)
    assert row["state"] == "opened", row["refused"]
    merged = decisions.read(write_tree(world.deps.root / "after", {
        **SEED, "DECISIONS.md": file_at(world.forge.remote, row["branch"],
                                        "DECISIONS.md")}))
    assert merged["entries"][-1]["id"] == "E9"
    assert merged["broken"] == []


def test_the_builder_checks_the_links_again_against_the_tree_it_changes(
        world, conn, tmp_path, monkeypatch):
    """A truncated outline cannot prove a path absent; the builder's tree can."""
    conn.execute("UPDATE project_outlines SET body = jsonb_set(body, '{truncated}',"
                 " 'true') WHERE project_id = %s", (world.project,))
    conn.commit()
    proposal_id = propose(world, {**KOSTENSTELLE, "link": "docs/KOSTENSTELLEN.md"})

    decision_proposals.answer_proposals(world.builder, world.deps)

    row = proposal(world, proposal_id)
    assert row["state"] == "refused"
    assert "`docs/KOSTENSTELLEN.md` names no file at commit" in row["refused"]
    assert world.deps.forge.created == []
    assert head_of(world.forge.remote, f"decisions/proposal-{proposal_id}") is None


def test_an_opened_proposal_and_a_refused_one_are_each_one_event(world, events):
    propose(world)
    decision_proposals.answer_proposals(world.builder, world.deps)

    kinds = [kind for component, kind, _fields in events if component == "decisions"]
    assert "decisions.proposed" in kinds and "decisions.proposal_opened" in kinds


# --- the tool, and nothing outside it ----------------------------------------------


def call(world, name, args, profile="planner"):
    return board_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": args}},
                            lambda: world.planner, profile)


def test_the_planners_tool_files_it_and_names_the_pull_request(world):
    stop = threading.Event()

    def builder():
        connection = as_role(world.dsn, "tomsquad_builder")
        try:
            while not stop.is_set():
                if decision_proposals.answer_proposals(connection, world.deps):
                    return
                stop.wait(0.05)
        finally:
            connection.close()

    thread = threading.Thread(target=builder, daemon=True)
    thread.start()
    try:
        answer = call(world, "propose_decision", {"project": SLUG, **KOSTENSTELLE})
    finally:
        stop.set()
        thread.join(timeout=30)

    text = answer["result"]["content"][0]["text"]
    assert not answer["result"]["isError"], text
    assert "pull request #1" in text and "decisions/proposal-1" in text
    assert "The human merges it in the forge" in text


def test_the_tool_refuses_a_missing_link_and_files_nothing(world):
    answer = call(world, "propose_decision", {"project": SLUG, **E10})

    assert answer["result"]["isError"]
    assert "`beispiele2` names no file" in answer["result"]["content"][0]["text"]
    assert world.planner.execute("SELECT count(*) FROM decision_proposals"
                                 ).fetchone()[0] == 0


def test_an_unanswered_proposal_is_filed_and_said_to_wait(world, monkeypatch):
    monkeypatch.setattr(decision_proposals, "WAIT_S", 0.0)

    answer = call(world, "propose_decision", {"project": SLUG, **KOSTENSTELLE})

    text = answer["result"]["content"][0]["text"]
    assert not answer["result"]["isError"] and "is filed" in text


def test_the_planner_cannot_enter_an_entry_outside_its_tool(world):
    """Its role files a request and nothing else; the client's door has no tool."""
    proposal_id = propose(world)
    planner = world.planner
    forbidden = [
        ("INSERT INTO decision_proposals (project_id, path, commit_sha, title, body,"
         " link, entry, state, branch, pr_number) VALUES (%s, 'DECISIONS.md', 'x',"
         " 't', 'b', 'l', 'e', 'opened', 'b', 1)", (world.project,)),
        ("UPDATE decision_proposals SET state = 'opened', branch = 'b',"
         " pr_number = 1 WHERE id = %s", (proposal_id,)),
        ("DELETE FROM decision_proposals WHERE id = %s", (proposal_id,)),
        ("INSERT INTO decision_records (project_id, commit_sha, path, status)"
         " VALUES (%s, 'x', 'DECISIONS.md', 'valid')", (world.project,)),
        ("UPDATE projects SET decisions_path = NULL WHERE id = %s", (world.project,)),
    ]
    for statement, params in forbidden:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            planner.execute(statement, params)
        planner.rollback()
        planner.execute("SET ROLE tomsquad_planner")
        planner.commit()

    # The builder answers and may not file one itself.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        world.builder.execute(
            "INSERT INTO decision_proposals (project_id, path, commit_sha, title,"
            " body, link, entry) VALUES (%s, 'DECISIONS.md', 'x', 't', 'b', 'l',"
            " 'e')", (world.project,))
    world.builder.rollback()

    # The External Client's door does not hold the tool at all.
    assert "propose_decision" in planner_tools.tool_names("planner")
    assert "propose_decision" not in planner_tools.tool_names("client")
    refused = call(world, "propose_decision", {"project": SLUG, **KOSTENSTELLE},
                   profile="client")
    assert "error" in refused or refused["result"]["isError"]
    # And no Worker may change the file: it is a Protected Path for every one.
    assert "DECISIONS.md" in projects.protected_paths(
        {"protected_paths": [], "decisions": {"enabled": True, "path": "DECISIONS.md"}})


def test_the_planners_system_message_names_the_tool():
    from agentctl.tph import prompt as tph_prompt

    assert "`propose_decision`" in tph_prompt.DECISIONS_NOTE


# --- a Task's pull request names the record its Workers got ----------------------


def test_a_tasks_pull_request_names_the_path_and_hash_of_the_record(tmp_path):
    tree = write_tree(tmp_path / "tree", {**SEED, "docs/GLOSSAR.md": ""})
    record = decisions.read(tree)
    facts = SimpleNamespace(decisions=record, base="c" * 40)

    section = carry._decisions_pull_section(facts)

    assert "Decision Record given to every Worker of this Task" in section
    assert f"`DECISIONS.md` at base commit {'c' * 40}, sha256 `{record['sha256']}`" in section
    assert "8 entries" in section


def test_a_pull_request_says_when_the_record_was_absent_and_adds_nothing_without_one():
    absent = decisions.read(Path("/nonexistent"))

    assert "the commit holds no such file" in carry._decisions_pull_section(
        SimpleNamespace(decisions=absent, base="d" * 40))
    assert carry._decisions_pull_section(SimpleNamespace(decisions=None, base="e")) == ""


def test_a_broken_link_is_named_in_the_pull_request_too(tmp_path):
    files = {name: text for name, text in SEED.items() if name != "docs/BAUNOTIZEN.md"}
    record = decisions.read(write_tree(tmp_path / "tree", files))

    section = carry._decisions_pull_section(SimpleNamespace(decisions=record, base="f"))

    assert "links that name no file: `docs/BAUNOTIZEN.md`" in section


def test_the_stored_record_is_what_the_planner_checks_against(world, conn):
    stored = decision_store.latest(conn, world.project)

    assert stored["commit"] == world.forge.head
    assert [entry["id"] for entry in stored["record"]["entries"]] == [
        f"E{n}" for n in range(1, 9)]
    assert json.loads(json.dumps(stored["record"]["broken"])) == []
