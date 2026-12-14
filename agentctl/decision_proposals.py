"""agentctl/decision_proposals.py — the Planner proposes an entry, the human merges it.

An entry got into a project's Decision Record only by the human's own commit or
by a ``protected`` Task, and a ``protected`` Task needs a green suite on its
base commit — so a project without tests took every entry by hand. In the bmd
comparison of 2026-12-13 the Planner wrote its proposed entries out in the
conversation and the human committed them himself (``glossar_push.sh``).

A proposal is a **row the builder answers**, the pattern of the Planner's reads
(:mod:`agentctl.planner_requests`):

- the **Planner** files one entry — a heading, its text and the path it links —
  through its ``propose_decision`` tool (:func:`propose`). Everything that can be
  judged from the Queue is judged before a row exists: the project keeps a
  record and the builder has read it, the entry is one well-formed entry, its id
  is not taken, the record stays under its size limit, and **every path the
  entry links names a file** in the Project Outline of the commit the record
  was read at. A link to a file that does not exist is refused at filing.
- the **builder** claims the pending rows (:func:`answer_proposals`), clones the
  default branch with the Bot Account's credential, checks the links once more
  against the tree it is about to change, appends the entry to the record on a
  branch of its own, pushes it and opens a pull request with the Bot Account.

**No Worker, no model and no merge.** The entry's text is the Planner's, the
file is changed by a fixed function, and the pull request is the only way the
entry reaches the default branch: the human accepts it by merging in the forge
and declines it by closing the pull request. Branch protection refuses the
bot's merges, and nothing here asks for one.

**The proposal changes the record and nothing else.** It does not edit a file
an entry links — a glossary, a contract, the architecture model — because those
files have no entry format a fixed function could append to (the run's glossary
change replaced two table rows and added two), and the record is the one file
no Worker may touch: a linked file that is not a Protected Path is an ordinary
Task's to change, and one that is protected is the human's. One door for one
file keeps what the human reviews in the pull request exactly one entry.

The role is the lock: the Planner may insert the request columns and read its
rows back; the builder may read every row and update the answer columns only;
neither may delete one (migration ``0063_decision_proposals.sql``).
"""

from __future__ import annotations

import posixpath
import shutil
import tempfile
import time
from pathlib import Path

from . import debuglog, decision_store, decisions
from .workspace import Checkout

#: The Decision Record's own component (decision_store.COMPONENT): one record,
#: one stream of events, whether it was read or proposed.
COMPONENT = "decisions"

#: The most proposals one Planner session may file. A refused filing does not
#: count — nothing was filed — but every row does, whatever came of it.
PROPOSALS_PER_SESSION = 5

#: The longest heading and the longest text one entry may carry. The record is
#: an index: detail belongs in the file the entry links.
TITLE_LIMIT = 200
TEXT_LIMIT = 4000

#: How long the Planner's tool waits for the builder to open the pull request.
#: A proposal nobody answered in that time stays ``pending`` and is answered on
#: the builder's next pass: the filing is not lost.
WAIT_S = 60.0
POLL_S = 0.05

PENDING = "pending"
OPENED = "opened"
REFUSED = "refused"

#: Where a proposal's branch lives. One branch per proposal, never the default
#: branch and never a Task's.
BRANCH = "decisions/proposal-{id}"


class ProposalRefused(ValueError):
    """The entry may not be filed: one line naming every reason."""


# ---------------------------------------------------------------------------
# The entry: pure functions
# ---------------------------------------------------------------------------


def _clean_link(link: str) -> tuple[str | None, str | None]:
    """The repository path ``link`` names, or the reason it names none."""
    raw = str(link or "").strip()
    if not raw:
        return None, "`link` is required: the path in the repository the decision lives at"
    if any(character.isspace() for character in raw):
        return None, f"`link` may not hold whitespace: {raw!r}"
    if raw.startswith("/") or "://" in raw or raw.startswith("#"):
        return None, f"`link` must be a path relative to the repository root: {raw!r}"
    path = posixpath.normpath(raw)
    if path in (".", "..") or path.startswith("../"):
        return None, f"`link` must name a path inside the repository: {raw!r}"
    if path == ".git" or path.startswith(".git/"):
        return None, f"`link` may not name `.git`: {raw!r}"
    return path, None


def _relative(path: str, record_path: str) -> str:
    """``path`` as a Markdown link in the record resolves it."""
    directory = posixpath.dirname(record_path)
    return posixpath.relpath(path, directory) if directory else path


def render(record_path: str, title, text, link) -> tuple[str, dict]:
    """The entry the builder appends, and what it says about itself.

    Answers ``(entry, facts)`` where ``facts`` is ``{"id", "title", "links",
    "problems"}``: ``links`` are every repository path the entry links,
    resolved as :func:`agentctl.decisions.entries` resolves them, and
    ``problems`` every reason the entry may not be filed. The entry is a
    level-two heading, the text, and — unless the text already links it — one
    line linking ``link``.
    """
    problems: list[str] = []
    heading = " ".join(str(title or "").split())
    body = str(text or "").strip("\n").rstrip()
    if not heading:
        problems.append("`title` is required: the entry's heading")
    elif "\n" in str(title).strip():
        problems.append("`title` is one line")
    elif heading.startswith("#"):
        problems.append("`title` is the heading's text, without `#`")
    if len(heading) > TITLE_LIMIT:
        problems.append(f"`title` holds {len(heading)} characters, at most {TITLE_LIMIT}")
    if not body.strip():
        problems.append("`text` is required: what is decided")
    if len(body) > TEXT_LIMIT:
        problems.append(f"`text` holds {len(body)} characters, at most {TEXT_LIMIT}:"
                        " the record is an index, detail belongs in the file it links")
    path, refused = _clean_link(link)
    if refused:
        problems.append(refused)

    lines = [f"## {heading}", "", body]
    found = decisions.entries("\n".join(lines) + "\n", record_path)
    linked = found[-1]["links"] if found else []
    if path is not None and path not in linked:
        lines += ["", f"[{path}]({_relative(path, record_path)})"]
    entry = "\n".join(lines) + "\n"

    found = decisions.entries(entry, record_path)
    if heading and body.strip() and (len(found) != 1 or found[0]["title"] == ""):
        problems.append("`text` may not hold a `##` heading or text above it:"
                        " one proposal is one entry")
    if path is not None and found and path not in found[-1]["links"]:
        problems.append("the link to `link` does not survive in the entry —"
                        " is a code fence in `text` left open?")
    known = found[0] if len(found) == 1 else {"id": None, "title": heading, "links": []}
    return entry, {"id": known["id"], "title": known["title"],
                   "links": list(known["links"]), "problems": problems}


def appended(text: str, entry: str) -> str:
    """The record's text with ``entry`` added at its end, one blank line apart."""
    before = (text or "").rstrip("\n")
    return (before + "\n\n" if before else "") + entry.rstrip("\n") + "\n"


def _in_outline(files, link: str) -> bool:
    """Whether the outline's files hold ``link`` as a file or a directory."""
    prefix = link.rstrip("/") + "/"
    return any(name == link or name.startswith(prefix) for name in files)


def _taken(record: dict, entry_id) -> bool:
    return bool(entry_id) and any(item.get("id") == entry_id
                                  for item in record.get("entries") or ())


# ---------------------------------------------------------------------------
# The Planner's side
# ---------------------------------------------------------------------------


def propose(conn, *, project, title, text, link, session) -> int:
    """File one entry as the Planner; the row's id.

    Every refusal happens **before** a row exists, and names every reason at
    once — the Planner rewrites the entry in one go rather than one reason per
    call. ``session`` is the Planner session the call came from; the MCP door
    holds none, and its proposals share one nameless bucket for the cap.
    """
    row = conn.execute("SELECT id FROM projects WHERE slug = %s",
                       (project,)).fetchone()
    conn.commit()
    if row is None:
        raise ProposalRefused(f"unknown project {project!r}")
    project_id = row[0]

    opt_in = decision_store.config(conn, project_id)
    if opt_in is None:
        raise ProposalRefused(
            f"{project!r} keeps no Decision Record: its project file opts in"
            " under `decisions:`, and only the human changes the project file")
    record_path = opt_in["path"]

    used = _proposals_used(conn, session)
    if used >= PROPOSALS_PER_SESSION:
        raise ProposalRefused(
            f"this Planner session has filed {used} proposals already, and the"
            f" cap is {PROPOSALS_PER_SESSION} per session")

    stored = decision_store.latest(conn, project_id)
    if stored is None or stored["record"]["path"] != record_path:
        raise ProposalRefused(
            f"the builder has not read `{record_path}` of {project!r} yet: it does"
            " for every new head of the default branch, and a proposal is checked"
            " against what it read")
    record = stored["record"]
    commit = str(stored["commit"])
    if record["status"] == decisions.INVALID:
        raise ProposalRefused(
            f"`{record_path}` could not be read at {commit[:12]}:"
            f" {record.get('error') or 'invalid'} — the human repairs it first")

    entry, facts = render(record_path, title, text, link)
    problems = list(facts["problems"])
    if _taken(record, facts["id"]):
        problems.append(f"the record already holds an entry {facts['id']}:"
                        " choose the next free id")
    size = len(appended(record.get("text") or "", entry).encode("utf-8"))
    if size > decisions.RECORD_LIMIT_BYTES:
        problems.append(f"the record would hold {size} bytes, at most"
                        f" {decisions.RECORD_LIMIT_BYTES}")
    if not problems:
        problems += _missing_links(conn, project_id, commit, facts["links"])
    if problems:
        raise ProposalRefused("; ".join(problems))

    path, _ = _clean_link(link)
    proposal_id = conn.execute(
        "INSERT INTO decision_proposals (project_id, session, path, commit_sha,"
        " title, body, link, entry) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
        " RETURNING id",
        (project_id, session, record_path, commit, " ".join(str(title).split()),
         str(text).strip("\n").rstrip(), path, entry)).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "decisions.proposed", project=project_id,
                  proposal=proposal_id, session=session, path=record_path,
                  commit=commit, entry_id=facts["id"], links=facts["links"])
    return proposal_id


def _missing_links(conn, project_id: int, commit: str, links) -> list[str]:
    """One reason per link the outline at ``commit`` does not hold.

    The outline of the record's own commit, or the latest one when that commit
    has none. An outline the renderer truncated cannot prove a path absent, so
    it refuses nothing: the builder checks every link again against the tree it
    is about to change, before any branch exists.
    """
    row = conn.execute(
        "SELECT commit_sha, body FROM project_outlines WHERE project_id = %s"
        " ORDER BY (commit_sha = %s) DESC, id DESC LIMIT 1",
        (project_id, commit)).fetchone()
    conn.commit()
    if row is None:
        return ["there is no Project Outline yet to check the links against"]
    outline_commit, body = row
    body = body or {}
    if body.get("truncated"):
        return []
    files = [item.get("path") for item in body.get("files") or ()]
    return [f"`{link}` names no file at commit {str(outline_commit)[:12]}"
            for link in links if not _in_outline(files, link)]


def _proposals_used(conn, session) -> int:
    if session is None:
        row = conn.execute("SELECT count(*) FROM decision_proposals"
                           " WHERE session IS NULL").fetchone()
    else:
        row = conn.execute("SELECT count(*) FROM decision_proposals"
                           " WHERE session = %s", (str(session),)).fetchone()
    conn.commit()
    return int(row[0])


def get(conn, proposal_id) -> dict | None:
    """One proposal row as a dict of its columns, or ``None``."""
    cursor = conn.execute("SELECT * FROM decision_proposals WHERE id = %s",
                          (proposal_id,))
    row = cursor.fetchone()
    conn.commit()
    if row is None:
        return None
    return dict(zip([column.name for column in cursor.description], row))


def wait(conn, proposal_id, timeout_s=WAIT_S) -> dict:
    """Poll one proposal until the builder answers it, or ``timeout_s`` ends.

    The row is returned as it stands: a row still ``pending`` stays queued, and
    the builder answers it on its next pass.
    """
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        row = get(conn, proposal_id)
        if row is None:
            raise ProposalRefused(f"no proposal {proposal_id}")
        if row["state"] != PENDING or time.monotonic() >= deadline:
            return row
        time.sleep(POLL_S)


# ---------------------------------------------------------------------------
# The builder's side
# ---------------------------------------------------------------------------


# The reads' own claim idiom: the row is locked for this transaction with
# ``FOR UPDATE SKIP LOCKED``, so two builder loops never take the same row.
_CLAIM = (
    "UPDATE decision_proposals SET state = 'pending'"
    " WHERE id = (SELECT id FROM decision_proposals WHERE state = 'pending'"
    "             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
    " RETURNING id, project_id, session, path, title, link, entry")

_OPENED = (
    "UPDATE decision_proposals SET state = 'opened', branch = %s, base_commit = %s,"
    " pr_number = %s, pr_url = %s, answered_at = now()"
    " WHERE id = %s AND state = 'pending'")

_REFUSED = (
    "UPDATE decision_proposals SET state = 'refused', refused = %s,"
    " answered_at = now() WHERE id = %s AND state = 'pending'")


class _Refusal(Exception):
    """The builder will not open this proposal: the reason, for the row."""


def answer_proposals(conn, deps) -> int:
    """Open a pull request for every pending proposal; how many it answered.

    ``deps`` is the builder's own (``carry.Deps``): the Bot Account's Git
    identity and forge client, the internal forge URL and the checkout root.
    Each proposal is cloned into a temporary directory of its own under that
    root and removed whatever happens. A proposal the builder will not or cannot
    open is recorded as refused with its reason — the Planner and the panel see
    it — and is one ``decisions.proposal_refused`` event.
    """
    answered = 0
    while True:
        claim = conn.execute(_CLAIM).fetchone()
        if claim is None:
            conn.commit()
            return answered
        proposal_id, project_id, session, record_path, title, link, entry = claim
        try:
            opened = _open(conn, deps, proposal_id, project_id, record_path,
                           title, link, entry)
        except Exception as error:
            conn.rollback()
            reason = (str(error) if isinstance(error, _Refusal) else
                      f"the builder could not open it: {type(error).__name__}:"
                      f" {' '.join(str(error).split())}")
            if conn.execute(_REFUSED, (reason, proposal_id)).rowcount != 1:
                conn.rollback()
                continue
            conn.commit()
            answered += 1
            debuglog.emit(COMPONENT, "decisions.proposal_refused",
                          project=project_id, proposal=proposal_id,
                          session=session, refused=reason)
            continue
        branch, base, number, url = opened
        if conn.execute(_OPENED, (branch, base, number, url,
                                  proposal_id)).rowcount != 1:
            conn.rollback()
            continue
        conn.commit()
        answered += 1
        debuglog.emit(COMPONENT, "decisions.proposal_opened", project=project_id,
                      proposal=proposal_id, session=session, branch=branch,
                      base=base, pull=number, url=url)


def _project(conn, project_id: int) -> dict:
    row = conn.execute(
        "SELECT owner, repo, default_branch, decisions_path FROM projects"
        " WHERE id = %s", (project_id,)).fetchone()
    if row is None:
        raise _Refusal(f"project {project_id} is gone")
    return {"owner": row[0], "repo": row[1], "default_branch": row[2],
            "decisions_path": row[3]}


def _open(conn, deps, proposal_id, project_id, record_path, title, link, entry):
    """Append, push and open one proposal; ``(branch, base, number, url)``."""
    project = _project(conn, project_id)
    if project["decisions_path"] != record_path:
        raise _Refusal(f"the project keeps its record at"
                       f" `{project['decisions_path']}` now, not `{record_path}`")
    branch = BRANCH.format(id=proposal_id)
    root = Path(deps.root)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"decision-{proposal_id}-", dir=str(root)))
    try:
        checkout = Checkout.create(
            work / "repo",
            clone_url=(f"{str(deps.forge_url).rstrip('/')}"
                       f"/{project['owner']}/{project['repo']}.git"),
            username=deps.git_user, token=deps.git_token,
            default_branch=project["default_branch"], branch=branch,
            correlation={"project": project_id})
        base = checkout.head()
        tree = Path(checkout.path)
        record = decisions.read(tree, record_path)
        if record["status"] == decisions.INVALID:
            raise _Refusal(f"`{record_path}` could not be read at {base[:12]}:"
                           f" {record['error']}")
        found = decisions.entries(entry, record_path)
        entry_id = found[0]["id"] if found else None
        if _taken(record, entry_id):
            raise _Refusal(f"the record at {base[:12]} already holds an entry"
                           f" {entry_id}")
        missing = [path for path in decisions.links(found)
                   if path.startswith(".git") or not (tree / path).exists()]
        if missing:
            raise _Refusal("; ".join(f"`{path}` names no file at commit {base[:12]}"
                                     for path in missing))
        text = appended(record["text"] if record["status"] == decisions.VALID
                        else "", entry)
        if len(text.encode("utf-8")) > decisions.RECORD_LIMIT_BYTES:
            raise _Refusal(f"the record would exceed"
                           f" {decisions.RECORD_LIMIT_BYTES} bytes")
        target = tree / record_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        checkout.commit(f"Decision Record: {title}\n\nProposed by the Planner"
                        f" (proposal {proposal_id}); the human merges it or"
                        f" closes it.")
        checkout.push()
        body = _pull_body(proposal_id, record_path, base, entry, found)
        found_pull = deps.forge.find_open_pull(project["owner"], project["repo"], branch)
        if found_pull is not None:
            pull = deps.forge.edit_pull(project["owner"], project["repo"],
                                        found_pull["number"],
                                        title=f"Decision Record: {title}", body=body)
        else:
            pull = deps.forge.create_pull(
                project["owner"], project["repo"], base=project["default_branch"],
                head=branch, title=f"Decision Record: {title}", body=body)
        return branch, base, pull["number"], pull.get("html_url")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _pull_body(proposal_id, record_path, base, entry, found) -> str:
    """The pull request's body: what it adds, what was checked, who decides."""
    links = decisions.links(found)
    checked = ", ".join(f"`{path}`" for path in links) or "(none)"
    return (
        f"# A Decision Record entry, proposed by the Planner\n\n"
        f"Proposal {proposal_id} appends one entry to `{record_path}`, on base"
        f" commit {base}. It changes no other file.\n\n"
        f"Links checked against that commit, each names a file: {checked}.\n\n"
        f"The entry — untrusted model text:\n\n````markdown\n{entry.rstrip()}\n````\n\n"
        f"No Worker and no model made this change: the builder appended the"
        f" entry with the Bot Account. Merge this pull request in the forge to"
        f" accept the entry, or close it to decline it; nothing in tommy's squad"
        f" merges it.\n")
