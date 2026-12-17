"""planner_panel/routes/projects.py — creating and archiving a project.

``config/projects/<slug>.yaml`` is the one source of truth for which projects
exist. The panel's two controls beside the project selector write that
file, and a create goes one step further so a person presses one button:

- ``POST /api/projects`` — validate the form's four keys through
  ``agentctl.projects`` (the same loader ``bootstrap`` reads every file with),
  write ``config/projects/<slug>.yaml`` atomically, then **learn** it:
  ``projects.sync_projects`` copies it into the queue's ``projects`` table and
  the project's Forgejo organisation and repository are created, so the
  builder's next scan (its rescan interval) starts the loop with no other
  press. The same connection asks for the project's starter pull request
  (``agentctl.starter``), which the builder opens. Both writes run as the owner,
  holding the owner's password for those
  statements and no longer — the panel role's own row write would be a widening
  of its grant. The bot's access, the labels and the branch protection
  are ``bootstrap``'s and follow at the next ``up``; the answer says so.
- ``DELETE /api/projects/<slug>`` — remove that one file. This **archives**
  the project: its Tasks, attempts and events stay in the queue, its Forgejo
  repository is never touched, and the answer names the two orders the human
  still gives — stop the project's loop, then run ``bootstrap``.

The only project row written here is the one ``sync_projects`` copies from a
file a person just created — the same function ``bootstrap`` calls, so the
queue can never learn a project the next ``up`` would refuse. Everything else
reads the queue, and only to say whether a loop is still running for the
project being removed. A template
(``_example.yaml``) is not a project and is never written or removed; a
deployment's folder holds none, so a create reads it from ``SHIPPED`` when
the folder it writes into has no template of its own. The
project file directory is ``ROOT/config/projects`` — a module attribute, as the
profile editor's is, so a test roots it at a temporary tree.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import psycopg.errors

from agentctl import bootstrap, config, debuglog, forgejo, starter
from agentctl import projects as project_files
from agentctl.projects import ProjectFileError

from ..app import Response

COMPONENT = "panel"

#: The repository root the panel runs from: ``root/config/projects`` is what
#: this module writes. The deployment mounts ``./config`` there read-write for exactly
#: this file, and nothing else under it.
ROOT = Path(__file__).resolve().parents[2]

#: Where the repository's own project files are mounted in a deployment — the
#: template a create reads. ``root/config/projects`` is the deployment's folder
#: there, mounted over the repository's, and it holds no template.
SHIPPED = Path(bootstrap.SHIPPED_PROJECTS_DIR)

#: How the answer ends: what happened, and the one thing still to come. The
#: builder rescans the projects table every ``RESCAN_INTERVAL`` seconds, so a
#: learned project's loop starts on its own and the answer says when.
AFTER_CREATE = (
    "Written, learned and queued — its repository is created, and the builder's"
    " next scan starts its loop (within about a minute). Run `bootstrap` (or the"
    " next `up`) to add the bot's access, the labels and the branch protection."
    " The builder then opens the project's starter pull request, which adds the"
    " documentation directory and an empty Architecture Model: merge it and both"
    " take effect. Until then the project's Tasks run without them.")
#: A create whose file was written and whose learning did not finish: the file
#: is what ``bootstrap`` reads, so it is kept and the answer says what is missing.
AFTER_CREATE_UNLEARNED = (
    "the project file was written, but the queue and the repository were not:"
    " {problem}. The file is kept — run `bootstrap` (or the next `up`) when"
    " that is fixed, and the project appears then. Its starter pull request was"
    " not asked for, and `bootstrap` does not ask for one: the file has"
    " documentation and the Architecture Model switched on, so commit the docs"
    " directory and the model's workspace yourself, or switch docs.enabled and"
    " architecture.enabled off in the project's settings. Until then every Task"
    " of the project reports the model missing.")
AFTER_DELETE = (
    "Removed. Stop the project's loop on the Builder view (Stop), then run"
    " `docker compose run --rm bootstrap`: that press takes the project off the"
    " board because its file is gone, and the next `up` does not recreate it."
    " Its Tasks, history and Forgejo repository are left as they are.")
#: A project whose loop is not stopped is not removed: the builder reads its
#: control row before every claim, so a loop left running
#: would go on claiming for a project no file names any more. The refusal says
#: where the order is given instead of deleting the file behind the loop.
LOOP_NOT_STOPPED = (
    "the builder loop for {slug!r} is {state} — stop it on the Builder view,"
    " then delete the project")


class PanelError(RuntimeError):
    """A create that wrote its file but could not finish learning it.

    ``status`` is what the route answers: 503 when this deployment cannot do the
    step at all (no owner password for the panel, no forge credentials), 502
    when the queue or the forge refused it.
    """

    def __init__(self, message: str, *, status: int = 502):
        super().__init__(message)
        self.status = status


def _root() -> Path:
    """The tree this module writes: ``<root>/config/projects``."""
    return Path(ROOT) / "config" / "projects"


def _refusal(message: str, status: int = 400, problems=None) -> Response:
    body = {"ok": False, "error": message}
    if problems:
        body["problems"] = list(problems)
    return Response.json(body, status)


def _body(request):
    """``(data, refusal)``: the JSON object a POST carries, or why it is refused."""
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _loop_state(deps, slug: str) -> str | None:
    """The project's control row, or None — and never a written row.

    A removed project keeps the control row ``bootstrap`` created, so a loop
    left running would go on claiming for it. This only reads that row to say
    so; a connection that is absent (a bare router, as in the tests) answers
    None and the answer carries the order without the state.
    """
    if deps is None or deps.db is None:
        return None
    try:
        with deps.db() as connection:
            row = connection.execute(
                "SELECT c.state FROM builder_control c"
                " JOIN projects p ON p.id = c.project_id WHERE p.slug = %s",
                (slug,)).fetchone()
    except (psycopg.errors.Error, KeyError, TypeError):
        return None
    return None if row is None else row[0]


def _create_handler(deps):
    def handle(request) -> Response:
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        try:
            written = project_files.create_project_file(
                _root(), data, shipped=Path(SHIPPED))
        except ProjectFileError as error:
            debuglog.emit(COMPONENT, "panel.project_refused",
                          slug=str(data.get("slug")), status=error.status,
                          reason=str(error))
            return _refusal(str(error), error.status, error.problems)
        slug = written["project"]["slug"]
        debuglog.emit(COMPONENT, "panel.project_created", slug=slug,
                      owner=written["project"]["owner"],
                      repo=written["project"]["repo"],
                      file=str(written["path"]))
        try:
            _learn(slug)
        except (PanelError, OSError, ValueError) as error:
            status = error.status if isinstance(error, PanelError) else 502
            debuglog.emit(COMPONENT, "panel.project_unlearned", slug=slug,
                          status=status, reason=str(error))
            # The file stays — it is what `bootstrap` reads — and the answer is
            # the route's own refusal, naming what is missing (a 404 here would
            # read as "the route is not built", which is a different defect).
            return Response.json({
                "ok": False,
                "error": "Not learned — " + AFTER_CREATE_UNLEARNED.format(problem=error),
                "project": written["project"],
                "file": _relative(written["path"]),
                "queued": False,
            }, status)
        return Response.json({
            "ok": True, "queued": True,
            "project": written["project"],
            "file": _relative(written["path"]),
            "next_step": AFTER_CREATE,
        }, 201)

    return handle


def _relative(path) -> str:
    """A written path, as the person reads it: ``config/projects/<slug>.yaml``."""
    try:
        return str(Path(path).relative_to(Path(ROOT))).replace("\\", "/")
    except ValueError:
        return str(path)


def _learn(slug: str) -> dict:
    """Copy one project file into the queue, and create its repository.

    Two statements and one HTTP call, each with the capability it needs and no
    longer:

    - ``sync_projects`` — the bootstrap's own function, writing the ``projects``
      row as the **owner**, because the panel role may not write that table.
      The owner's password is read here, used for this connection, and dropped.
    - ``ensure_repository`` — the bootstrap's own function for the half a new
      project needs first: its organisation and its repository. It takes the
      admin's basic auth, which this route does not have and never reads; the
      caller supplies the client, so a test supplies a fake.

    The file is the source of truth, so it is validated by ``load_project``
    before either write: a file the next ``up`` would refuse is never learned.

    What is handed to ``sync_projects`` is the **whole directory** — the same
    ``load_all`` the bootstrap reads — and never the one project just written.
    ``sync_projects`` retires the rows whose file is gone, so a
    sync that named one file would retire every other project on the board; the
    discovery is the only list a create may pass.
    """
    path = _root() / f"{slug}.yaml"
    project = project_files.load_project(path)
    owner_password = os.environ.get(project_files.OWNER_PASSWORD_ENV)
    if not owner_password:
        raise PanelError(
            f"{project_files.OWNER_PASSWORD_ENV} is not provisioned for the panel,"
            " so the queue cannot be told about this project", status=503)
    # Read on the owner's connection, immediately before the write, so the
    # discovery and the sync are one press over one view of the directory.
    try:
        with psycopg.connect(project_files.db_dsn("owner", password=owner_password)) as conn:
            project_files.sync_projects(conn, project_files.load_all(path.parent))
            # The starter pull request this new project's files need: asked
            # for here, on the owner's connection, and opened by the builder.
            starter.request_for(conn, project["slug"])
            conn.commit()
    except psycopg.errors.Error as error:
        raise PanelError(f"the queue refused the project: {error}") from None
    finally:
        # The password lived for this connection and is not kept past it.
        del owner_password
    forge = _forge()
    if forge is None:
        raise PanelError("this deployment has no Forgejo admin credentials, so the"
                         " repository was not created", status=503)
    try:
        created = bootstrap.ensure_repository(forge, project,
                                              config.require("FORGEJO_ADMIN_USER"))
    except (forgejo.ApiError, config.ConfigError, OSError) as error:
        raise PanelError(f"the forge refused the repository: {error}") from None
    debuglog.emit(COMPONENT, "panel.project_learned", slug=project["slug"],
                  repository=created)
    return {"project": project["slug"], "repository": created}


def _forge():  # noqa: D401
    """This deployment's Forgejo client, or None when it has no credentials.

    The admin's password is read here, for this create, and never stored: the
    panel has it only to create one repository a person just asked for.
    """
    # The admin's own settings, not `config.forgejo()`: that resolves the bot's
    # account too, which creating a repository does not need — and a panel that
    # refused for a missing bot name would be a create that fails for a field it
    # never uses.
    try:
        address = config.forgejo_address()
        user = config.require("FORGEJO_ADMIN_USER")
        password = config.require("FORGEJO_ADMIN_PASSWORD")
    except config.ConfigError:
        return None
    return forgejo.ForgejoClient(address, basic=(user, password))


def _delete_handler(deps):
    def handle(request) -> Response:
        slug = request.params["slug"]
        state = _loop_state(deps, slug)
        if state is not None and state != "stopped":
            debuglog.emit(COMPONENT, "panel.project_delete_refused",
                          slug=slug, status=409, reason="loop not stopped",
                          loop_state=state)
            return _refusal(LOOP_NOT_STOPPED.format(slug=slug, state=state), 409,
                            ["slug"])
        try:
            removed = project_files.delete_project_file(_root(), slug)
        except ProjectFileError as error:
            debuglog.emit(COMPONENT, "panel.project_delete_refused",
                          slug=slug, status=error.status, reason=str(error))
            return _refusal(str(error), error.status, error.problems)
        debuglog.emit(COMPONENT, "panel.project_deleted", slug=removed["slug"],
                      loop_state=state, file=str(removed["path"]))
        return Response.json({"ok": True, "slug": removed["slug"],
                              "loop_state": state, "next_step": AFTER_DELETE})

    return handle


def register(router, deps) -> None:
    """The two project controls. ``GET /api/projects`` stays the board's."""
    router.add("POST", "/api/projects", _create_handler(deps))
    router.add("DELETE", "/api/projects/<slug>", _delete_handler(deps))
