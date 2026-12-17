"""agentctl/outline_refresh.py — the builder keeps the outline current.

An outline is only useful if it describes the default branch **as it is**, and
the Planner holds no repository. The builder already keeps the
checkouts and the bot's Git identity, so it is the builder that notices a new
default-branch head and renders one Project Outline
(:mod:`agentctl.outline`) into ``project_outlines`` for it — from its own clean
export of that commit, never from a Task's checkout, never with a Task's epoch,
and never on a path that delays a claim.

Three steps, and only the first one runs on every pass:

1. **Is there a new head?** :func:`head_of` reads the default branch's head from
   Forgejo — one cheap API call — and the loop compares it with the latest
   stored outline's commit. A head already recorded renders nothing, and neither
   does a head already attempted and refused: **one attempt per head per
   process**, never a clone per pass. The bound is not cosmetic — the export
   clones the whole repository before it can refuse anything, so a repository it
   always refuses would otherwise be cloned again on every pass of a loop that
   runs for as long as the builder does.
2. **A clean export.** :func:`export` clones the default branch into a temporary
   directory of its own under the builder's checkout root and exports the
   recorded commit's blobs, so the outline is rendered from the repository
   itself. The clone refuses a symlink or a submodule, exactly as every other
   export does (:class:`agentctl.workspace.Checkout`).
3. **One insert-only row.** The rendered JSON and the text form's own size go
   into ``project_outlines`` as the builder's own insert (migration
   ``0024_project_outlines.sql``). Nothing is ever updated: a row belongs to the
   commit it was taken from. The temporary tree is removed whatever happens.

The same export serves two more readers of the default branch, each only when
its own row for the head is missing: the Decision Record of a project that
keeps one (:mod:`agentctl.decision_store`), and the Architecture Snapshot of a
project that opted into an Architecture Model — the row the Planner's
``architecture`` tool reads, recorded here so the Planner sees the model before
any Task of the project was claimed. That snapshot is taken exactly as a claim
takes one (``carry._record_snapshot``) and belongs to no Task.

A project that asked for a starter pull request (:mod:`agentctl.starter`) has
one more reading from the same export: whether the head holds the docs
directory and the model's workspace. Until it holds a section's files, that
section is neither snapshotted nor recorded — the project runs as one without
it — and the Task view reads the row to say that the starter pull request is
waiting.

A third reader is the queue's record of a project's Documentation Units
(``doc_units``, what the panel's Docs view reads), for a project with
documentation. That record follows the default branch: it is read from this
export of each new head, and from nothing else — never from a Task's branch,
so a pull request that is closed unmerged, and a failed Task, change no row,
and a Task's refreshed unit is recorded once its merge has moved the head.
Each unit's row carries its own text and front matter, and its status is
``stale`` where the front matter says so or where the stamp recomputed on the
head differs from the one it carries — a commit that changed covered files
without the unit is a reason too.

The Planner reads that row through ``project_outline`` in
:mod:`agentctl.planner_tools`; it reads rows only and gains no repository and no
Forgejo token. The refresh touches no Task, no branch
and no pull request, and a render that fails is one ``outline.failed`` event
carrying the error and nothing else.
"""

from __future__ import annotations

import shutil
import tempfile
import urllib.parse
from pathlib import Path

from psycopg.types.json import Jsonb

from . import (carry, config, debuglog, decision_store, decisions, outline,
               pdocs, starter, workspace)
from .forgejo import ForgejoClient

COMPONENT = "outline"

#: The default-branch head each project last had an outline attempted for, by
#: project id. A head is attempted **once per process**, and the reason is what
#: an attempt costs: :func:`export` clones the whole repository before it can
#: refuse anything, and the check that normally avoids that clone compares
#: against a *stored* row — which a render that failed never writes. Unbounded,
#: a repository whose export is always refused (a symlink or a submodule, which
#: every export refuses) is cloned again on every pass of the builder's loop for
#: as long as the process lives. Measured on the live deployment, that was about
#: 1 GB a minute for one project, and it filled the host's disk. A restart
#: forgets this, which is what keeps a transient forge failure recoverable; it
#: is deliberately not a database row, because a row would make a permanent
#: refusal permanent across restarts and no record asks for one.
_attempted: dict[int, str] = {}


def _settings() -> config.ForgejoSettings:
    """The bot's own forge settings, resolved the way the builder's are.

    ``FORGEJO_BOT_USER`` and the bot token file, exactly as
    ``builder._build_deps`` reads them: the builder never holds the
    admin's account, and the token is read once from the secrets volume and
    reaches a command only as an environment entry.
    """
    return config.ForgejoSettings(
        bot_user=config.optional("FORGEJO_BOT_USER", "tomsquad-bot"))


def _bot_token(settings: config.ForgejoSettings) -> str:
    return Path(settings.bot_token_path).read_text(encoding="utf-8").strip()


def head_of(project) -> str | None:
    """The default branch's head sha, read from the forge.

    One API read, so the loop can tell whether a new head needs a render without
    cloning the repository every pass. ``None`` when the forge names no commit
    for the branch — the caller records that as a failed refresh rather than
    guessing at a head.
    """
    client = ForgejoClient(_settings().internal_url, _bot_token(_settings()))
    branch = urllib.parse.quote(str(project.default_branch), safe="")
    answer = client.get(
        f"/repos/{project.owner}/{project.repo}/branches/{branch}")
    if not isinstance(answer, dict):
        return None
    commit = answer.get("commit")
    sha = commit.get("id") if isinstance(commit, dict) else None
    return str(sha) if sha else None


def export(project, commit, work) -> Path:
    """A clean export of ``commit`` under ``work``; returns the tree's path.

    The checkout is the Scheduler's own (``workspace.Checkout``): it clones the
    default branch with the bot's credential passed per command and exports the
    commit's blobs. ``work`` is the refresh's own temporary directory — never a
    Task's checkout — and the caller removes it once the outline is rendered.
    """
    settings = _settings()
    clone_url = (f"{settings.internal_url.rstrip('/')}"
                 f"/{project.owner}/{project.repo}.git")
    checkout = workspace.Checkout.create(
        Path(work) / "repo", clone_url=clone_url, username=settings.bot_user,
        token=_bot_token(settings), default_branch=project.default_branch,
        branch=f"outline/{str(commit)[:12]}",
        correlation={"project": project.id})
    return checkout.export_tree(Path(work) / "tree", ref=str(commit))


def _stored_commit(conn, project_id: int) -> str | None:
    """The commit of a project's latest stored outline, or ``None``."""
    row = conn.execute(
        "SELECT commit_sha FROM project_outlines WHERE project_id = %s"
        " ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    conn.commit()
    return row[0] if row else None


def _failed(project, commit, error) -> None:
    """One ``outline.failed`` and no row: the loop carries on to the next pass."""
    debuglog.emit(COMPONENT, "outline.failed", project=project.id,
                  slug=project.slug, commit=commit,
                  error=f"{type(error).__name__}: {error}")


def refresh(conn, project, checkout_root) -> int | None:
    """Render and store the outline for a new default-branch head.

    Returns the id of the row it inserted, or ``None`` when the head is already
    recorded, the forge names none, the head was already attempted and refused,
    or this render failed. The comparison against the latest stored commit is
    what makes it at most one row per head, and the remembered attempt is what
    makes it at most one **export** per head — so a pass that finds nothing new
    clones nothing, whether the last attempt succeeded or failed.
    """
    try:
        head = head_of(project)
    except Exception as error:
        _failed(project, None, error)
        return None

    if head is None:
        _failed(project, None,
                ValueError("the forge names no commit for the default branch"))
        return None
    # The Decision Record of an opted-in project is read from the same export,
    # in the same pass: the Planner is briefed from that row as it reads the
    # outline from this one, and neither may describe an older head.
    record_at = _record_due(conn, project, head)
    # The Architecture Model the same way: read at the head the Planner plans
    # against, so its `architecture` tool answers before the first claim.
    model_at = _architecture_due(conn, project, head)
    # The documentation of a project that keeps it, read at the same head.
    docs_at = _docs_due(conn, project, head)
    # A project that asked for a starter pull request: whether this head holds
    # its files is read from the same export, and a section whose files it
    # does not hold is neither snapshotted nor recorded.
    starter_at = _starter_due(conn, project, head)
    if starter_at is None:
        model_at, docs_at = _without_waiting(conn, project, head, model_at, docs_at)
    outline_due = head != _stored_commit(conn, project.id)
    if (not outline_due and record_at is None and model_at is None
            and docs_at is None and starter_at is None):
        return None

    # Checked after the stored-row test, so a head that did succeed is still
    # reported as already recorded rather than as already attempted. A head
    # that failed is remembered here and not exported again until it moves —
    # or until the project opts into a record or a model this head was never
    # read for.
    attempt = head
    if (record_at is not None or model_at is not None or docs_at is not None
            or starter_at is not None):
        attempt = (head, (record_at or {}).get("path"), (model_at or {}).get("path"),
                   (docs_at or {}).get("directory"), starter_at is not None)
    if _attempted.get(project.id) == attempt:
        return None
    _attempted[project.id] = attempt

    root = Path(checkout_root)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"outline-{project.id}-", dir=str(root)))
    row = None
    try:
        tree = export(project, head, work)
        if starter_at is not None:
            try:
                waiting = starter.read_head(conn, project, tree, head)
            except Exception as error:  # the outline is not held back by it
                try:
                    conn.rollback()
                except Exception:
                    pass
                _failed(project, head, error)
                waiting = {"docs": True, "architecture": True}
            model_at = None if waiting["architecture"] else model_at
            docs_at = None if waiting["docs"] else docs_at
        if outline_due:
            rendered = outline.render(tree, commit=head)
            text = outline.text(rendered)
            row = conn.execute(
                "INSERT INTO project_outlines (project_id, commit_sha, body, bytes)"
                " VALUES (%s, %s, %s, %s) RETURNING id",
                (project.id, head, Jsonb(rendered),
                 len(text.encode("utf-8")))).fetchone()
            conn.commit()
        if record_at is not None:
            decision_store.record(
                conn, project.id, head,
                decisions.read(tree, record_at["path"],
                               expected=record_at["expected"]))
        if model_at is not None:
            carry._record_snapshot(
                conn, project_id=project.id, task_id=None, epoch=None,
                commit_sha=head, tree=tree, config=model_at)
        if docs_at is not None:
            record_docs(conn, project.id, tree, docs_at["directory"], head)
    except Exception as error:
        try:
            conn.rollback()
        except Exception:  # a broken connection is not a second failure to raise
            pass
        _failed(project, head, error)
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if row is None:
        return None
    debuglog.emit(COMPONENT, "outline.rendered", project=project.id,
                  slug=project.slug, commit=head, row=row[0],
                  files=len(rendered.get("files") or ()),
                  bytes=len(text.encode("utf-8")))
    return row[0]


def _record_due(conn, project, head) -> dict | None:
    """The project's Decision Record opt-in when ``head`` has no row for it.

    ``None`` for a project that keeps no record and for a head whose record is
    already stored under the path the project names now. A failure to read the
    opt-in is one ``outline.failed`` and no record this pass: the outline is
    not held back by it.
    """
    try:
        opt_in = decision_store.config(conn, project.id)
        if opt_in is None:
            return None
        stored = decision_store.latest(conn, project.id)
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        _failed(project, head, error)
        return None
    if stored is not None and (stored["commit"], stored["record"]["path"]) == (
            head, opt_in["path"]):
        return None
    return opt_in


def _architecture_due(conn, project, head) -> dict | None:
    """The project's architecture opt-in when ``head`` has no snapshot yet.

    ``None`` for a project that has not opted in, and for a head any snapshot
    already describes — one this refresh recorded, or a claim's of a Task that
    started from that very commit: the Planner reads the latest row either way,
    and a second parse of the same commit would say the same. A failure to read
    the opt-in is one ``outline.failed`` and no snapshot this pass: the outline
    is not held back by it.
    """
    try:
        opt_in = carry._architecture_config(conn, project.id)
        if not opt_in.get("enabled") or not opt_in.get("path"):
            return None
        known = conn.execute(
            "SELECT 1 FROM architecture_snapshots WHERE project_id = %s"
            " AND commit_sha = %s LIMIT 1", (project.id, head)).fetchone()
        conn.commit()
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        _failed(project, head, error)
        return None
    return None if known else opt_in


def _starter_due(conn, project, head) -> dict | None:
    """The project's starter request when ``head`` has not been read for it yet.

    ``None`` for a project that never asked and for a head already read. A
    failure to read it is one ``outline.failed`` and no reading this pass.
    """
    try:
        return starter.due(conn, project, head)
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        _failed(project, head, error)
        return None


def _without_waiting(conn, project, head, model_at, docs_at) -> tuple:
    """``(model_at, docs_at)`` less each section ``head`` was read to lack.

    The starter's reading of this head, recorded by an earlier pass: a section
    whose files the head does not hold is not snapshotted or recorded, so a
    pass does not export the head again for it.
    """
    try:
        waiting = starter.read_at(conn, project, head)
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        _failed(project, head, error)
        return model_at, docs_at
    if waiting is None:
        return model_at, docs_at
    return (None if waiting["architecture"] else model_at,
            None if waiting["docs"] else docs_at)


def _docs_due(conn, project, head) -> dict | None:
    """The project's documentation opt-in when ``head`` has not been read for it.

    ``None`` for a project without documentation, and for a head some unit's
    row was already read from. A failure to read the opt-in is one
    ``outline.failed`` and no record this pass: the outline is not held back.
    """
    try:
        opt_in = carry._docs_config(conn, project.id)
        if not opt_in.get("enabled"):
            return None
        known = conn.execute(
            "SELECT 1 FROM doc_units WHERE project_id = %s AND read_commit = %s"
            " LIMIT 1", (project.id, head)).fetchone()
        conn.commit()
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        _failed(project, head, error)
        return None
    return None if known else opt_in


def record_docs(conn, project_id, tree, directory: str, commit: str) -> list:
    """Record every unit the default branch holds at ``commit``; their paths.

    ``tree`` is a clean export of that commit. Each row carries the unit's own
    text (:func:`agentctl.pdocs.recorded`), the stale-since Task its front
    matter names, the stamp it carries, the globs it covers, and a status that is ``stale`` where
    the front matter says so or where the stamp recomputed on the tree differs
    — so the Docs view says of each unit what is true of the default branch.
    A row of a unit the branch no longer holds is left as it was.
    """
    written = []
    for path, unit in sorted(pdocs.units(tree, directory).items()):
        record = pdocs.recorded(unit, path, commit)
        status = pdocs.STALE if pdocs.is_stale(tree, unit) else record["status"]
        # The front matter names a Task by its id; a row names it only where it
        # is a Task of this project the queue holds.
        since = record["stale_since"]
        if since is not None and conn.execute(
                "SELECT 1 FROM tasks WHERE id = %s AND project_id = %s",
                (since, project_id)).fetchone() is None:
            since = None
        conn.execute(
            "INSERT INTO doc_units (project_id, path, status, stale_since_task,"
            " stamp, title, body, links, truncated, read_commit, read_at, covers)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s)"
            " ON CONFLICT (project_id, path) DO UPDATE SET"
            " status = EXCLUDED.status,"
            " stale_since_task = EXCLUDED.stale_since_task,"
            " stamp = EXCLUDED.stamp, title = EXCLUDED.title,"
            " body = EXCLUDED.body, links = EXCLUDED.links,"
            " truncated = EXCLUDED.truncated,"
            " read_commit = EXCLUDED.read_commit, read_at = now(),"
            " covers = EXCLUDED.covers, updated_at = now()",
            (project_id, path, status, since, record["stamp"],
             record["title"], record["body"], Jsonb(record["links"]),
             record["truncated"], commit, list(unit.covers)))
        written.append(path)
    conn.commit()
    debuglog.emit(COMPONENT, "outline.docs_recorded", project=project_id,
                  commit=commit, units=written)
    return written
