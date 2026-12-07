"""bootstrap.py — one-shot bring-up of a fresh device.

Run as ``python3 -m agentctl.bootstrap`` from the ``bootstrap`` Compose
service on every ``up``. It is idempotent: applied migrations, enabled
roles, the bot account with its scoped token, each project's organisation
and repository with the bot as a writer, branch protection that lets only
the user push and merge the default branch with ``sorry/**`` protected, the
projection labels, and the project files copied into the queue.

It never creates a Task and never reads an issue. It prints one line and
emits one ``bootstrap.step`` event per step, and exits non-zero with a
message on failure — without ever printing a token or a password.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from psycopg import sql

from . import config, db, debuglog, forgejo, projects

COMPONENT = "bootstrap"

# The labels the projection uses (created, never read to decide anything).
PROJECTION_LABELS = (
    "state/parked",
    "state/queued",
    "state/building",
    "state/reviewing",
    "state/done",
    "state/failed",
    "state/cancelled",
)
LABEL_COLOR = "#cccccc"


class BootstrapError(RuntimeError):
    """One bootstrap step failed; the message names the step, never a secret."""


def _safe(message: str) -> str:
    """A failure message without the credential part of any URL in it."""
    return message.split("@")[0] + "@…" if "@" in message else message


def _step(step: str, detail: str, action) -> None:
    """Run one step, print one line and emit one bootstrap.step event."""
    try:
        action()
    except Exception as e:
        safe = _safe(str(e))
        debuglog.emit(COMPONENT, "bootstrap.step", step=step, ok=False, error=safe)
        raise BootstrapError(f"bootstrap: {step} failed: {safe}") from e
    debuglog.emit(COMPONENT, "bootstrap.step", step=step, ok=True)
    print(f"bootstrap: {step} — {detail}", flush=True)


def enable_roles(conn) -> None:
    """ALTER ROLE tomsquad_builder, tomsquad_panel, tomsquad_planner,
    tomsquad_client LOGIN PASSWORD from their *_DB_PASSWORD (one role
    per service). The client's role is the External Client's:
    NOLOGIN until this step, and it holds no authority this line grants it."""
    for role, variable in (("tomsquad_builder", "BUILDER_DB_PASSWORD"),
                           ("tomsquad_panel", "PANEL_DB_PASSWORD"),
                           ("tomsquad_planner", "PLANNER_DB_PASSWORD"),
                           ("tomsquad_client", "CLIENT_DB_PASSWORD")):
        # ALTER ROLE cannot take a bind parameter for the password; a
        # sql.Literal is escaped by psycopg when the statement is composed.
        conn.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(config.require(variable))))
    conn.commit()


def ensure_repository(admin: forgejo.ForgejoClient, project: dict,
                      admin_user: str) -> bool:
    """The forge side a new project needs first: its organisation, unless the
    owner is the admin user, and its repository.

    True when the repository exists afterwards. A project whose ``repo_origin``
    is ``imported`` is the exception: its repository is created by an operator
    step (``scripts/import_case.py``) that migrates an upstream copy, and a
    migration fails on a repository that is already there, so this leaves it
    alone until that import has run.

    This is the half the panel may reach: the panel carries the
    owner's password for one statement and never the admin's, so the bot, the
    labels and the branch protection follow in :func:`ensure_project`, at the
    next ``bootstrap``.
    """
    owner = project["owner"]
    if owner != admin_user:
        admin.ensure_org(owner)
    imported = project.get("repo_origin") == "imported"
    if imported and admin.repo(owner, project["repo"]) is None:
        _step("project", f"{owner}/{project['repo']}: the case's import creates this"
                         f" repository, so bootstrap leaves it alone", lambda: None)
        return False
    if not imported:
        admin.ensure_repo(owner, project["repo"],
                          default_branch=project["default_branch"],
                          is_org=owner != admin_user)
    return True


def ensure_project(admin: forgejo.ForgejoClient, project: dict, bot_user: str,
                   admin_user: str) -> None:
    """One project's whole forge side: the organisation and the repository
    (:func:`ensure_repository`), the bot as a writer, the labels, and the
    branch protection that lets only the user push and merge."""
    owner = project["owner"]
    if not ensure_repository(admin, project, admin_user):
        return
    admin.ensure_collaborator(owner, project["repo"], bot_user)
    for label in PROJECTION_LABELS:
        admin.ensure_label(owner, project["repo"], label, color=LABEL_COLOR)
    admin.ensure_branch_protection(owner, project["repo"], project["default_branch"],
                                   whitelist=[admin_user])


def token_path(secrets_dir) -> Path:
    """The bot token file inside ``secrets_dir`` (config's default layout)."""
    return Path(secrets_dir) / "forgejo-bot-token"


def _copy_projects(conn, discovered: list[dict]) -> None:
    """The one press that copies the files in **and** retires what they lost.

    The human removing a project is told to run ``bootstrap`` next,
    and this is the step that keeps that promise: a row whose file is gone is a
    cache entry with no source, so ``sync_projects`` retires it — the
    board, the builder and the Planner stop listing the project — while its
    Tasks, attempts and events stay readable. A person and the debug view are
    told which projects were retired and that it is one press that never
    touches the history.
    """
    retired = projects.sync_projects(conn, discovered)
    for slug in retired:
        debuglog.emit(COMPONENT, "bootstrap.project_retired", project=slug)
        print(f"bootstrap: retired {slug} — its project file is gone, so it is"
              " no longer on the board; its Tasks, attempts and events stay.",
              flush=True)


#: Where Compose mounts the project files the repository ships — the rigs the
#: product's own commands build in. ``/srv/config/projects``
#: is the deployment's own directory, mounted over the repository's, so the
#: shipped files are read from a path of their own.
SHIPPED_PROJECTS_DIR = "/srv/shipped/projects"


def install_rigs(shipped_dir, projects_dir) -> list[str]:
    """Copy each shipped rig the deployment does not have yet; answer their slugs.

    A deployment's projects live in the deployment, and the two
    rigs the product's own commands need — ``release-smoke`` for the release's
    smoke Task, ``proof`` for the end-to-end proof — are the only project files
    the repository ships. This is the step that puts them where every reader
    looks: a rig is copied **once**, byte for byte, when no file in
    ``projects_dir`` declares its slug. A file the deployment already has is
    never written over — that copy is where its consent and its settings
    live — and it is known by its slug, not its file name. A template
    (``_``-prefixed) is not a rig.

    A missing ``shipped_dir``, or one that is ``projects_dir`` itself, installs
    nothing: a tree run without the mount keeps its projects in one directory.
    """
    shipped, target = Path(shipped_dir), Path(projects_dir)
    if not shipped.is_dir():
        return []
    try:
        if target.exists() and shipped.resolve() == target.resolve():
            return []
    except OSError:
        return []
    installed: list[str] = []
    for source in sorted(shipped.glob("*.yaml")):
        if source.name.startswith("_"):
            continue
        slug = projects.load_project(source)["slug"]
        if projects.project_file(target, slug) is not None:
            continue
        target.mkdir(parents=True, exist_ok=True)
        destination = target / source.name
        if destination.exists():
            # The name is taken by a file that declares another slug (or that
            # the loader refuses): never write over a deployment's file.
            continue
        shutil.copyfile(source, destination)
        installed.append(slug)
        debuglog.emit(COMPONENT, "bootstrap.rig_installed", project=slug,
                      file=source.name)
        print(f"bootstrap: installed the rig {slug} — {source.name} was copied into"
              " this deployment's projects, and it is this deployment's file now.",
              flush=True)
    return installed


def run(conn, admin: forgejo.ForgejoClient, *, bot_user: str, secrets_dir,
        projects_dir, shipped_dir=None) -> None:
    """Idempotent bring-up of everything a fresh device needs.

    ``admin`` is a Forgejo client carrying the admin's basic auth; the
    roles' passwords come from the environment (BUILDER_DB_PASSWORD &c.).
    Never prints a token or a password; raises BootstrapError on failure.
    """
    _step("migrate", "applying the queue's migrations as the database owner",
          lambda: db.migrate(conn))
    _step("roles", "enabling the per-service database roles",
          lambda: enable_roles(conn))
    _step("forge", "reaching the forge",
          lambda: admin.wait_version())
    _step("bot", "ensuring the bot account and its scoped token",
          lambda: (admin.ensure_user(bot_user),
                   admin.ensure_token(bot_user, token_path(secrets_dir))))
    if shipped_dir is not None:
        _step("rigs", "installing the shipped rigs this deployment does not have",
              lambda: install_rigs(shipped_dir, projects_dir))
    discovered = projects.load_all(projects_dir)
    for project in discovered:
        _step(f"project:{project['slug']}",
              "ensuring organisation, repository, labels and branch protection",
              lambda project=project: ensure_project(admin, project, bot_user,
                                                     admin.basic[0]))
    _step("projects", "copying the project files into the queue",
          lambda: _copy_projects(conn, discovered))


def main() -> int:
    """The compose service entry point: all steps, or a named failure."""
    try:
        settings = config.forgejo()
        admin_password = config.require("FORGEJO_ADMIN_PASSWORD")
    except config.ConfigError as e:
        print(f"bootstrap: {e}", flush=True)
        return 2
    try:
        conn = db.connect("owner")
    except Exception as e:
        print(f"bootstrap: cannot reach the database: {_safe(str(e))}", flush=True)
        return 1
    admin = forgejo.ForgejoClient(settings.internal_url,
                                  basic=(settings.admin_user, admin_password))
    secrets_dir = config.optional("SECRETS_DIR", "/run/tomsquad/secrets")
    try:
        run(conn, admin, bot_user=settings.bot_user,
            secrets_dir=secrets_dir, projects_dir="/srv/config/projects",
            shipped_dir=SHIPPED_PROJECTS_DIR)
    except BootstrapError as e:
        print(str(e), flush=True)
        return 1
    except Exception as e:  # anything else: name it, never a secret
        print(f"bootstrap: failed: {_safe(str(e))}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())