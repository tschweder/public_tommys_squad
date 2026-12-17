"""agentctl/starter.py — the starter pull request of a new project.

A project created from now on keeps documentation and an Architecture Model
(``projects.new_project_sections``), and both need their files in the project's
own repository: the docs directory, and one Structurizr workspace at the
model's path. Creating the project asks for **one starter pull request** that
adds them; the builder opens it with the Bot Account, and the owner merges it
or closes it. Nothing here merges, and no Worker and no model take part: the
two files are fixed text.

A request is a row of ``starter_pulls`` (migration ``0071_starter_pulls.sql``)
and follows the pattern of the Decision Record proposals:

- the **panel's create** inserts it, on the owner's connection that learns the
  new project (:func:`request`);
- the **builder** answers it once per pass of the project's loop
  (:func:`answer`): it clones the default branch, writes the files the branch
  does not hold yet, pushes a branch of its own and opens the pull request. A
  try that fails leaves the request pending with its reason and is tried
  again after :data:`RETRY_S` — a new project's repository gives the bot its
  access only at the next ``bootstrap``. An opened pull request is looked at
  every :data:`WATCH_S`: its own state, the one forge read that may decide
  (AGENTS.md §4), says whether the owner **closed it unmerged**.

**Whether it was merged is never a flag.** It is whether the files are on the
default branch, read where the Project Outline and the documentation record
are read: the builder's export of each new default-branch head records it in
the row (:func:`read_head`), and the Scheduler reads it again from each Task's
own starting commit (:func:`at_claim`). Until a section's files are there, a
project that asked for a starter pull request runs as one without that
section — no Architecture Snapshot, so no excerpt, no Model Worker and no
architecture Finding; no changelog fragment and no Docs Worker — and the Task
view says that the starter pull request is waiting (:func:`notice`). A pull
request closed unmerged leaves the project that way, and the Task view says
so and how to leave that state: the owner's own commit of the two files, or
switching the two sections off in the project's settings.

A project that never asked — every project created before this, and every
project file written by hand or by the benchmark — has no row, and nothing
here changes anything for it.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from . import debuglog
from .workspace import Checkout

COMPONENT = "starter"

#: The branch the starter pull request is opened from: one per project, never
#: the default branch and never a Task's.
BRANCH = "tomsquad/starter"
TITLE = "Starter: the documentation directory and an empty Architecture Model"

PENDING = "pending"
OPENED = "opened"
CLOSED = "closed"
PRESENT = "present"

#: How long a failed try to open the pull request waits before the next one,
#: and how often an open one's state is read, in seconds. Both are per process:
#: a restart tries again at once.
RETRY_S = 300.0
WATCH_S = 60.0

#: The empty Structurizr workspace the starter pull request adds at the model's
#: path. It passes the product's own pre-screen and parses to a model with no
#: element (``tests/test_starter.py`` holds both, the second against the pinned
#: service), so the first Task that adds a file runs the Model Worker on it.
WORKSPACE = """workspace "Architecture" {

    # The Architecture Model of this project, in Structurizr DSL.
    # Map each part of the code to an element, and give the element the
    # property "tomsquad.paths": the globs of the files it covers, separated by
    # commas, such as "src/shop/**, tests/shop/**". tommy's squad reads this file
    # and never changes what is in it. A Task whose new files no element covers
    # runs the Model Worker, which may only add to it, in that Task's pull request.

    model {
    }

    views {
    }

}
"""

#: The one file the starter pull request adds to the docs directory, so that
#: the directory exists. It has no front matter, so it is not a Documentation
#: Unit.
DOCS_README = """# Documentation

This directory holds the documentation tommy's squad keeps for this project.

- Each Documentation Unit is a Markdown file here whose front matter names the
  source paths it covers (`covers`). A Docs Task creates one, or a code Task
  that names it in its Specification.
- When a Task changes files a unit covers, the unit is refreshed or marked
  stale in that Task's own pull request.
- `changes/` holds one changelog fragment per Task, written by the Scheduler.

Nothing here is changed except in a pull request you merge.
"""


# --- the files --------------------------------------------------------------------


def docs_readme_path(docs: dict) -> str:
    return f"{str(docs.get('directory') or 'docs').rstrip('/')}/README.md"


def files(docs: dict, architecture: dict) -> dict:
    """``{path: text}`` the starter pull request adds, for the enabled sections."""
    wanted = {}
    if docs.get("enabled"):
        wanted[docs_readme_path(docs)] = DOCS_README
    if architecture.get("enabled") and architecture.get("path"):
        wanted[architecture["path"]] = WORKSPACE
    return wanted


def present(exists, docs: dict, architecture: dict) -> dict:
    """``{"docs": bool, "architecture": bool}``: is each section's file there?

    ``exists`` answers whether a path is in the tree (a file, or for the docs
    directory any directory). The docs section is there when its directory
    is — or, when the model's workspace lies inside that directory, when the
    starter's own file in it is — and the model when its workspace is. A section that is switched off awaits
    nothing and answers ``True``.
    """
    directory = str(docs.get("directory") or "docs").rstrip("/")
    model = str(architecture.get("path") or "")
    # The model's workspace sits in the docs directory by default, so that
    # directory alone says nothing while the model is inside it: then the
    # starter's own file in it is what counts.
    holds_model = bool(model) and model.startswith(directory + "/")
    docs_there = (bool(exists(docs_readme_path(docs))) or
                  (not holds_model and bool(exists(directory))))
    return {
        "docs": (not docs.get("enabled")) or docs_there,
        "architecture": (not architecture.get("enabled")
                         or not architecture.get("path")
                         or bool(exists(architecture["path"]))),
    }


def tree_exists(tree):
    """``exists`` over an exported tree on disk."""
    root = Path(tree)
    return lambda path: (root / path).exists()


# --- the queue --------------------------------------------------------------------

_COLUMNS = ("project_id", "state", "branch", "base_commit", "pr_number", "pr_url",
            "error", "read_commit", "docs_present", "model_present", "read_at",
            "requested_at", "answered_at")


def request(conn, project_id) -> None:
    """Ask for the starter pull request of a project just created.

    Run on the owner's connection that learns the project; a project that has
    one already keeps it. Plain statements and no read, so the caller commits.
    """
    conn.execute(
        "INSERT INTO starter_pulls (project_id) VALUES (%s)"
        " ON CONFLICT (project_id) DO NOTHING", (project_id,))


def request_for(conn, slug: str) -> None:
    """:func:`request` for the project the queue knows by ``slug``."""
    conn.execute(
        "INSERT INTO starter_pulls (project_id)"
        " SELECT id FROM projects WHERE slug = %s"
        " ON CONFLICT (project_id) DO NOTHING", (slug,))


def record(conn, project_id) -> dict | None:
    """The project's starter request, or ``None`` when it never asked."""
    row = conn.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM starter_pulls WHERE project_id = %s",
        (project_id,)).fetchone()
    conn.commit()
    return None if row is None else dict(zip(_COLUMNS, row))


def sections(conn, project_id) -> tuple:
    """``(docs, architecture)`` as the queue's copy of the project file holds them."""
    row = conn.execute(
        "SELECT docs_enabled, docs_dir, architecture_enabled, architecture_path"
        " FROM projects WHERE id = %s", (project_id,)).fetchone()
    conn.commit()
    if row is None:
        return {"enabled": False, "directory": "docs"}, {"enabled": False, "path": None}
    return ({"enabled": bool(row[0]), "directory": row[1] or "docs"},
            {"enabled": bool(row[2]), "path": row[3]})


def _emit(kind: str, **fields) -> None:
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass  # instrumentation never raises into its caller


# --- the Scheduler: what a Task runs without ------------------------------------------


def at_claim(conn, project_id, exists, docs: dict, architecture: dict,
             correlation: dict | None = None) -> dict:
    """``{"docs": bool, "architecture": bool}``: what this Task waits for.

    ``True`` for a section the project keeps whose starter pull request asked
    for its file and whose file the Task's starting commit does not hold: the
    Task runs as one of a project without that section. A project that never
    asked answers ``False`` for both without reading the tree, so it is byte
    for byte what it was. ``exists`` reads the starting commit.
    """
    nothing = {"docs": False, "architecture": False}
    if not docs.get("enabled") and not architecture.get("enabled"):
        return nothing
    if record(conn, project_id) is None:
        return nothing
    found = present(exists, docs, architecture)
    waiting = {section: not there for section, there in found.items()}
    if any(waiting.values()):
        _emit("starter.waiting", **{**(correlation or {}), "project": project_id,
                                     "docs": waiting["docs"],
                                     "architecture": waiting["architecture"]})
    return waiting


# --- the builder: reading each new head -------------------------------------------


def due(conn, project, head) -> dict | None:
    """The request, when ``head`` has not been read for it yet; else ``None``.

    A project that never asked, and a head already read, answer ``None``.
    """
    row = record(conn, project.id)
    if row is None or row["read_commit"] == head:
        return None
    return row


def read_at(conn, project, head) -> dict | None:
    """``{"docs": waiting, "architecture": waiting}`` as ``head`` was read, or ``None``.

    ``None`` when the project never asked or ``head`` was not read yet.
    """
    row = record(conn, project.id)
    if row is None or row["read_commit"] != head:
        return None
    return {"docs": row["docs_present"] is False,
            "architecture": row["model_present"] is False}


def read_head(conn, project, tree, head) -> dict:
    """Record whether the default branch's ``head`` holds the starter's files.

    ``tree`` is the builder's clean export of ``head`` — the one the outline is
    rendered from. Returns what the project waits for at that head, as
    :func:`at_claim` answers it.
    """
    docs, architecture = sections(conn, project.id)
    found = present(tree_exists(tree), docs, architecture)
    conn.execute(
        "UPDATE starter_pulls SET read_commit = %s, docs_present = %s,"
        " model_present = %s, read_at = now() WHERE project_id = %s",
        (head, found["docs"], found["architecture"], project.id))
    conn.commit()
    _emit("starter.read", project=project.id, commit=head,
          docs_present=found["docs"], model_present=found["architecture"])
    return {section: not there for section, there in found.items()}


# --- the builder: opening and watching the pull request -----------------------------

#: The monotonic time each project's request was last tried or looked at, by
#: project id. Per process: a restart tries again at once.
_last: dict[int, float] = {}


def answer(conn, deps, project, *, now=None) -> str | None:
    """Open the project's starter pull request, or read the state of the open one.

    Returns what it did (``opened``, ``present``, ``closed``, ``failed``) or
    ``None`` when there was nothing to do this pass. Never raises for a forge or
    git failure: that is the row's ``error`` and one ``starter.open_failed``.
    """
    clock = now if now is not None else time.monotonic()
    row = record(conn, project.id)
    if row is None or row["state"] not in (PENDING, OPENED):
        return None
    wait = RETRY_S if row["state"] == PENDING else WATCH_S
    last = _last.get(project.id)
    if last is not None and clock - last < wait:
        return None
    _last[project.id] = clock
    if row["state"] == PENDING:
        return _open(conn, deps, project, row)
    return _watch(conn, deps, project, row)


def _open(conn, deps, project, row) -> str | None:
    docs, architecture = sections(conn, project.id)
    if not files(docs, architecture):
        return None  # both switched off before it was opened: nothing to add
    root = Path(deps.root)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"starter-{project.id}-", dir=str(root)))
    try:
        checkout = Checkout.create(
            work / "repo",
            clone_url=(f"{str(deps.forge_url).rstrip('/')}"
                       f"/{project.owner}/{project.repo}.git"),
            username=deps.git_user, token=deps.git_token,
            default_branch=project.default_branch, branch=BRANCH,
            correlation={"project": project.id})
        base = checkout.head()
        tree = Path(checkout.path)
        found = present(tree_exists(tree), docs, architecture)
        added = []
        for path, text in files(docs, architecture).items():
            section = "architecture" if path == architecture.get("path") else "docs"
            if found[section]:
                continue
            target = tree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            added.append(path)
        if not added:
            conn.execute(
                "UPDATE starter_pulls SET state = 'present', base_commit = %s,"
                " error = NULL, answered_at = now() WHERE project_id = %s",
                (base, project.id))
            conn.commit()
            _emit("starter.present", project=project.id, base=base)
            return PRESENT
        checkout.commit(
            "Starter: the documentation directory and an empty Architecture Model"
            "\n\nOpened by tommy's squad when the project was created; the owner"
            " merges it or closes it.")
        checkout.push()
        body = pull_body(added, docs, architecture)
        pull = deps.forge.find_open_pull(project.owner, project.repo, BRANCH)
        if pull is not None:
            pull = deps.forge.edit_pull(project.owner, project.repo, pull["number"],
                                        title=TITLE, body=body)
        else:
            pull = deps.forge.create_pull(project.owner, project.repo,
                                          base=project.default_branch, head=BRANCH,
                                          title=TITLE, body=body)
        conn.execute(
            "UPDATE starter_pulls SET state = 'opened', branch = %s, base_commit = %s,"
            " pr_number = %s, pr_url = %s, error = NULL, answered_at = now()"
            " WHERE project_id = %s",
            (BRANCH, base, pull["number"], pull.get("html_url"), project.id))
        conn.commit()
        _emit("starter.opened", project=project.id, base=base, files=added,
              pull=pull["number"], url=pull.get("html_url"))
        return OPENED
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        reason = f"{type(error).__name__}: {' '.join(str(error).split())}"[:2000]
        try:
            conn.execute("UPDATE starter_pulls SET error = %s WHERE project_id = %s",
                         (reason, project.id))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        _emit("starter.open_failed", project=project.id, error=reason)
        return "failed"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _watch(conn, deps, project, row) -> str | None:
    """Read the open pull request's own state; a close without a merge is recorded.

    A merge needs no record: the files on the default branch say it. A pull
    request closed unmerged is final here — the project stays without the two
    sections until the owner commits the files or switches them off.
    """
    try:
        pull = deps.forge.get_pull(project.owner, project.repo, row["pr_number"])
    except Exception as error:
        _emit("starter.watch_failed", project=project.id, pull=row["pr_number"],
              error=f"{type(error).__name__}: {error}")
        return None
    if not isinstance(pull, dict) or pull.get("state") != "closed" or pull.get("merged"):
        return None
    conn.execute(
        "UPDATE starter_pulls SET state = 'closed', answered_at = now()"
        " WHERE project_id = %s AND state = 'opened'", (project.id,))
    conn.commit()
    _emit("starter.closed", project=project.id, pull=row["pr_number"])
    return CLOSED


def pull_body(added, docs: dict, architecture: dict) -> str:
    """The pull request's body: what it adds, what merging it changes, who decides."""
    listed = "\n".join(f"- `{path}`" for path in added)
    return (
        "# The starter pull request of this project\n\n"
        "This project was created with documentation and an Architecture Model"
        " switched on. This pull request adds the files they need:\n\n"
        f"{listed}\n\n"
        "Until it is merged, Tasks of this project run without documentation and"
        " without a model: no Docs Worker, no Model Worker, no changelog fragment"
        " and no architecture Finding. Once it is merged, the next Task runs with"
        " both.\n\n"
        "No Worker and no model made this change: the builder wrote two fixed"
        " files with the Bot Account. Merge this pull request in the forge to"
        " keep both. If you close it instead, the project stays without them;"
        " switch documentation and the Architecture Model off in the project's"
        " settings to say so, or commit the files yourself later. Nothing in"
        " tommy's squad merges it.\n")


# --- the Task view ------------------------------------------------------------------


def notice(row: dict | None, docs: dict, architecture: dict) -> dict | None:
    """What the Task view says about the starter pull request, or ``None``.

    ``None`` when the project never asked, keeps neither section, or the last
    default-branch head the builder read holds the files of every section it
    keeps. Otherwise ``{"state", "pr_number", "pr_url", "title", "text"}``.
    """
    if row is None or not (docs.get("enabled") or architecture.get("enabled")):
        return None
    if row.get("read_commit") is not None:
        waiting_docs = docs.get("enabled") and row.get("docs_present") is False
        waiting_model = architecture.get("enabled") and row.get("model_present") is False
        if not waiting_docs and not waiting_model:
            return None
    without = ("Until it is merged, this project's Tasks run without the Architecture"
               " Model and without documentation: no Model Worker, no Docs Worker,"
               " no changelog fragment and no architecture Finding.")
    state = row.get("state")
    number = row.get("pr_number")
    named = f"#{number}" if number is not None else ""
    if state == PENDING:
        title = "The starter pull request is not opened yet"
        text = ("The builder opens it with the Bot Account once the repository"
                 " gives the bot its access (the next `bootstrap`). " + without)
        if row.get("error"):
            text += f" The last try failed: {row['error']}"
    elif state == OPENED:
        title = f"The starter pull request {named} is waiting"
        text = ("It adds the documentation directory and an empty Architecture"
                " Model. Merge it in the forge. " + without)
    else:
        title = (f"The starter pull request {named} was closed without being merged"
                 if state == CLOSED else
                 "The documentation directory or the Architecture Model is missing")
        text = ("This project runs without the Architecture Model and without"
                " documentation for as long as their files are not on the default"
                " branch. Add them with a commit of your own, or switch"
                " `docs.enabled` and `architecture.enabled` off in the project's"
                " settings.")
    return {"state": state, "pr_number": number, "pr_url": row.get("pr_url"),
            "title": title, "text": text}
