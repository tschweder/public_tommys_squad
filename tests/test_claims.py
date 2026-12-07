"""tests/test_claims.py — a fact carries a resolvable source; a
judgement does not pretend to.

An Agent Message already carries ``claim_kind`` and ``source_ref`` (nullable
columns). This module gives them one meaning:

- ``claim_kind`` is one of **fact**, **judgement**, **proposal**; anything else
  is refused;
- a **fact** must carry a ``source_ref`` that **resolves** to one of the three
  things a resolvable pointer can name — a queue row, a file at a recorded
  commit, a blob that exists. A pointer that does not resolve refuses the fact,
  and the refusal names the pointer;
- an unresolvable pointer on a stored row renders as ``unverified`` and never
  as a fact;
- a **judgement** needs no source, and no verdict function in
  ``agentctl/gates.py`` reads a claim — so a judgement is never a gate input
  (a gate reads no model's claim about its own work);
- the Failure Report labels its Scheduler block apart from its model-written
  note, and the briefing that carries a previous report says which is which.

RED today: ``agentctl/claims.py`` does not exist, the template's blocks carry
no labels and the briefing carries no sentence.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import claims, queue  # noqa: E402

GATES = ROOT / "agentctl" / "gates.py"


# --- fixtures: a database row, a commit, a blob --------------------------------


def _project(conn, slug="c211") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo")).fetchone()[0]


def _task(conn, project_id, state="queued") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', %s) RETURNING id",
        (project_id, state)).fetchone()[0]
    conn.commit()
    return task_id


def _git(tree: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(tree), *args], check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A commit holding ``readme.md``, made by this test alone.

    A /tmp venv can find ``git`` outside the sandbox while ``git`` itself
    cannot run there; that is not this file's subject, so the tests say so
    rather than failing on it.
    """
    tree = tmp_path / "repo"
    tree.mkdir()
    try:
        _git(tree, "init", "-q")
    except (OSError, subprocess.SubprocessError) as error:
        pytest.skip(f"git cannot run here: {error}")
    _git(tree, "config", "user.email", "claims@example.invalid")
    _git(tree, "config", "user.name", "claims test")
    (tree / "readme.md").write_text("first\n", encoding="utf-8")
    _git(tree, "add", "readme.md")
    _git(tree, "commit", "-q", "-m", "first")
    return tree, _git(tree, "rev-parse", "HEAD")


@pytest.fixture
def blob_root(tmp_path, monkeypatch):
    """The debug root, as ``AGENTCTL_DEBUG_ROOT`` names it."""
    root = tmp_path / "debug"
    root.mkdir()
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(root))
    return root


def _blob(blob_root: Path, project=1, task=1, epoch=1, name="output-1") -> str:
    """A blob written where ``debuglog.exec_dir`` puts an execution's blobs."""
    directory = blob_root / f"p{project}" / f"t{task}-e{epoch}" / "blobs"
    directory.mkdir(parents=True)
    (directory / name).write_text("full output\n", encoding="utf-8")
    return f"blob:p{project}/t{task}-e{epoch}/blobs/{name}"


# --- claim_kind ----------------------------------------------------------------


def test_claim_kind_is_one_of_fact_judgement_proposal():
    assert claims.KINDS == ("fact", "judgement", "proposal")


@pytest.mark.parametrize("kind", ["fact", "judgement", "proposal"])
def test_a_known_claim_kind_classifies(kind, repo, conn, blob_root):
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    ref = f"queue:{task_id}" if kind == "fact" else None
    claim = claims.classify(kind, ref, conn=conn, repo=tree, debug_root=blob_root)
    assert claim.kind == kind
    assert claim.is_fact is (kind == "fact")


def test_no_claim_kind_at_all_is_refused_never_read_as_a_fact(conn, repo, blob_root):
    """``None`` is not in the closed set: a caller must say what it claims.

    ``None`` is what ``render`` reads as *unclassified* on a stored row, and it
    is never a classification — ``classify`` refuses it even with a pointer
    that resolves.
    """
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    with pytest.raises(claims.ClaimError):
        claims.classify(None, f"queue:{task_id}", conn=conn, repo=tree,
                        debug_root=blob_root)


@pytest.mark.parametrize("kind", ["opinion", "FACT", "", "facts", "guess", "fact "])
def test_an_unknown_claim_kind_is_refused(kind):
    with pytest.raises(claims.ClaimError) as caught:
        claims.classify(kind, None)
    assert repr(kind) in str(caught.value)


# --- a fact needs a resolvable source -----------------------------------------


def test_a_fact_with_no_source_ref_is_refused(conn, repo, blob_root):
    tree, sha = repo
    with pytest.raises(claims.ClaimError) as caught:
        claims.classify("fact", None, conn=conn, repo=tree, debug_root=blob_root)
    assert "source_ref" in str(caught.value)
    with pytest.raises(claims.ClaimError):
        claims.classify("fact", "", conn=conn, repo=tree, debug_root=blob_root)
    with pytest.raises(claims.ClaimError):
        claims.classify("fact", "   ", conn=conn, repo=tree, debug_root=blob_root)


def test_a_source_ref_that_names_a_queued_task_resolves(conn, repo, blob_root):
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    ref = f"queue:{task_id}"
    claim = claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
    assert claim.kind == "fact"
    assert claim.resolved is not None
    assert claim.resolved.kind == "queue"
    assert claim.resolved.target == task_id


def test_a_source_ref_that_names_a_workable_task_resolves(conn, repo, blob_root):
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    assert [row["id"] for row in queue.workable(conn, project)] == [task_id]
    claim = claims.classify("fact", f"queue:{task_id}", conn=conn, repo=tree,
                            debug_root=blob_root)
    assert claim.resolved.kind == "queue"


def test_a_source_ref_that_names_a_missing_row_does_not_resolve(conn, repo, blob_root):
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    missing = f"queue:{task_id + 999}"
    with pytest.raises(claims.ClaimError) as caught:
        claims.classify("fact", missing, conn=conn, repo=tree, debug_root=blob_root)
    assert missing in str(caught.value)


def test_a_source_ref_that_names_a_task_of_another_project_does_not_resolve(conn, repo, blob_root):
    tree, sha = repo
    first = _project(conn, "c211-a")
    second = _project(conn, "c211-b")
    theirs = _task(conn, second)
    ref = f"queue:{theirs}"
    with pytest.raises(claims.ClaimError) as caught:
        claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root,
                        project_id=first)
    assert ref in str(caught.value)


def test_a_source_ref_that_names_a_file_at_the_recorded_commit_resolves(repo, conn, blob_root):
    tree, sha = repo
    ref = f"git:{sha}:readme.md"
    claim = claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
    assert claim.kind == "fact"
    assert claim.resolved.kind == "git"
    assert claim.resolved.target == f"{sha}:readme.md"


def test_a_source_ref_that_names_a_file_not_at_that_commit_does_not_resolve(repo, conn, blob_root):
    tree, sha = repo
    (tree / "later.md").write_text("second\n", encoding="utf-8")
    _git(tree, "add", "later.md")
    _git(tree, "commit", "-q", "-m", "second")
    head = _git(tree, "rev-parse", "HEAD")
    assert head != sha
    for ref in (f"git:{sha}:later.md",          # the file exists, not at that commit
                f"git:{sha}:missing.md",        # the file never existed
                f"git:{'f' * 40}:readme.md",    # no such commit
                f"git:{sha}"):                  # not a file pointer at all
        with pytest.raises(claims.ClaimError) as caught:
            claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
        assert ref in str(caught.value)


def test_a_source_ref_that_names_an_existing_blob_resolves(conn, repo, blob_root):
    tree, sha = repo
    ref = _blob(blob_root)
    claim = claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
    assert claim.kind == "fact"
    assert claim.resolved.kind == "blob"


def test_a_source_ref_that_names_an_absent_blob_does_not_resolve(conn, repo, blob_root):
    tree, sha = repo
    _blob(blob_root, name="output-1")
    ref = "blob:p1/t1-e1/blobs/output-2"
    with pytest.raises(claims.ClaimError) as caught:
        claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
    assert ref in str(caught.value)


def test_a_blob_pointer_cannot_climb_out_of_the_debug_root(conn, repo, blob_root):
    tree, sha = repo
    (blob_root.parent / "secret.txt").write_text("x", encoding="utf-8")
    for ref in ("blob:../../secret.txt", "blob:/etc/passwd", "blob:p1/../secret.txt"):
        with pytest.raises(claims.ClaimError) as caught:
            claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
        assert ref in str(caught.value)


def test_a_source_ref_of_an_unknown_form_does_not_resolve(conn, repo, blob_root):
    tree, sha = repo
    for ref in ("somewhere", "http://example.invalid/x", f"file:{sha}:readme.md"):
        with pytest.raises(claims.ClaimError) as caught:
            claims.classify("fact", ref, conn=conn, repo=tree, debug_root=blob_root)
        assert ref in str(caught.value)


def test_a_resolvable_pointer_on_a_judgement_is_kept_but_does_not_make_it_a_fact(repo, conn, blob_root):
    tree, sha = repo
    claim = claims.classify("judgement", f"git:{sha}:readme.md", conn=conn,
                            repo=tree, debug_root=blob_root)
    assert claim.kind == "judgement"
    assert not claim.is_fact


# --- a stored message renders `unverified` ------------------------------------


def _stored(row_id, claim_kind, source_ref):
    """A stored Agent Message row, as ``agent_messages.read_forward`` returns it."""
    return {"id": row_id, "kind": "note", "claim_kind": claim_kind,
            "source_ref": source_ref}


def test_an_unresolvable_pointer_on_a_stored_message_renders_unverified(conn, repo, blob_root):
    tree, sha = repo
    rendered = claims.render(_stored(1, "fact", f"git:{sha}:missing.md"),
                             conn=conn, repo=tree, debug_root=blob_root)
    assert rendered == claims.UNVERIFIED == "unverified"


def test_a_resolvable_pointer_on_a_stored_message_renders_fact(conn, repo, blob_root):
    tree, sha = repo
    assert claims.render(_stored(1, "fact", f"git:{sha}:readme.md"), conn=conn,
                         repo=tree, debug_root=blob_root) == "fact"


def test_a_stored_judgement_and_proposal_render_themselves(conn, repo, blob_root):
    tree, sha = repo
    for kind in ("judgement", "proposal"):
        assert claims.render(_stored(1, kind, None), conn=conn, repo=tree,
                             debug_root=blob_root) == kind


def test_a_stored_row_with_no_claim_kind_renders_unclassified_never_a_fact(conn, repo, blob_root):
    tree, sha = repo
    for ref in (None, f"git:{sha}:readme.md"):
        rendered = claims.render(_stored(1, None, ref), conn=conn, repo=tree,
                                 debug_root=blob_root)
        assert rendered == claims.UNCLASSIFIED == "unclassified"
        assert rendered != "fact"


def test_an_unknown_stored_claim_kind_renders_unverified(conn, repo, blob_root):
    tree, sha = repo
    assert claims.render(_stored(1, "opinion", None), conn=conn, repo=tree,
                         debug_root=blob_root) == claims.UNVERIFIED


def test_a_stored_fact_whose_pointer_names_no_existing_row_renders_unverified(conn, repo, blob_root):
    tree, sha = repo
    project = _project(conn)
    task_id = _task(conn, project)
    assert claims.render(_stored(1, "fact", f"queue:{task_id}"), conn=conn,
                         repo=tree, debug_root=blob_root) == "fact"
    conn.execute("DELETE FROM tasks WHERE id = %s", (task_id,))
    conn.commit()
    assert claims.render(_stored(1, "fact", f"queue:{task_id}"), conn=conn,
                         repo=tree, debug_root=blob_root) == "unverified"


def test_render_never_writes_to_the_database(conn, repo, blob_root):
    """Rendering is a read: the row it is given is unchanged afterwards."""
    tree, sha = repo
    project = _project(conn)
    owner = _task(conn, project)
    from agentctl import agent_messages
    message_id = agent_messages.append(
        conn, kind="note", owner_id=owner, body="x", source_kind="manual",
        source_sha="c" * 40, claim_kind="fact", source_ref=f"git:{sha}:missing.md")
    before = agent_messages.read_forward(conn, 0, 100)
    assert claims.render(before[0], conn=conn, repo=tree, debug_root=blob_root) == "unverified"
    assert agent_messages.read_forward(conn, 0, 100) == before


def test_render_never_raises_it_renders_unverified(conn, repo, blob_root):
    tree, sha = repo
    assert claims.render({"id": 1, "claim_kind": "fact", "source_ref": "garbage"},
                         conn=conn, repo=tree, debug_root=blob_root) == "unverified"


# --- no verdict reads a claim -------------------------------------------------


def _claim_references(node) -> list[str]:
    """Identifiers in ``node`` that name a claim, whatever the module alias."""
    found = []
    for child in ast.walk(node):
        name = None
        if isinstance(child, ast.Name):
            name = child.id
        elif isinstance(child, ast.Attribute):
            name = child.attr
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            for alias in child.names:
                if "claim" in alias.name.lower() or "agent_messages" in alias.name:
                    found.append(f"import {alias.name}")
                    continue
                if alias.asname:
                    name = alias.asname
        if name and _is_claim_name(name):
            found.append(f"{type(child).__name__}:{name}")
    return found


def _is_claim_name(name: str) -> bool:
    lowered = name.lower()
    return ("claim" in lowered or "agent_messages" in lowered
            or "source_ref" in lowered)
def test_no_verdict_function_in_gates_reads_a_claim():
    """AST, not a substring: a local alias would defeat a grep.

    Every verdict function is checked as its whole body — the function node,
    so a claim read inside a nested helper is caught too. The module is
    checked for claim imports and for any other function that reaches one.
    """
    source = GATES.read_text(encoding="utf-8")
    tree = ast.parse(source, filename="agentctl/gates.py")
    functions = {node.name: node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    module_level = [node for node in tree.body
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                             ast.ClassDef))]
    problems = []
    for statement in module_level:
        problems.extend(_claim_references(statement))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            problems.extend(_claim_references(node))
    assert problems == [], f"agentctl/gates.py reaches a claim: {problems}"
    assert functions, "the gate module has no verdict functions at all"


def test_the_verdict_checks_are_named_where_the_gate_record_puts_them():
    """The set this test guards is the module's own, read by AST."""
    tree = ast.parse(GATES.read_text(encoding="utf-8"), filename="agentctl/gates.py")
    defined = {node.name for node in tree.body
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for name in ("verdict_red", "verdict_green"):
        assert name in defined
    assert {"check_paths", "check_frozen", "check_parse", "check_report",
            "check_size"} <= defined
    # And a claim read would be caught: the detector sees one in a sample.
    sample = ast.parse("from agentctl import claims as c\nx = c.classify('fact', None)\n")
    assert _claim_references(sample), "the detector does not see a claim read"


def test_a_judgement_carries_no_gate_meaning():
    """A judgement is classified, never consulted: nothing in claims.py is a verdict."""
    source = (ROOT / "agentctl" / "claims.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="agentctl/claims.py")
    # The docstring may talk about gates; the code may not reach one.
    body = [node for node in tree.body if not isinstance(node, ast.Expr)
            or not isinstance(node.value, ast.Constant)]
    reached = []
    for node in body:
        for child in ast.walk(node):
            name = None
            if isinstance(child, ast.Name):
                name = child.id
            elif isinstance(child, ast.Attribute):
                name = child.attr
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                name = getattr(child, "module", None) or ""
                for alias in child.names:
                    if alias.name in ("gates", "agent_messages", "claims"):
                        reached.append(alias.name)
            if name and re.search(r"\b(gate|gates|verdict|check_)\w*",
                                  str(name), re.IGNORECASE):
                reached.append(str(name))
    assert reached == [], f"claims.py reaches a gate: {reached}"


# --- the component ------------------------------------------------------------


def test_the_module_declares_its_component_or_its_exemption():
    source = (ROOT / "agentctl" / "claims.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    declared = [node for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "COMPONENT"
                        for t in node.targets)]
    exempt = [line for line in source.splitlines()
              if line.startswith("# debug: exempt — ")]
    assert len(declared) + len(exempt) == 1


# --- the note is still screened ------------------------------


def test_the_scan_of_a_failure_report_covers_the_labels_and_the_note():
    """The report is scanned on the way in, and the note is inside it.

    The report's blocks are labelled and no field is added: the note still leaves
    the Worker through ``carry._failure_text`` and is still screened by
    ``textscan.scan`` there, whatever the briefing says
    around it.
    """
    from agentctl import carry, reports, textscan
    body = reports.failure_report({
        "task_id": 7, "task_title": "t", "gate": "frozen",
        "note": "a note with \u200b an invisible character",
    })
    hidden = "\u200b"
    assert hidden in body
    cleaned, flags = textscan.scan(body)
    assert hidden not in cleaned
    assert "a note with  an invisible character" in cleaned
    # And the sentence the briefing adds is plain text: it hides nothing.
    from agentctl import briefing
    assert textscan.scan(briefing.PREVIOUS_ATTEMPT_NOTE) == (
        briefing.PREVIOUS_ATTEMPT_NOTE, [])
    assert callable(carry._failure_text)
