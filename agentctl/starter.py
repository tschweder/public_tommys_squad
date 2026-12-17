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


def found(paths_under, docs: dict, architecture: dict) -> dict:
    """``{"docs": bool, "architecture": bool}``: does the tree hold each section's files?

    Whatever the switches say: ``paths_under(prefix)`` lists the files of the
    tree at or under ``prefix``. The model is there when its workspace is. The
    documentation is there when its directory holds any file but the model's
    workspace — and, when that workspace sits in a directory of its own
    strictly below the docs directory (the default), any file outside that
    directory: the model alone is not documentation.
    """
    directory = str(docs.get("directory") or "docs").rstrip("/")
    model = str(architecture.get("path") or "").strip("/")
    model_dir = model.rsplit("/", 1)[0] + "/" if "/" in model else ""
    # The model's directory is set apart only when it lies below the docs
    # directory; when it is the docs directory itself, only the file is.
    below = model_dir.startswith(directory + "/") and model_dir != directory + "/"
    docs_files = [path for path in paths_under(directory)
                  if path != model and not (below and path.startswith(model_dir))]
    return {"docs": bool(docs_files),
            "architecture": bool(model) and model in paths_under(model)}


def present(paths_under, docs: dict, architecture: dict) -> dict:
    """:func:`found`, where a section that is switched off awaits nothing (``True``)."""
    there = found(paths_under, docs, architecture)
    return {"docs": not docs.get("enabled") or there["docs"],
            "architecture": (not architecture.get("enabled")
                             or not architecture.get("path") or there["architecture"])}


def tree_paths(tree):
    """``paths_under`` over an exported tree on disk."""
    root = Path(tree)

    def paths_under(prefix: str) -> list:
        target = root / prefix
        if target.is_file():
            return [prefix]
        if not target.is_dir():
            return []
        return sorted(path.relative_to(root).as_posix()
                      for path in target.rglob("*") if path.is_file())
    return paths_under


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


def at_claim(conn, project_id, paths_under, docs: dict, architecture: dict,
             correlation: dict | None = None) -> dict:
    """``{"docs": bool, "architecture": bool}``: what this Task waits for.

    ``True`` for a section the project keeps whose starter pull request asked
    for its file and whose file the Task's starting commit does not hold: the
    Task runs as one of a project without that section. A project that never
    asked answers ``False`` for both without reading the tree, so it is byte
    for byte what it was. ``paths_under`` lists the starting commit's files.
    """
    nothing = {"docs": False, "architecture": False}
    if not docs.get("enabled") and not architecture.get("enabled"):
        return nothing
    if record(conn, project_id) is None:
        return nothing
    there = present(paths_under, docs, architecture)
    waiting = {section: not here for section, here in there.items()}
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

    ``None`` when the project never asked or ``head`` was not read yet. The
    row holds whether the files are there; the switches are applied as they
    are now, so a section switched on after the head was read waits at once.
    """
    row = record(conn, project.id)
    if row is None or row["read_commit"] != head:
        return None
    docs, architecture = sections(conn, project.id)
    return _waiting(row, docs, architecture)


def _waiting(row: dict, docs: dict, architecture: dict) -> dict:
    """What a read row says the project waits for, under the switches given."""
    return {"docs": bool(docs.get("enabled")) and row.get("docs_present") is False,
            "architecture": (bool(architecture.get("enabled"))
                             and row.get("model_present") is False)}


def read_head(conn, project, tree, head) -> dict:
    """Record whether the default branch's ``head`` holds the starter's files.

    ``tree`` is the builder's clean export of ``head`` — the one the outline is
    rendered from. What is stored is whether each file is there, whatever the
    switches say; returns what the project waits for at that head, as
    :func:`at_claim` answers it.
    """
    docs, architecture = sections(conn, project.id)
    there = found(tree_paths(tree), docs, architecture)
    conn.execute(
        "UPDATE starter_pulls SET read_commit = %s, docs_present = %s,"
        " model_present = %s, read_at = now() WHERE project_id = %s",
        (head, there["docs"], there["architecture"], project.id))
    conn.commit()
    _emit("starter.read", project=project.id, commit=head,
          docs_present=there["docs"], model_present=there["architecture"])
    return _waiting({"docs_present": there["docs"],
                     "model_present": there["architecture"]}, docs, architecture)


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
    if row is None or row["state"] not in (PENDING, OPENED, CLOSED):
        return None
    if row["state"] != PENDING and row.get("read_commit") is not None \
            and row.get("docs_present") and row.get("model_present"):
        return None  # the files are on the default branch: nothing to watch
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
        there = present(tree_paths(tree), docs, architecture)
        added = []
        for path, text in files(docs, architecture).items():
            section = "architecture" if path == architecture.get("path") else "docs"
            if there[section]:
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
        title = _title(added, architecture)
        checkout.commit(
            f"{title}\n\nOpened by tommy's squad when the project was created; the"
            f" owner merges it or closes it.")
        checkout.push()
        body = pull_body(added, docs, architecture)
        pull = deps.forge.find_open_pull(project.owner, project.repo, BRANCH)
        if pull is not None:
            pull = deps.forge.edit_pull(project.owner, project.repo, pull["number"],
                                        title=title, body=body)
        else:
            pull = deps.forge.create_pull(project.owner, project.repo,
                                          base=project.default_branch, head=BRANCH,
                                          title=title, body=body)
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
        first = (str(error).strip().splitlines() or [""])[0]
        reason = f"{type(error).__name__}: {' '.join(first.split())}"[:300]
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
    """Read the pull request's own state; a close without a merge is recorded.

    A merge needs no record: the files on the default branch say it, and once
    the builder has read them there nothing is watched any more. A pull request
    closed unmerged leaves the project without the sections it adds; one the
    owner opens again is recorded as open again.
    """
    try:
        pull = deps.forge.get_pull(project.owner, project.repo, row["pr_number"])
    except Exception as error:
        _emit("starter.watch_failed", project=project.id, pull=row["pr_number"],
              error=f"{type(error).__name__}: {error}")
        return None
    if not isinstance(pull, dict) or pull.get("merged"):
        return None
    state = pull.get("state")
    if row["state"] == OPENED and state == "closed":
        conn.execute(
            "UPDATE starter_pulls SET state = 'closed', answered_at = now()"
            " WHERE project_id = %s AND state = 'opened'", (project.id,))
        conn.commit()
        _emit("starter.closed", project=project.id, pull=row["pr_number"])
        return CLOSED
    if row["state"] == CLOSED and state == "open":
        conn.execute(
            "UPDATE starter_pulls SET state = 'opened', answered_at = now()"
            " WHERE project_id = %s AND state = 'closed'", (project.id,))
        conn.commit()
        _emit("starter.reopened", project=project.id, pull=row["pr_number"])
        return OPENED
    return None


def _named(added, architecture: dict) -> str:
    model = architecture.get("path")
    parts = []
    if any(path != model for path in added):
        parts.append("the documentation directory")
    if model in added:
        parts.append("an empty Architecture Model")
    return " and ".join(parts)


def _title(added, architecture: dict) -> str:
    return f"Starter: {_named(added, architecture)}"


def pull_body(added, docs: dict, architecture: dict) -> str:
    """The pull request's body: what it adds, what merging it changes, who decides."""
    listed = "\n".join(f"- `{path}`" for path in added)
    without = _without(any(path != architecture.get("path") for path in added),
                       architecture.get("path") in added)
    return (
        "# The starter pull request of this project\n\n"
        "This project was created with documentation and an Architecture Model"
        " switched on. This pull request adds the files the default branch does"
        " not hold yet:\n\n"
        f"{listed}\n\n"
        f"Until it is merged, Tasks of this project run {without}. Once it is"
        " merged, the next Task runs with them.\n\n"
        "No Worker and no model made this change: the builder wrote fixed text"
        " with the Bot Account. Merge this pull request in the forge to keep"
        " what it adds. If you close it instead, the project stays without it;"
        " switch documentation and the Architecture Model off in the project's"
        " settings to say so, or commit the files yourself later. Nothing in"
        " tommy's squad merges it.\n")


def _without(docs: bool, model: bool) -> str:
    """What a Task runs without, for the sections it waits for."""
    parts = []
    if model:
        parts.append("without the Architecture Model (no Model Worker and no"
                     " architecture Finding)")
    if docs:
        parts.append("without documentation (no Docs Worker and no changelog"
                     " fragment)")
    return " and ".join(parts) or "as it does now"


# --- the Task view ------------------------------------------------------------------


def waits(row: dict | None, docs: dict, architecture: dict) -> dict:
    """``{"docs": bool, "architecture": bool}`` as the last head read says.

    What the panel and the Planner, which hold no tree, take a project to wait
    for: nothing when it never asked or keeps neither section; per section, a
    file the last default-branch head read did not hold; and before any head
    was read, every section it keeps — unless the builder found the files
    there already when it came to open the pull request.
    """
    nothing = {"docs": False, "architecture": False}
    if row is None or not (docs.get("enabled") or architecture.get("enabled")):
        return nothing
    if row.get("read_commit") is not None:
        return _waiting(row, docs, architecture)
    if row.get("state") == PRESENT:
        return nothing
    return {"docs": bool(docs.get("enabled")),
            "architecture": bool(architecture.get("enabled"))}


def waiting_for(conn, project_id) -> dict:
    """:func:`waits` for the project the queue knows by ``project_id``."""
    docs, architecture = sections(conn, project_id)
    return waits(record(conn, project_id), docs, architecture)


def notice(row: dict | None, docs: dict, architecture: dict) -> dict | None:
    """What the Task view says about the starter pull request, or ``None``.

    ``None`` when the project never asked, keeps neither section, found the
    files already there when it came to open one, or when the last
    default-branch head the builder read holds the files of every section it
    keeps. Otherwise ``{"state", "pr_number", "pr_url", "title", "text"}``.
    """
    waiting = waits(row, docs, architecture)
    if not waiting["docs"] and not waiting["architecture"]:
        return None
    runs = _without(waiting["docs"], waiting["architecture"])
    state = row.get("state")
    number = row.get("pr_number")
    if state == PENDING:
        title = "The starter pull request is not opened yet"
        text = ("The builder opens it with the Bot Account once the repository"
                " gives the bot its access (the next bootstrap). Until it is"
                f" merged, this project's Tasks run {runs}.")
        if row.get("error"):
            text += f" The last try failed: {row['error']}"
    elif state == OPENED:
        title = f"The starter pull request #{number} is waiting"
        text = (f"Merge it in the forge. Until it is merged, this project's Tasks"
                f" run {runs}.")
    else:
        title = (f"The starter pull request #{number} was closed without being merged"
                 if state == CLOSED else
                 "The documentation directory or the Architecture Model is missing")
        text = (f"This project's Tasks run {runs} for as long as the files are not"
                " on the default branch. Add them with a commit of your own, or"
                " switch docs.enabled and architecture.enabled off in the"
                " project's settings.")
    return {"state": state, "pr_number": number, "pr_url": row.get("pr_url"),
            "title": title, "text": text}
