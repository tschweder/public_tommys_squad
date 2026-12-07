"""agentctl/setting_proposals.py — a Settings Proposal: an agent asks, the human decides.

A project's settings live in its project file and
no model writes that file. What an agent may do is **propose**: one project,
one key, a value and a reason, filed as one row of ``setting_proposals``
through the Planner's own function. The row is inert — nothing resolves a
setting, a claim, a gate or a retry from it — and it stays ``pending`` until a
human decides in the panel.

An approval is the write. :func:`approve` records the decision through the
function only the panel's role may execute and then changes the file with
``projects.update_project_file`` — the one function the settings control also
uses, validated by the loader ``bootstrap`` reads every project file with. The
two happen in one transaction's lifetime: a file the loader refuses rolls the
decision back, so a proposal is never ``approved`` over a file that did not
change.

A proposal is checked against the catalog when it is **filed** as well, so a
key the catalog does not declare — a sacred gate, the seal, a tool — never
reaches the review list. That check is a courtesy to the reviewer; the wall is
the approval's own validation, which no proposal bypasses.
"""

from __future__ import annotations

import psycopg
from psycopg.types.json import Jsonb

from . import debuglog, projects

COMPONENT = "settings.proposals"

STATES = ("pending", "approved", "rejected")
MAX_REASON_CHARS = 2000
#: The fields the Planner's tool accepts. Closed: there is no ``state``, so a
#: caller cannot name one.
FIELDS = ("project", "key", "value", "reason")

_COLUMNS = ("sp.id, p.slug, sp.key, sp.value, sp.reason, sp.state, sp.created_by,"
            " sp.planner_session, sp.created_at, sp.decided_by, sp.decided_at,"
            " sp.decision_reason")


class ProposalError(ValueError):
    """A Settings Proposal was refused — one line, never a traceback.

    ``status`` is what a route answers: 400 for a proposal or a decision that is
    wrong in itself, 404 for one that does not exist, 409 for one already
    decided or a file that changed.
    """

    def __init__(self, message: str, *, status: int = 400, problems=()):
        super().__init__(message)
        self.status = status
        self.problems = list(problems)


def validate(fields: dict) -> dict:
    """One proposal's fields, checked against the catalog, or every problem."""
    if not isinstance(fields, dict):
        raise ProposalError("a proposal is a mapping of project, key, value and reason")
    problems = []
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        problems.append(
            f"unknown field(s): {', '.join(unknown)} — a proposal names a project, a"
            f" key, a value and a reason, and it offers no state: the human decides")
    project = fields.get("project")
    if not isinstance(project, str) or not project.strip():
        problems.append("`project` must be the project's slug")
    key = fields.get("key")
    if not isinstance(key, str) or not key.strip():
        problems.append("`key` must be a setting's key")
    reason = fields.get("reason")
    reason = reason.strip() if isinstance(reason, str) else ""
    if not reason or len(reason) > MAX_REASON_CHARS:
        problems.append(f"`reason` must say why, in at most {MAX_REASON_CHARS} characters")
    value = fields.get("value")
    if isinstance(key, str) and key.strip():
        try:
            value = projects.check_change(key.strip(), value)
        except projects.ProjectFileError as refused:
            problems.extend(refused.problems or [str(refused)])
    if problems:
        raise ProposalError("; ".join(problems), problems=problems)
    return {"project": project.strip(), "key": key.strip(), "value": value,
            "reason": reason}


def propose(conn, fields: dict, *, actor: str, session: str | None = None) -> int:
    """File one pending proposal and return its id. Nothing else changes."""
    proposal = validate(fields)
    value = None if proposal["value"] is None else Jsonb(proposal["value"])
    try:
        filed = conn.execute(
            "SELECT tomsquad_propose_setting(%s, %s, %s, %s, %s, %s)",
            (proposal["project"], proposal["key"], value, proposal["reason"],
             actor, session)).fetchone()[0]
    except psycopg.errors.RaiseException as refused:
        conn.rollback()
        raise ProposalError(str(refused).splitlines()[0]) from None
    conn.commit()
    debuglog.emit(COMPONENT, "setting.proposed", proposal=filed,
                  project_slug=proposal["project"], key=proposal["key"], actor=actor)
    return filed


def _row(row, current=None) -> dict:
    (proposal_id, slug, key, value, reason, state, created_by, session,
     created_at, decided_by, decided_at, decision_reason) = row
    return {"id": proposal_id, "project": slug, "key": key, "value": value,
            "reason": reason, "state": state, "created_by": created_by,
            "planner_session": session, "created_at": created_at.isoformat(),
            "decided_by": decided_by,
            "decided_at": decided_at.isoformat() if decided_at else None,
            "decision_reason": decision_reason, "current": current}


def _current(slug, directory=None) -> dict:
    """Each setting's value in force for one project, by key; empty when unreadable."""
    try:
        described = projects.describe_project(
            projects.PROJECTS_DIR if directory is None else directory, slug)
    except projects.ProjectFileError:
        return {}
    return {row["key"]: row["value"] for row in described["settings"]}


def listing(conn, project=None, *, state="pending", limit=100, directory=None) -> list:
    """Proposals, newest first, each with the value its setting has today.

    ``current`` is what the reviewer compares the proposal with: the value the
    project runs under now, read from its file. A role's setting the project
    never named reads ``None`` — its profile's own value answers.
    """
    clauses, args = [], []
    if project:
        clauses.append("p.slug = %s")
        args.append(project)
    if state:
        clauses.append("sp.state = %s")
        args.append(state)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM setting_proposals sp JOIN projects p"
        f" ON p.id = sp.project_id{where} ORDER BY sp.id DESC LIMIT %s",
        (*args, max(1, min(int(limit), 200)))).fetchall()
    conn.commit()
    values: dict = {}
    found = []
    for row in rows:
        slug = row[1]
        if slug not in values:
            values[slug] = _current(slug, directory)
        found.append(_row(row, values[slug].get(row[2])))
    return found


def _pending(conn, proposal_id) -> dict:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM setting_proposals sp JOIN projects p"
        f" ON p.id = sp.project_id WHERE sp.id = %s", (proposal_id,)).fetchone()
    if row is None:
        conn.rollback()
        raise ProposalError(f"unknown settings proposal {proposal_id}", status=404)
    proposal = _row(row)
    if proposal["state"] != "pending":
        conn.rollback()
        raise ProposalError(
            f"settings proposal {proposal_id} is already {proposal['state']}",
            status=409)
    return proposal


def _decide(conn, proposal_id, decision, reason, actor) -> None:
    try:
        conn.execute("SELECT tomsquad_decide_setting(%s, %s, %s, %s)",
                     (proposal_id, decision, reason, actor))
    except psycopg.errors.RaiseException as refused:
        conn.rollback()
        raise ProposalError(str(refused).splitlines()[0], status=409) from None


def approve(conn, proposal_id, *, directory, actor: str) -> dict:
    """Approve one pending proposal: record the decision, then write the file.

    The decision is made first and committed last. If the file cannot take the
    change — it is gone, it changed into something the loader refuses, the value
    is no longer valid — the decision is rolled back and the proposal is still
    pending, with the file's own refusal as the answer.
    """
    proposal = _pending(conn, proposal_id)
    _decide(conn, proposal_id, "approved", None, actor)
    try:
        written = projects.update_project_file(
            directory, proposal["project"], {proposal["key"]: proposal["value"]})
    except projects.ProjectFileError as refused:
        conn.rollback()
        raise ProposalError(str(refused), status=refused.status,
                            problems=refused.problems) from None
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    debuglog.emit(COMPONENT, "setting.approved", proposal=proposal_id,
                  project_slug=proposal["project"], key=proposal["key"], actor=actor)
    return {"proposal": proposal_id, "project": proposal["project"],
            "changed": written["changed"], "revision": written["revision"]}


def reject(conn, proposal_id, *, reason: str, actor: str) -> dict:
    """Reject one pending proposal, with the reason the row keeps."""
    reason = reason.strip() if isinstance(reason, str) else ""
    if not reason:
        raise ProposalError("a rejection gives its reason")
    proposal = _pending(conn, proposal_id)
    _decide(conn, proposal_id, "rejected", reason[:MAX_REASON_CHARS], actor)
    conn.commit()
    debuglog.emit(COMPONENT, "setting.rejected", proposal=proposal_id,
                  project_slug=proposal["project"], key=proposal["key"], actor=actor)
    return {"proposal": proposal_id, "project": proposal["project"]}
