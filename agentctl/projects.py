"""agentctl/projects.py — one file per project.

``config/projects/<slug>.yaml`` is authoritative: the bootstrap copies it
into the ``projects`` table (a cache nothing else writes), so the
panel and the builder cannot disagree about their target.
"""
# debug: exempt — validation and one cache write, announced by bootstrap.step

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote_plus

import yaml
from psycopg.types.json import Jsonb

from . import config, decisions, settings, stages
from .config import is_placeholder

PROJECT_KEYS = (
    "slug",
    "owner",
    "repo",
    "default_branch",
    "concurrency_limit",
    "worker_image",
    "protected_paths",
    "docs",
    "architecture",
    "decisions",
    "max_changed_files",
    "repo_origin",
    "acceptance",
    "research",
    "allow_remote_source",
    "settings",
)

#: The directory the project files live in. The builder reaches
#: the same ``./config`` mount at ``/srv/config`` that the catalog lives under,
#: so consent is read from the file rather than from the queue's cache (the
#: cache has no column for it). On a machine
#: without that mount — a human's checkout, a test — the committed directory is
#: the same files. Tests point this at a throwaway tree.
REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = Path("/srv/config/projects")
if not PROJECTS_DIR.is_dir():
    PROJECTS_DIR = REPO_ROOT / "config" / "projects"

# How a project's repository comes to exist. `bootstrap` is the
# default: the bootstrap creates the repository on every `up`. `imported` names
# a repository an operator step creates instead -- `scripts/import_case.py`
# migrates an upstream copy into it -- so the bootstrap leaves it alone until it
# exists.
REPO_ORIGINS = ("bootstrap", "imported")
DEFAULT_REPO_ORIGIN = "bootstrap"

# The `docs` section's own keys. A project that does not
# opt in gets nothing written into its repository.
DOCS_KEYS = ("enabled", "directory")
DEFAULT_DOCS_DIR = "docs"

# The `architecture` section's own keys. `path` is the one
# Structurizr DSL workspace in the project's own repository, relative to its
# root; an enabled project's path is a Protected Path for every Worker but the
# Model Worker, which may only add to it.
ARCHITECTURE_KEYS = ("enabled", "path")
#: Where a project keeps its Architecture Model when its file names no other
#: place: the path a new project is created with, and the one switching the
#: model on writes when the file holds none.
DEFAULT_ARCHITECTURE_PATH = "docs/architecture/workspace.dsl"

# The `decisions` section's own keys. `path` is the one
# Markdown file in the project's own repository that holds its decisions, each
# with a link to where it lives (agentctl/decisions.py); an enabled project's
# path is a Protected Path for every Worker, and a project that names none
# keeps it at `DECISIONS.md`.
DECISIONS_KEYS = ("enabled", "path")

# The `research` section's own keys: the domains a
# project allows its Planner to read. Absent or null means the project names
# none, and any public address a search returned may be read — the default,
# and the state of every project that declares none.
RESEARCH_KEYS = ("allow_domains",)

# The `acceptance` section's own keys. The Acceptance
# convention is how this project's tests run: `runner` is a name for the
# Planner's prompt, `test_dir` is where the tests live, and `command` is the
# template a Planner `selector` fills — it must write its JUnit report to
# `$TOMSQUAD_JUNIT` and carry exactly one `{selector}` placeholder. Absent or
# null means the project declares no convention, which is every project that
# declares none.
ACCEPTANCE_KEYS = ("runner", "test_dir", "command")

# The paths a Worker may not change: the runner configuration and
# the files that define the test suite's wiring.
DEFAULT_PROTECTED_PATHS = (
    "**/conftest.py",
    "pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "package.json",
    "jest.config.*",
    "vitest.config.*",
    "Makefile",
)

_SLUG = re.compile(r"^[a-z0-9-]+$")

#: The longest slug ``projects.slug_file`` will write. It names a file, and a
#: name a person types is never allowed to run past what a file system takes.
SLUG_MAX = 64

#: A slug at the end of a panel route. Narrower than ``_SLUG``: a router's
#: ``<slug>`` matches one path segment, and a leading hyphen names a file no
#: person meant to create (``.yaml`` is hidden, and nothing loads it).
ROUTE_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

#: The YAML scalars YAML 1.1 reads as a boolean or the null. A name from a form
#: is quoted when it has one of them, so ``owner: yes`` stays the string ``yes``.
_YAML_LOOKALIKE = re.compile(
    r"^(?:yes|no|on|off|true|false|null|~|y|n)$", re.IGNORECASE)

#: The four keys the panel's New project form sets. Everything else in
#: a project file comes from the committed template beside them.
FORM_KEYS = ("slug", "owner", "repo", "default_branch")

#: The template every project is created from: ``load_all`` skips it because of
#: the leading underscore, so it is a document and never a project.
TEMPLATE_NAME = "_example.yaml"

#: The environment variable holding the owner's password (``config``'s own table,
#: read here for one connection and never stored): the role ``sync_projects``
#: writes the `projects` table as.
OWNER_PASSWORD_ENV = "POSTGRES_PASSWORD"

#: The roles a DSN is built for; the same table ``config.db_dsn`` reads.
ROLE_PASSWORDS = {
    "owner": OWNER_PASSWORD_ENV,
    "builder": "BUILDER_DB_PASSWORD",
    "panel": "PANEL_DB_PASSWORD",
    "planner": "PLANNER_DB_PASSWORD",
    "client": "CLIENT_DB_PASSWORD",
}

#: A bare host name: lower case, at least two labels, no scheme, no port, no
#: path. An allowlist is a statement about a domain, never about a URL.
_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


def _require_text(raw: dict, key: str, path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: {key} is missing or invalid")
    return value


def load_project(path) -> dict:
    """One project file, validated, with exactly the PROJECT_KEYS.

    ``repo_origin`` says how the repository comes to exist. Absent or null is
    :data:`DEFAULT_REPO_ORIGIN`, ``bootstrap``. ``imported`` names a project
    whose repository an IMPORT creates rather than bootstrap, because the import
    is a repository migration and fails on a repository that is already there.
    """
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping of project keys")

    slug = _require_text(raw, "slug", path)
    if not _SLUG.fullmatch(slug):
        raise ValueError(f"{path}: slug is invalid (lower-case letters, digits, hyphens): {slug!r}")

    owner = _require_text(raw, "owner", path)
    if is_placeholder(owner):
        raise ValueError(f"{path}: owner is a placeholder: {owner!r}")

    repo = _require_text(raw, "repo", path)
    if is_placeholder(repo):
        raise ValueError(f"{path}: repo is a placeholder: {repo!r}")

    default_branch = _require_text(raw, "default_branch", path)

    concurrency_limit = raw.get("concurrency_limit")
    if isinstance(concurrency_limit, bool) or not isinstance(concurrency_limit, int) or concurrency_limit < 1:
        raise ValueError(f"{path}: concurrency_limit is missing or invalid (int >= 1): {concurrency_limit!r}")

    worker_image = raw.get("worker_image")
    if worker_image is not None and not isinstance(worker_image, str):
        raise ValueError(f"{path}: worker_image must be a path or null")

    protected = raw.get("protected_paths", [])
    if protected is None:
        protected = []
    if not isinstance(protected, list) or not all(isinstance(p, str) for p in protected):
        raise ValueError(f"{path}: protected_paths must be a list of glob strings")

    return {
        "slug": slug,
        "owner": owner,
        "repo": repo,
        "default_branch": default_branch,
        "concurrency_limit": concurrency_limit,
        "worker_image": worker_image,
        "protected_paths": list(protected),
        "docs": _docs(raw.get("docs"), path),
        "architecture": _architecture(raw.get("architecture"), path),
        "decisions": _decisions(raw.get("decisions"), path),
        "max_changed_files": _max_changed_files(raw.get("max_changed_files"), path),
        "repo_origin": _repo_origin(raw.get("repo_origin"), path),
        "acceptance": _acceptance(raw.get("acceptance"), path),
        "research": _research(raw.get("research"), path),
        "allow_remote_source": _allow_remote_source(
            raw.get("allow_remote_source"), path),
        "settings": _settings(raw.get("settings"), path),
    }


def _docs(section, path) -> dict:
    """The `docs` section, normalised to ``{enabled, directory}``.

    Absent or null means the project has not opted in: nothing is ever written
    into its repository. ``directory`` is the docs directory in the
    project's own repository, relative to its root, so an absolute path or one
    that climbs out with `..` is refused rather than resolved.
    """
    if section is None:
        return {"enabled": False, "directory": DEFAULT_DOCS_DIR}
    if not isinstance(section, dict):
        raise ValueError(f"{path}: docs must be a mapping of enabled and directory")

    unknown = sorted(key for key in section if key not in DOCS_KEYS)
    if unknown:
        raise ValueError(f"{path}: docs keys outside {DOCS_KEYS}: {', '.join(unknown)}")

    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{path}: docs.enabled must be true or false: {enabled!r}")

    directory = section.get("directory", DEFAULT_DOCS_DIR)
    if not isinstance(directory, str):
        raise ValueError(f"{path}: docs.directory must be a relative path: {directory!r}")
    directory = directory.strip().rstrip("/")
    if not directory or directory.startswith("/") or ".." in Path(directory).parts:
        raise ValueError(
            f"{path}: docs.directory must be a relative path without '..': {directory!r}")

    return {"enabled": enabled, "directory": directory}


def _architecture(section, path) -> dict:
    """The `architecture` section, normalised to ``{enabled, path}``.

    Absent or null means the project has not opted in: no snapshot is taken and
    nothing changes for it. When it is enabled the ``path`` is required: one
    Structurizr DSL workspace inside the project's own repository, relative to
    its root, so an absolute path or one that climbs out with `..` is refused
    rather than resolved. The system only ever reads this file.
    """
    if section is None:
        return {"enabled": False, "path": None}
    if not isinstance(section, dict):
        raise ValueError(f"{path}: architecture must be a mapping of enabled and path")

    unknown = sorted(key for key in section if key not in ARCHITECTURE_KEYS)
    if unknown:
        raise ValueError(
            f"{path}: architecture keys outside {ARCHITECTURE_KEYS}: {', '.join(unknown)}")

    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{path}: architecture.enabled must be true or false: {enabled!r}")

    workspace = section.get("path")
    if not enabled:
        return {"enabled": False, "path": None}
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError(f"{path}: architecture.path is required when architecture is enabled")
    workspace = workspace.strip().rstrip("/")
    if not workspace or workspace.startswith("/") or ".." in Path(workspace).parts:
        raise ValueError(
            f"{path}: architecture.path must be a relative path without '..': {workspace!r}")
    return {"enabled": True, "path": workspace}


def _decisions(section, path) -> dict:
    """The `decisions` section, normalised to ``{enabled, path}``.

    Absent or null means the project keeps no Decision Record and nothing
    changes for it. An enabled project's ``path`` is the record's place in its
    own repository, relative to its root — ``DECISIONS.md`` when the section
    names none — so an absolute path or one that climbs out with `..` is
    refused rather than resolved. The system only ever reads this file.
    """
    if section is None:
        return {"enabled": False, "path": None}
    if not isinstance(section, dict):
        raise ValueError(f"{path}: decisions must be a mapping of enabled and path")

    unknown = sorted(key for key in section if key not in DECISIONS_KEYS)
    if unknown:
        raise ValueError(
            f"{path}: decisions keys outside {DECISIONS_KEYS}: {', '.join(unknown)}")

    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{path}: decisions.enabled must be true or false: {enabled!r}")
    if not enabled:
        return {"enabled": False, "path": None}

    record = section.get("path")
    if record is None:
        record = decisions.DEFAULT_PATH
    if not isinstance(record, str) or not record.strip():
        raise ValueError(f"{path}: decisions.path must be a path in the repository")
    record = record.strip().rstrip("/")
    if not record or record.startswith("/") or ".." in Path(record).parts:
        raise ValueError(
            f"{path}: decisions.path must be a relative path without '..': {record!r}")
    return {"enabled": True, "path": record}


def _research(section, path) -> dict | None:
    """The `research` section, normalised to ``{allow_domains: [...]}``.

    A project may add a domain allowlist for `web_read`: the
    reader admits a page on one of those domains, or on a subdomain of one, and
    refuses every other page the session's search found. Absent or null is
    ``None`` — the project names no list, and any public address a search
    returned may be read — which is what the record calls the default. A
    domain that is not a bare lower-case host name is refused by name here
    rather than in the reader, so the file is the statement.
    """
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(
            f"{path}: research must be a mapping of {', '.join(RESEARCH_KEYS)}")
    unknown = sorted(key for key in section if key not in RESEARCH_KEYS)
    if unknown:
        raise ValueError(
            f"{path}: research keys outside {RESEARCH_KEYS}: {', '.join(unknown)}")
    domains = section.get("allow_domains")
    if domains is None:
        return None
    if not isinstance(domains, list) or not all(
            isinstance(domain, str) and _DOMAIN.fullmatch(domain)
            for domain in domains):
        raise ValueError(
            f"{path}: research.allow_domains must be a list of domain names"
            f" (lower-case letters, digits, hyphens and dots): {domains!r}")
    return {"allow_domains": list(domains)}


def _allow_remote_source(value, path) -> bool:
    """Whether this project allows its source at a remote endpoint.

    The field is the statement: absent or
    ``null`` means **no**, which is the narrow default. A file
    may say ``true`` or ``false`` and nothing else — a string such as ``"yes"``
    is refused by name rather than read as either, because the value decides
    whether a Target Project's source leaves the host.
    """
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError(
            f"{path}: allow_remote_source must be true or false (absent means"
            f" false): {value!r}")
    return value


def _settings(section, path) -> dict:
    """The ``settings`` block as ``{dotted key: value}`` — only what the file set.

    The catalog in ``agentctl.settings`` is the whole rule: a
    key it does not declare or a value outside its bounds refuses the file, and
    every problem is named in one refusal so a form can mark each field. A file
    without the block resolves to the catalog's defaults.
    """
    try:
        return settings.validate(section)
    except settings.SettingsError as refused:
        raise ProjectFileError(
            f"{path}: settings: " + "; ".join(refused.problems),
            problems=refused.problems) from None


def _max_changed_files(value, path) -> int | None:
    """A project's own file cap, or ``None`` for no limit.

    It is deliberately not a rule for every project: absent or ``null`` means no
    limit, and an implementation
    attempt of a project that names none is gated exactly as it was. A value the
    file does name is an int >= 1 — a file cannot half-change, so ``0`` and a
    negative are refused rather than read as "no files" — and it reaches the
    ``projects`` cache through :func:`sync_projects`. The word is the
    project file's, never a hardcoded ten.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"{path}: max_changed_files must be an int >= 1 or null: {value!r}")
    return value


def _acceptance(section, path) -> dict | None:
    """The `acceptance` section: how this project's tests run.

    Absent or null means the project declares no convention, and the returned
    ``None`` is what ``sync_projects`` writes as SQL NULL. A block that is there
    is normalised to exactly :data:`ACCEPTANCE_KEYS`, each a non-empty string.

    The template is the part that has to be honest, because it becomes the one
    command a Task is ever graded by: it must write its JUnit report to
    ``$TOMSQUAD_JUNIT`` — the variable the Scheduler reads the verdict from — and
    it must carry exactly one ``{selector}`` placeholder, which is the one thing
    ``create_task`` fills. A template with no JUnit path, with no placeholder or
    with two is refused here by name, naming this file and the problem, rather
    than at the gate that could never run it. The convention runs nothing itself.
    """
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(
            f"{path}: acceptance must be a mapping of {', '.join(ACCEPTANCE_KEYS)}")

    unknown = sorted(key for key in section if key not in ACCEPTANCE_KEYS)
    if unknown:
        raise ValueError(
            f"{path}: acceptance keys outside {ACCEPTANCE_KEYS}: {', '.join(unknown)}")

    values: dict[str, str] = {}
    for key in ACCEPTANCE_KEYS:
        value = section.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{path}: acceptance.{key} is required and must be a non-empty string")
        values[key] = value.strip()

    command = values["command"]
    if stages.JUNIT_VARIABLE not in command \
            and stages.JUNIT_VARIABLE_BRACED not in command:
        raise ValueError(
            f"{path}: acceptance.command must write its JUnit report to"
            f" {stages.JUNIT_VARIABLE}: {command!r}")

    placeholders = command.count(stages.CONVENTION_PLACEHOLDER)
    if placeholders != 1:
        raise ValueError(
            f"{path}: acceptance.command must carry exactly one"
            f" {stages.CONVENTION_PLACEHOLDER} placeholder, found {placeholders}:"
            f" {command!r}")

    return values


def _repo_origin(value, path) -> str:
    """How the project's repository comes to exist.

    Absent or null means :data:`DEFAULT_REPO_ORIGIN`: the bootstrap creates the
    repository on every ``up``. ``imported`` means an operator step
    (``scripts/import_case.py``) creates it by migrating an upstream copy -- the
    import is a repository migration and fails on a repository that is already
    there, so bootstrap leaves it alone until it exists. Anything else is
    refused by name rather than read as one of the two.
    """
    if value is None:
        return DEFAULT_REPO_ORIGIN
    if value not in REPO_ORIGINS:
        raise ValueError(
            f"{path}: repo_origin must be one of bootstrap, imported: {value!r}")
    return value


def load_all(directory) -> list[dict]:
    """Every project file in ``directory``, sorted by name, unique slugs.

    Files whose name starts with ``_`` are templates and are skipped.
    """
    directory = Path(directory)
    projects: list[dict] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        project = load_project(path)
        slug = project["slug"]
        if slug in seen:
            raise ValueError(f"{path}: duplicate slug {slug!r} (already loaded from {seen[slug]})")
        seen[slug] = path
        projects.append(project)
    return projects


def _own_protected_paths(project: dict) -> list[str]:
    """A project's own protected paths: its list plus the opted-in workspace.

    The one Structurizr DSL workspace is a Protected Path for every
    Worker of every Task, so the human is the only one who changes what is in
    it; the Model Worker's own path gate lifts this one pattern for itself,
    and only to add. A project
    without an `architecture` section (or with it disabled) contributes exactly
    its declared list, as before.
    """
    paths = list(project.get("protected_paths") or [])
    architecture = project.get("architecture") or {}
    workspace = architecture.get("path")
    if architecture.get("enabled") and workspace and workspace not in paths:
        paths.append(workspace)
    # The Decision Record likewise: what every agent reads as decided is
    # changed by the human, or by a `protected` Task whose Approval names it.
    record = (project.get("decisions") or {}).get("path")
    if (project.get("decisions") or {}).get("enabled") and record \
            and record not in paths:
        paths.append(record)
    return paths


def protected_paths(project: dict) -> list[str]:
    """The default protected paths plus the project's own, no duplicates."""
    merged = list(DEFAULT_PROTECTED_PATHS)
    for pattern in _own_protected_paths(project):
        if pattern not in merged:
            merged.append(pattern)
    return merged


def protected_for(slug, directory=None) -> list[str]:
    """One project's Protected Paths, read from its file.

    What :func:`protected_paths` answers for the project the file declares. A
    project with no file, or one the loader refuses, has the defaults alone —
    as :func:`settings_for` runs such a project under the catalog's.
    """
    directory = PROJECTS_DIR if directory is None else Path(directory)
    path = project_file(directory, slug)
    project: dict = {}
    if path is not None:
        try:
            project = load_project(path)
        except (OSError, ValueError):
            project = {}
    return protected_paths(project)


def sync_projects(conn, projects: list[dict]) -> list[str]:
    """Copy the project files into the queue's ``projects`` table by slug
    (a cache nothing else writes), retire the rows whose file is
    gone, and make sure every project has a ``builder_control`` row. Never
    inserts a Task.

    The retirement is the other half of the same press, and it is what
    the human is promised when told to run ``bootstrap`` after a
    delete: a removal is an archive, so the row a file no longer names stops
    being a project — the board, the builder and the Planner no longer list it —
    while its Tasks, attempts and events stay readable. The row is **not
    deleted**: ``tasks.project_id`` has no ``ON DELETE``, so the delete is
    refused by the foreign key, and the cascade that could remove it would take
    the history with it. Writing the file back clears ``retired_at`` again.

    ``projects`` is what ``load_all`` discovered — every file — and the rows it
    does not name are the entries with no source. A caller that passes one file
    on its own (the panel's create, through ``_learn``) therefore retires every
    row it does not name; that is why the panel's create passes the discovery
    and not the one project it made.

    Returns the slugs it retired, so the bootstrap can say so.
    """
    for project in projects:
        docs = project.get("docs") or {"enabled": False, "directory": DEFAULT_DOCS_DIR}
        architecture = project.get("architecture") or {"enabled": False, "path": None}
        record = project.get("decisions") or {"enabled": False, "path": None}
        acceptance = project.get("acceptance")
        # repo_origin is not cached: it is how the repository comes to exist.
        conn.execute(
            """
            INSERT INTO projects (slug, owner, repo, default_branch,
                                  concurrency_limit, worker_image, protected_paths,
                                  docs_enabled, docs_dir,
                                  architecture_enabled, architecture_path,
                                  max_changed_files, acceptance, decisions_path)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (slug) DO UPDATE SET
                owner = EXCLUDED.owner,
                repo = EXCLUDED.repo,
                default_branch = EXCLUDED.default_branch,
                concurrency_limit = EXCLUDED.concurrency_limit,
                worker_image = EXCLUDED.worker_image,
                protected_paths = EXCLUDED.protected_paths,
                docs_enabled = EXCLUDED.docs_enabled,
                docs_dir = EXCLUDED.docs_dir,
                architecture_enabled = EXCLUDED.architecture_enabled,
                architecture_path = EXCLUDED.architecture_path,
                max_changed_files = EXCLUDED.max_changed_files,
                acceptance = EXCLUDED.acceptance,
                decisions_path = EXCLUDED.decisions_path,
                retired_at = NULL
            """,
            (project["slug"], project["owner"], project["repo"],
             project["default_branch"], project["concurrency_limit"],
             project["worker_image"], _own_protected_paths(project),
             bool(docs["enabled"]), docs["directory"],
             bool(architecture["enabled"]), architecture.get("path"),
             project.get("max_changed_files"),
             Jsonb(acceptance) if acceptance is not None else None,
             record.get("path") if record.get("enabled") else None),
        )
        conn.execute(
            """
            INSERT INTO builder_control (project_id)
            SELECT id FROM projects WHERE slug = %s
            ON CONFLICT (project_id) DO NOTHING
            """,
            (project["slug"],),
        )
    discovered = [project["slug"] for project in projects]
    retired = [row[0] for row in conn.execute(
        "UPDATE projects SET retired_at = now()"
        " WHERE retired_at IS NULL AND NOT (slug = ANY(%s))"
        " RETURNING slug",
        (discovered,)).fetchall()]
    conn.commit()
    return sorted(retired)

# --- the project file, written and removed by the human's panel --------


class ProjectFileError(ValueError):
    """A project file the panel refused to write or remove.

    ``status`` is what the route answers: 400 for a body the loader itself
    would refuse, 409 for a name already taken, 404 for one that is not there,
    503 for a deployment that holds no template to create a project from.
    ``problems`` lists every refused field, so a form can mark each of them.
    """

    def __init__(self, message: str, *, status: int = 400, problems=()):
        super().__init__(message)
        self.status = status
        self.problems = list(problems)


def db_dsn(role: str, *, password: str | None = None) -> str:
    """The DSN for ``role``, with **one call's** password carried in it.

    ``password`` is the owner's, handed over for the single connection that runs
    ``sync_projects`` — the statement that copies a project file into the queue.
    The panel role cannot write ``projects``, so that connection is the
    owner's and lives for one statement, instead of the panel holding the owner's
    password from boot for the whole process. Every other caller passes no
    password and gets exactly ``config.db_dsn``'s answer.
    """
    if role not in ROLE_PASSWORDS:
        raise ValueError(f"unknown database role {role!r}")
    if password is None:
        return config.db_dsn(role)
    host = config.optional("POSTGRES_HOST", "postgres")
    database = config.require("POSTGRES_DB")
    user = config.require("POSTGRES_USER") if role == "owner" else f"tomsquad_{role}"
    return (f"postgresql://{quote_plus(user)}:{quote_plus(password)}"
            f"@{host}:5432/{database}")


def project_path(directory, slug) -> Path:
    """``<directory>/<slug>.yaml`` — and nothing else, ever.

    The slug is matched against ``ROUTE_SLUG`` before it is joined to a path, so
    no value a person types can reach a file outside ``directory``. A name with
    a separator, a dot, a leading hyphen or upper case is refused by name.
    """
    slug = (slug or "").strip() if isinstance(slug, str) else ""
    if not ROUTE_SLUG.fullmatch(slug):
        raise ProjectFileError(
            f"slug {slug!r} must match {ROUTE_SLUG.pattern}"
            f" (lower-case letters, digits and hyphens; at most {SLUG_MAX}"
            f" characters, and not starting with a hyphen)", problems=["slug"])
    return Path(directory) / f"{slug}.yaml"


def allows_remote_source(slug, directory=None) -> bool:
    """Whether the project file for ``slug`` allows a remote endpoint.

    The file is the statement, so this reads it rather than the queue's cache:
    ``allow_remote_source`` absent means **no**, a file that is
    not there means no, and a file this loader refuses means no as well — an
    unreadable statement is not a consent, and a Task must never be let past
    the refusal by a broken project file. ``directory`` is the seam a test
    points at a throwaway tree; the builder resolves :data:`PROJECTS_DIR`.
    """
    directory = PROJECTS_DIR if directory is None else Path(directory)
    try:
        path = project_file(directory, slug)
        if path is None:
            return False
        return bool(load_project(path).get("allow_remote_source"))
    except (ProjectFileError, OSError, ValueError):
        return False


def project_file(directory, slug) -> Path | None:
    """The file that declares ``slug``, or ``None`` when no file does.

    ``<slug>.yaml`` is where the panel writes a project and where almost every
    file lives, so it is tried first. A hand-written file may carry another name
    — ``smoke.yaml`` declares ``release-smoke`` — and its slug is still the
    project's name, so the directory is read for the file that says so. Looking
    only at the name once answered "no consent" for a project whose file gave
    it. A file the loader refuses declares nothing.
    """
    directory = Path(directory)
    try:
        named = project_path(directory, slug)
    except ProjectFileError:
        return None
    if named.is_file():
        return named
    try:
        candidates = sorted(directory.glob("*.yaml"))
    except OSError:
        return None
    for path in candidates:
        if path.name.startswith("_"):
            continue
        try:
            if load_project(path)["slug"] == slug:
                return path
        except (OSError, ValueError):
            continue
    return None


def settings_for(slug, directory=None, *, deployment=None) -> tuple:
    """One project's resolved settings, read from its file.

    Returns ``(resolved, facts)``. The file is the statement, exactly as it is
    for consent, so this reads the file and never the queue's cache. A project
    with no file — a test's, or one whose file was archived while a Task waited
    — runs under the catalog's defaults, and so does one whose file the loader
    refuses: a broken file must not stop a Task the human released, and it must
    not be half-applied either. ``facts`` says which of those happened
    (``found``, and ``refused`` with the loader's own words), so the Scheduler
    can announce what the execution runs under.
    """
    directory = PROJECTS_DIR if directory is None else Path(directory)
    facts = {"found": False, "refused": ""}
    block: dict = {}
    path = project_file(directory, slug)
    if path is None:
        named = Path(directory) / f"{slug}.yaml"
        path = named if named.is_file() else None
    if path is not None:
        try:
            block = load_project(path)["settings"]
            facts["found"] = True
        except (OSError, ValueError) as refused:
            facts["refused"] = str(refused)
    return settings.resolve(block, deployment=deployment), facts


# --- changing a project's settings ----------------

#: The project keys the settings control may change besides the ``settings``
#: block. Each is a key ``load_project`` already validates, so its rule stays
#: the loader's; this table only says which keys the control reaches and how a
#: surface should draw them. A project's identity — its slug, owner, repository
#: and branch — and its Worker image are not here: they are set when the
#: project is created and changed by hand, because a change to one of them is a
#: different project or a different toolchain, not a setting.
FILE_SETTINGS = (
    {"key": "allow_remote_source", "kind": "bool", "default": False, "nullable": False,
     "help": "Whether this project's source may be sent to a remote model endpoint."},
    {"key": "concurrency_limit", "kind": "int", "default": 1, "low": 1, "high": 64,
     "nullable": False,
     "help": "How many Tasks of this project may be built at the same time."},
    {"key": "max_changed_files", "kind": "int", "default": None, "low": 1, "high": 100000,
     "nullable": True,
     "help": "The most files one implementation attempt may change; empty means no cap."},
    {"key": "protected_paths", "kind": "paths", "default": [], "nullable": False,
     "help": "Globs no Worker of this project may change, beside the engine's own."},
    {"key": "docs.enabled", "kind": "bool", "default": False, "nullable": False,
     "help": "Whether this project keeps documentation: a changelog fragment per"
             " Task and the Docs Worker for the units a Task made stale. Switched"
             " on here, its docs directory is yours to commit."},
    {"key": "architecture.enabled", "kind": "bool", "default": False, "nullable": False,
     "help": "Whether this project keeps an Architecture Model: a snapshot at each"
             " claim, its excerpt in every briefing and the Model Worker. Switched"
             " on here, the model's file is yours to commit; until it is there each"
             " Task reports it missing."},
)
_FILE_KEYS = tuple(item["key"] for item in FILE_SETTINGS)
#: The file keys of :data:`FILE_SETTINGS` that switch one section of the file:
#: ``<section>.enabled``. The rest of the section — the docs directory, the
#: model's path — is changed by hand.
_SECTION_SWITCHES = {"docs.enabled": "docs", "architecture.enabled": "architecture"}
SETTINGS_GROUP_PROJECT = "project"
_REMOVE = object()


def file_revision(text: str) -> str:
    """A project file's revision: what a save names to prove it read this text."""
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _existing_file(directory, slug) -> Path:
    path = project_file(directory, slug)
    if path is None:
        raise ProjectFileError(
            f"no project file for {slug!r} in {Path(directory).name}/",
            status=404, problems=["slug"])
    return path


def describe_project(directory, slug, *, deployment=None, roles=()) -> dict:
    """One project's settings as rows a surface lists, with the file's revision.

    The file keys of :data:`FILE_SETTINGS` come first, under the group
    ``project``, then every setting of the catalog with its value and the layer
    it came from, a role's settings once per name in ``roles``.
    """
    path = _existing_file(directory, slug)
    text = path.read_text(encoding="utf-8")
    try:
        project = load_project(path)
    except ValueError as error:
        raise ProjectFileError(_named(str(error), path)) from None
    return {"slug": project["slug"], "file": path.name, "revision": file_revision(text),
            "settings": _setting_rows(project, deployment, roles)}


def describe_defaults(slug, *, deployment=None, roles=()) -> dict:
    """What a project with **no file** runs under: the same rows, all defaults.

    The Scheduler runs such a project under the catalog's defaults,
    so a surface shows exactly that rather than an error. ``file`` and
    ``revision`` are ``None``: there is nothing to save into until the project
    has a file.
    """
    project = {item["key"]: item["default"] for item in FILE_SETTINGS
               if item["key"] not in _SECTION_SWITCHES}
    project["settings"] = {}
    return {"slug": slug, "file": None, "revision": None,
            "settings": _setting_rows(project, deployment, roles)}


def _file_value(project: dict, item: dict):
    """One file setting's value in a loaded project; a section's switch is nested."""
    section = _SECTION_SWITCHES.get(item["key"])
    if section is None:
        return project.get(item["key"], item["default"])
    return bool((project.get(section) or {}).get("enabled", item["default"]))


def _setting_rows(project: dict, deployment, roles) -> list:
    rows = []
    for item in FILE_SETTINGS:
        value = _file_value(project, item)
        rows.append({
            "key": item["key"], "group": SETTINGS_GROUP_PROJECT, "kind": item["kind"],
            "help": item["help"], "value": value, "default": item["default"],
            "source": (settings.SOURCE_DEFAULT if value == item["default"]
                       else settings.SOURCE_PROJECT),
            "low": item.get("low"), "high": item.get("high"),
            "nullable": item["nullable"], "proposable": True})
    resolved = settings.resolve(project["settings"], deployment=deployment)
    rows.extend(resolved.describe(roles=roles))
    return rows


def _set_top_level(text: str, key: str, value) -> str:
    """``text`` with one top-level key replaced, added or removed, and nothing else.

    A line edit rather than a dump of the whole document, so the comments and
    the layout a person wrote stay as they are. The key's block is its own line
    and the indented lines under it; anything this cannot delimit correctly is
    caught by the caller, which loads the result and compares it.
    """
    block = ("" if value is _REMOVE else
             yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True,
                            default_flow_style=False))
    lines = text.splitlines(keepends=True)
    opening = re.compile(rf"^{re.escape(key)}\s*:")
    start = next((index for index, line in enumerate(lines) if opening.match(line)), None)
    if start is None:
        if not block:
            return text
        return text + ("" if not text or text.endswith("\n") else "\n") + block
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if not line.strip():
            following = end
            while following < len(lines) and not lines[following].strip():
                following += 1
            if following < len(lines) and lines[following][:1] in (" ", "\t"):
                end = following
                continue
            break
        if line[:1] in (" ", "\t") or line.startswith("- "):
            end += 1
            continue
        break
    if lines[start:end] and not "".join(lines[start:end]).endswith("\n") and block:
        block = block.rstrip("\n")
    return "".join(lines[:start]) + block + "".join(lines[end:])


def check_change(key, value):
    """One proposed change, checked the way a save would check it, value returned.

    A catalog key is checked by the catalog. One of :data:`FILE_SETTINGS` is
    checked for its kind here — the loader remains the rule when the file is
    written — and anything else is refused by name: a project's identity is not
    a setting, and a key nobody declared does not exist.
    """
    if key in _FILE_KEYS:
        item = FILE_SETTINGS[_FILE_KEYS.index(key)]
        if value is None:
            if item["nullable"]:
                return None
            raise ProjectFileError(f"{key} may not be empty", problems=[f"{key} may not be empty"])
        kind = item["kind"]
        good = ((kind == "bool" and isinstance(value, bool))
                or (kind == "int" and not isinstance(value, bool)
                    and isinstance(value, int)
                    and item["low"] <= value <= item["high"])
                or (kind == "paths" and isinstance(value, list)
                    and all(isinstance(entry, str) and entry for entry in value)))
        if not good:
            shape = {"bool": "true or false",
                     "int": f"a whole number between {item.get('low')} and {item.get('high')}",
                     "paths": "a list of glob strings"}[kind]
            message = f"{key} must be {shape}, got {value!r}"
            raise ProjectFileError(message, problems=[message])
        return value
    if key in PROJECT_KEYS:
        message = (f"{key} is not a setting — a project's identity and its Worker image"
                   f" are changed in its file, by hand")
        raise ProjectFileError(message, problems=[message])
    try:
        if value is None:
            settings.entry_for(key)
            return None
        return settings.check(key, value)
    except settings.SettingsError as refused:
        raise ProjectFileError("; ".join(refused.problems),
                               problems=refused.problems) from None


def _planned(project: dict, changes: dict) -> tuple:
    """``(file keys to set, the new settings block)``, or every problem at once."""
    if not isinstance(changes, dict):
        raise ProjectFileError("the changes must be a mapping of setting keys to values")
    if not changes:
        raise ProjectFileError("no change was named — a save carries at least one setting")
    block = dict(project["settings"])
    file_keys, problems = {}, []
    for key, value in changes.items():
        if key in _FILE_KEYS:
            item = FILE_SETTINGS[_FILE_KEYS.index(key)]
            if value is None and not item["nullable"]:
                problems.append(f"{key} may not be empty")
            elif key in _SECTION_SWITCHES and not isinstance(value, bool):
                problems.append(f"{key} must be true or false, got {value!r}")
            else:
                file_keys[key] = _REMOVE if value is None else value
            continue
        if key in PROJECT_KEYS:
            problems.append(
                f"{key} is not a setting — a project's identity and its Worker image"
                f" are changed in its file, by hand")
            continue
        try:
            block = settings.with_value(block, key, value)
        except settings.SettingsError as refused:
            problems.extend(refused.problems)
    if problems:
        raise ProjectFileError("; ".join(problems), problems=problems)
    return file_keys, block


def _expected(project: dict, file_keys: dict, block: dict) -> dict:
    wanted = dict(project)
    wanted["settings"] = block
    for key, value in file_keys.items():
        item = FILE_SETTINGS[_FILE_KEYS.index(key)]
        if key in _SECTION_SWITCHES:
            continue
        wanted[key] = item["default"] if value is _REMOVE else value
    return wanted


def _switched_sections(text: str, file_keys: dict) -> dict:
    """``{section: the section as it is written after the switch}``.

    A switch rewrites the whole section, and only its ``enabled``: the docs
    directory and the model's path the file names stay as they are — the model's
    path is kept while the model is off, so switching it on again finds it — and
    a model switched on in a file that names no path gets
    :data:`DEFAULT_ARCHITECTURE_PATH`.
    """
    raw = yaml.safe_load(text) or {}
    sections = {}
    for key, section in _SECTION_SWITCHES.items():
        if key not in file_keys:
            continue
        written = raw.get(section) if isinstance(raw.get(section), dict) else {}
        written = dict(written)
        written["enabled"] = file_keys[key]
        if section == "docs":
            written.setdefault("directory", DEFAULT_DOCS_DIR)
        elif written["enabled"] and not written.get("path"):
            written["path"] = DEFAULT_ARCHITECTURE_PATH
        sections[section] = written
    return sections


def update_project_file(directory, slug, changes, *, revision=None) -> dict:
    """Change one project's settings in its file — the only function that does.

    ``changes`` maps a setting's key to its new value, or to ``None`` to remove
    the project's own value so the layer below answers again. A key is either a
    dotted key of the settings catalog or one of :data:`FILE_SETTINGS`; anything
    else is refused by name, and every problem of one save is refused together.

    ``revision`` is the revision the caller read (:func:`describe_project`).
    Given, a file that changed since is refused with 409 and nothing is written:
    a save never merges into text it did not read.

    The file is rewritten key by key, so what a person wrote by hand stays; the
    result is loaded back through :func:`load_project` and compared with what
    was asked for, and when a line edit cannot produce it — a block this cannot
    delimit — the file is written from the parsed document instead, correct and
    without its comments. Either way the bytes go to a temporary file and
    ``os.replace`` puts them in place, so no reader ever sees half a file, and
    a result the loader refuses is never written at all.
    """
    directory = Path(directory)
    path = _existing_file(directory, slug)
    text = path.read_text(encoding="utf-8")
    if revision is not None and revision != file_revision(text):
        raise ProjectFileError(
            f"the project file for {slug!r} changed since it was read — read it"
            f" again and repeat the change", status=409, problems=["revision"])
    try:
        project = load_project(path)
    except ValueError as error:
        raise ProjectFileError(_named(str(error), path)) from None
    file_keys, block = _planned(project, changes)
    sections = _switched_sections(text, file_keys)
    wanted = _expected(project, file_keys, block)
    for section, written in sections.items():
        try:
            wanted[section] = (_docs if section == "docs" else _architecture)(
                written, path)
        except ValueError as error:
            raise ProjectFileError(_named(str(error), path),
                                   problems=sorted(changes)) from None
    plain = {key: value for key, value in file_keys.items()
             if key not in _SECTION_SWITCHES}

    def edited() -> str:
        new_text = text
        for key, value in plain.items():
            new_text = _set_top_level(new_text, key, value)
        for section, written in sections.items():
            new_text = _set_top_level(new_text, section, written)
        return _set_top_level(new_text, "settings",
                              settings.nested(block) if block else _REMOVE)

    def dumped() -> str:
        document = yaml.safe_load(text) or {}
        document.update(sections)
        for key, value in plain.items():
            if value is _REMOVE:
                document.pop(key, None)
            else:
                document[key] = value
        document.pop("settings", None)
        if block:
            document["settings"] = settings.nested(block)
        return yaml.safe_dump(document, sort_keys=False, allow_unicode=True,
                              default_flow_style=False)

    refusal = None
    for render in (edited, dumped):
        candidate = render()
        handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{slug}.",
                                             suffix=".yaml.tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(candidate)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                loaded = load_project(temporary)
            except (ValueError, yaml.YAMLError) as error:
                refusal = ProjectFileError(_named(str(error), Path(temporary)),
                                           problems=sorted(changes))
                continue
            if loaded != wanted:
                refusal = ProjectFileError(
                    "the project file could not be rewritten to hold this change")
                continue
            os.replace(temporary, path)
            return {"project": loaded, "path": path, "changed": sorted(changes),
                    "revision": file_revision(candidate)}
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    raise refusal


def writable_project(raw) -> dict:
    """The four keys a created project file carries, from a form's body.

    A form supplies the four a person knows — slug, owner, repo, default
    branch. Everything else (concurrency, protected paths, acceptance) comes
    from the committed template beside it and is refused if the body carries
    it, so those defaults are exactly the template's and a change to the
    template is a change to every project created afterwards. The docs and
    architecture sections are the exception: :func:`new_project_sections`
    switches both on for every new project.
    """
    if not isinstance(raw, dict):
        raise ProjectFileError("the body must be a JSON object")
    unknown = sorted(set(raw) - set(FORM_KEYS))
    if unknown:
        raise ProjectFileError(
            f"keys a project form does not set: {', '.join(unknown)}"
            f" — everything but {', '.join(FORM_KEYS)} comes from the template",
            problems=unknown)
    body, problems = {}, []
    for key in FORM_KEYS:
        value = raw.get(key)
        value = value.strip() if isinstance(value, str) else value
        if key == "slug":
            body[key] = value
        elif key == "default_branch":
            body[key] = value or "main"
        elif not isinstance(value, str) or not value:
            problems.append(key)
            body[key] = value
        else:
            # YAML 1.1 reads `yes`, `on` and `null` as their own types: a name
            # from a form is pinned to a string so it loads back as typed.
            body[key] = str(value) if _YAML_LOOKALIKE.fullmatch(value) else value
    if "slug" in body:
        project_path("/", body["slug"])  # the slug's own rule, raised by name
    if problems:
        raise ProjectFileError(
            f"a project needs {', '.join(problems)}", problems=problems)
    return body


def _template(directory: Path, shipped: Path | None) -> Path | None:
    """The template a create reads: the deployment's own, else the shipped one.

    A deployment's project directory holds no template — ``install_rigs`` copies
    the rigs into it and never ``_example.yaml`` — so the directory a create
    writes into is asked first and the directory the repository ships the
    template in second. A deployment that keeps a template of its own wins.
    """
    for candidate in (directory, shipped):
        if candidate is not None and (Path(candidate) / TEMPLATE_NAME).is_file():
            return Path(candidate) / TEMPLATE_NAME
    return None


def _document(directory: Path, body: dict, shipped: Path | None = None) -> dict:
    """The template's document with the form's four keys replaced.

    No template is a refusal that names it: a document of the four keys alone
    is one the loader refuses for the first key the template would have set,
    which says nothing about what is missing.
    """
    template = _template(directory, shipped)
    if template is None:
        places = " or ".join(str(place) for place in (directory, shipped)
                             if place is not None)
        raise ProjectFileError(
            f"no project template: {TEMPLATE_NAME} is not in {places} — a project"
            f" is created from it, so this deployment cannot create one",
            status=503)
    loaded = yaml.safe_load(template.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ProjectFileError(
            f"the project template {template} is not a mapping of keys",
            status=503)
    document = dict(loaded)
    document.update(body)
    return new_project_sections(document)


def new_project_sections(document: dict) -> dict:
    """``document`` with documentation and the Architecture Model switched on.

    The one function every creation writes the two sections with: a project
    created from now on keeps documentation and a model, whatever the template
    it was made from says. A directory or a path the template names is kept,
    and one it does not name is :data:`DEFAULT_DOCS_DIR` and
    :data:`DEFAULT_ARCHITECTURE_PATH`. An existing file is never passed here:
    its absent section keeps meaning "not opted in".
    """
    document = dict(document)
    docs = document.get("docs") if isinstance(document.get("docs"), dict) else {}
    architecture = (document.get("architecture")
                    if isinstance(document.get("architecture"), dict) else {})
    document["docs"] = {"enabled": True,
                        "directory": docs.get("directory") or DEFAULT_DOCS_DIR}
    document["architecture"] = {
        "enabled": True, "path": architecture.get("path") or DEFAULT_ARCHITECTURE_PATH}
    return document


def create_project_file(directory, raw, *, shipped=None) -> dict:
    """Write ``<directory>/<slug>.yaml`` from a form, validated by the loader.

    ``shipped`` is the directory the repository ships its template in, read
    when ``directory`` — a deployment's own folder — holds none.

    The bytes go to a temporary file in the same directory, are flushed, and
    ``os.replace`` puts the file in place — a crash leaves no half-written
    project for the next ``bootstrap`` to read. The result is then loaded back
    through :func:`load_project`, the function ``bootstrap`` itself uses, so the
    panel cannot write a file the next ``up`` would refuse.

    Nothing here writes the queue: the ``projects`` table is the bootstrap's
    cache of these files, so the human runs ``bootstrap`` afterwards.
    """
    body = writable_project(raw)
    directory = Path(directory)
    path = project_path(directory, body["slug"])
    if path.exists():
        raise ProjectFileError(
            f"a project with the slug {body['slug']!r} already exists"
            f" ({path.name})", status=409, problems=["slug"])

    text = yaml.safe_dump(_document(directory, body, shipped), sort_keys=False,
                          allow_unicode=True, default_flow_style=False)
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory,
                                         prefix=f".{body['slug']}.", suffix=".yaml.tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            project = load_project(temporary)
        except ValueError as error:
            raise ProjectFileError(
                _named(str(error), temporary)) from None
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise

    return {"project": {key: project[key] for key in FORM_KEYS}, "path": path}


def _named(message: str, path: Path) -> str:
    """A loader message about a temporary file, said about the project instead."""
    return message.replace(f"{path}: ", "the project file: ")


def delete_project_file(directory, slug) -> dict:
    """Remove ``<directory>/<slug>.yaml`` — archiving a project, and nothing more.

    The project's Tasks, attempts and events are **not** touched: the queue's
    history is not the panel's to erase, and the bootstrap prunes nothing. Its
    loop is stopped through the builder control row before the file goes, and
    its Forgejo repository is never deleted from here. A template (a name
    starting with ``_``) is not a project and is not deletable.
    """
    directory = Path(directory)
    path = project_path(directory, slug)
    if not path.is_file():
        raise ProjectFileError(
            f"no project file for {slug!r} in {directory.name}/",
            status=404, problems=["slug"])
    project = load_project(path)
    path.unlink()
    return {"slug": project["slug"], "path": path}
