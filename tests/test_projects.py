"""tests/test_projects.py — the project's own file cap.

``config/projects/<slug>.yaml`` gains one optional key,
``max_changed_files``: an int >= 1 that limits how many files one implementation
attempt may change, or ``null``/absent for no limit at all. Absent is the state
every project that existed before the limit is in, so nothing they do changes.

The limit is the project's, not a rule of the engine: a project file names it,
``sync_projects`` copies it into the ``projects`` cache, and the
Scheduler reads it there. The migration adds one nullable column to ``projects``
and nothing else — no lifecycle state, no transition, no SQL function — because
"over the cap" is an ordinary failed attempt, whose draft pull request and
Failure Report *are* the question the human answers with requeue or cancel.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import db, planner_tools, projects, public_source  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

MIGRATION = REPO / "agentctl" / "migrations" / "0016_project_max_changed_files.sql"

#: The project file's Acceptance convention — the runner, the test
#: directory and the command template a Planner `selector` fills.
CONVENTION_MIGRATION = REPO / "agentctl" / "migrations" / "0026_project_acceptance.sql"

CONVENTION_COMMAND = "pytest {selector} --junitxml=$TOMSQUAD_JUNIT"
CONVENTION = {"runner": "pytest", "test_dir": "tests", "command": CONVENTION_COMMAND}
ACCEPTANCE_BLOCK = (
    "acceptance:\n"
    "  runner: pytest\n"
    "  test_dir: tests\n"
    f"  command: \"{CONVENTION_COMMAND}\"\n")

PROJECT = """slug: tsq
owner: tsq-org
repo: tsq-target
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""


def _write(tmp_path, name, text) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _project_file(tmp_path, text=PROJECT, name="tsq.yaml") -> Path:
    return _write(tmp_path, name, text)


def _with_limit(value: str, slug: str = "tsq", repo: str = "tsq-target") -> str:
    return (PROJECT.replace("slug: tsq", f"slug: {slug}")
            .replace("repo: tsq-target", f"repo: {repo}")
            + f"max_changed_files: {value}\n")


def _with_origin(value: str, slug: str = "tsq", repo: str = "tsq-target") -> str:
    return (PROJECT.replace("slug: tsq", f"slug: {slug}")
            .replace("repo: tsq-target", f"repo: {repo}")
            + f"repo_origin: {value}\n")


#: A case whose Target Project is resolved from the queue, and whose two cases
#: below share one repository pair on purpose.
CASE = {"slug": "tsq", "repo": "tsq-org/tsq-target"}


# --- the key (PART 1) ----------------------------------------------------------


def test_project_keys_include_max_changed_files():
    assert "max_changed_files" in projects.PROJECT_KEYS


def test_a_project_without_the_key_is_unlimited(tmp_path):
    """Absent is no limit: every existing project keeps its behaviour."""
    project = projects.load_project(_project_file(tmp_path))
    assert project["max_changed_files"] is None


def test_a_project_with_an_explicit_null_limit_is_unlimited(tmp_path):
    project = projects.load_project(_project_file(tmp_path, _with_limit("null")))
    assert project["max_changed_files"] is None


def test_a_project_with_a_limit_loads_it(tmp_path):
    project = projects.load_project(_project_file(tmp_path, _with_limit("10")))
    assert project["max_changed_files"] == 10


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true", '"ten"', "[]"])
def test_a_limit_that_is_not_an_int_of_at_least_one_is_refused(tmp_path, value):
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_limit(value)))
    assert "max_changed_files" in str(caught.value)


# --- the cache (PART 1) --------------------------------------------------------


def test_sync_projects_caches_the_limit(conn, tmp_path):
    capped = projects.load_project(_project_file(tmp_path, _with_limit("10")))
    projects.sync_projects(conn, [capped])
    row = conn.execute(
        "SELECT max_changed_files FROM projects WHERE slug = %s", ("tsq",)).fetchone()
    assert row[0] == 10


def test_sync_projects_leaves_an_absent_limit_null(conn, tmp_path):
    unlimited = projects.load_project(_project_file(tmp_path))
    projects.sync_projects(conn, [unlimited])
    row = conn.execute(
        "SELECT max_changed_files FROM projects WHERE slug = %s", ("tsq",)).fetchone()
    assert row[0] is None


# --- the migration (PART 2) ----------------------------------------------------


def test_the_migration_is_the_one_the_card_names():
    names = [path.name for path in db.migration_files()]
    assert MIGRATION.name in names
    # The cap migration is 0016 and it follows the architecture snapshot's
    # 0015.
    assert names.index("0015_architecture.sql") < names.index(MIGRATION.name)


def test_the_migration_adds_a_nullable_int_column(conn):
    columns = {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            "SELECT column_name, is_nullable, data_type FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'projects'").fetchall()
    }
    assert "max_changed_files" in columns
    assert columns["max_changed_files"] == ("YES", "integer")


def test_the_schema_is_at_version_twenty_six_with_the_convention(conn):
    # The constant moves with every migration; this test pins the current one.
    assert db.EXPECTED_SCHEMA_VERSION == 54
    assert db.schema_version(conn) == 54


def test_the_migration_adds_no_lifecycle_state_and_touches_no_sql_function():
    """The migration may add a column and nothing else.

    "Over the cap" is an ordinary failed attempt: its Failure Report and its
    draft pull request are the question, and the human's requeue or cancel is the
    answer. So the migration must not create a state, a transition, a trigger or
    a function, and must not alter ``tasks`` at all.
    """
    text = MIGRATION.read_text(encoding="utf-8")
    assert "max_changed_files" in text
    assert "ALTER TABLE projects" in text
    for forbidden in ("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION",
                      "ALTER TABLE tasks", "ALTER TYPE", "ADD VALUE",
                      "CREATE TRIGGER", "DROP ", "CREATE TABLE", "INSERT INTO",
                      "UPDATE ", "DELETE ", "tomsquad_"):
        assert forbidden not in text, forbidden


def test_the_human_functions_are_still_the_ones_the_guard_installed(conn):
    """Nothing touched them: they exist and are unchanged."""
    names = {
        row[0] for row in conn.execute(
            "SELECT proname FROM pg_proc WHERE proname IN"
            " ('tomsquad_release', 'tomsquad_requeue', 'tomsquad_cancel')").fetchall()
    }
    assert names == {"tomsquad_release", "tomsquad_requeue", "tomsquad_cancel"}


# --- how the repository comes to exist -----------------------------------------
#
# `repo_origin` is the project file's own word for how its repository comes to
# exist: `bootstrap` is the default and means the bootstrap
# creates it on every `up`; `imported` means an operator step -- the case's own
# import, `scripts/import_case.py` -- creates it by migrating an upstream copy,
# which fails on a repository that is already there. Bootstrap must therefore
# not create an `imported` project's repository, and a case is a Target Project
# like any other: it gets a project file with its own pair, never the upstream
# pair, and its own queue scope.


def test_project_keys_include_repo_origin():
    assert "repo_origin" in projects.PROJECT_KEYS


def test_the_two_repo_origins_are_bootstrap_and_imported():
    assert projects.REPO_ORIGINS == ("bootstrap", "imported")
    assert projects.DEFAULT_REPO_ORIGIN == "bootstrap"


def test_a_project_without_the_key_is_bootstrapped(tmp_path):
    """Absent means the bootstrap creates the repository: every existing project."""
    project = projects.load_project(_project_file(tmp_path))
    assert project["repo_origin"] == projects.DEFAULT_REPO_ORIGIN == "bootstrap"


def test_a_project_with_an_explicit_null_origin_is_bootstrapped(tmp_path):
    project = projects.load_project(_project_file(tmp_path, _with_origin("null")))
    assert project["repo_origin"] == "bootstrap"


def test_a_project_whose_import_creates_its_repository_loads_it(tmp_path):
    project = projects.load_project(_project_file(tmp_path, _with_origin("imported")))
    assert project["repo_origin"] == "imported"


@pytest.mark.parametrize("value", ["clone", "Imported", "true", "1", "''", "[]"])
def test_a_repo_origin_outside_the_two_is_refused_by_name(tmp_path, value):
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_origin(value)))

    message = str(caught.value)
    assert "repo_origin" in message, message
    assert "bootstrap" in message and "imported" in message, message


def test_a_refused_repo_origin_names_the_offending_value(tmp_path):
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_origin("clone")))

    assert "clone" in str(caught.value)


def _seed_project(conn, slug: str, owner: str, repo: str) -> None:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)",
                 (slug, owner, repo))
    conn.commit()


# --- the constraint that keeps two projects apart ------------------------------
#
# `public_source.project_for` refuses an ambiguous pair by name, but
# `projects` declares
# `UNIQUE (owner, repo)`, so two projects cannot share a pair at all and the
# resolver's refusal cannot be reached through the cache. A rule nobody can
# reach is not the rule protecting the system, so the rule that IS
# reachable -- the constraint `0001_queue.sql` declares -- is pinned here, next
# to the resolver's rule it shadows.


def test_two_projects_cannot_share_one_repository_pair(conn):
    """``projects`` refuses a second row on one repository pair.

    ``agentctl/migrations/0001_queue.sql`` declares ``UNIQUE (owner, repo)`` on
    ``projects``, and that constraint -- not ``project_for``'s ambiguity
    refusal, which the schema makes unreachable -- is what keeps two projects
    apart. The constraint is asserted against the database itself, so a
    migration that drops it fails this test; the resolver's own rule is
    exercised separately by
    ``test_project_for_refuses_a_pair_that_matches_two_projects_by_name``.
    """
    _seed_project(conn, "tsq", "tsq-org", "tsq-target")

    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        # A different slug, so the pair is the only thing left to violate.
        conn.execute(
            "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)",
            ("tsq-second", "tsq-org", "tsq-target"))

    assert caught.value.diag.constraint_name == "projects_owner_repo_key"
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM projects").fetchone()[0] == 1


def test_project_for_resolves_a_single_match(conn):
    """One project on the pair: that project, in the shape the pass returns."""
    _seed_project(conn, "tsq", "tsq-org", "tsq-target")

    project = public_source.project_for(conn, CASE)

    assert project["slug"] == "tsq"
    assert (project["owner"], project["repo"]) == ("tsq-org", "tsq-target")
    assert set(project) == {"id", "slug", "owner", "repo", "worker_image"}


def test_project_for_refuses_a_pair_that_is_no_project_by_name(conn):
    """The refusal names the project file the case needs, and is one sentence."""
    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.project_for(conn, CASE)

    message = str(caught.value)
    assert CASE["repo"] in message, message
    assert "config/projects/tsq.yaml" in message, message
    assert "repo_origin: imported" in message, message
    assert "\n" not in message, "a refusal is one sentence, never a traceback"


def test_project_for_refuses_a_pair_that_matches_two_projects_by_name(conn):
    """An ambiguous pair is refused, naming BOTH candidates.

    The schema makes this branch UNREACHABLE today: ``projects`` declares
    ``UNIQUE (owner, repo)`` (``agentctl/migrations/0001_queue.sql``), so two
    cache rows cannot share one pair, and that constraint -- not this refusal --
    is the mechanism that keeps two projects apart. What is exercised here is
    therefore the resolver's *rule*: a pair that matches more than one project
    must never be resolved by ordering, and that rule must keep holding if the
    schema ever stops making the case impossible. It reaches the branch through a
    temporary table of the same name and the same columns, which shadows the
    cache for this one connection. The protection itself is pinned next door, by
    ``test_two_projects_cannot_share_one_repository_pair``; a guard mistaken for
    the protection is how a protection gets removed.
    """
    conn.execute(
        "CREATE TEMP TABLE projects (id bigserial PRIMARY KEY, slug text NOT NULL,"
        " owner text NOT NULL, repo text NOT NULL, worker_image text)")
    conn.execute("SET search_path = pg_temp, public")
    _seed_project(conn, "click-2447", "tsq-org", "tsq-target")
    _seed_project(conn, "click-2447b", "tsq-org", "tsq-target")

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.project_for(conn, CASE)

    message = str(caught.value)
    assert "tsq-org/tsq-target" in message, message
    assert "click-2447" in message, message
    assert "click-2447b" in message, message
    assert "ambig" in message.lower() or "more than one" in message, message
    assert "\n" not in message, "a refusal is one sentence, never a traceback"


# --- the case project files ----------------------------------------------------
#
# A case IS a Target Project: one file, its import pair, `imported`. The
# repository commits no case project, so there is no committed pair to hold
# it of. `tests/test_repository_holds_no_project.py` asserts that the repository
# names none, and `tests/test_public_source_authoring.py` that the pass refuses a
# case whose repository is no project.


# --- the Acceptance convention --------------------------------------------------
#
# The Acceptance Command is the one
# field where a guess decides whether a Task can ever go green, and only the
# human knows how a Target Project runs its tests. The project file may declare
# it once: a ``runner`` (a name for the Planner's prompt), a ``test_dir`` and a
# ``command`` template that writes its JUnit report to ``$TOMSQUAD_JUNIT`` and
# carries exactly one ``{selector}`` placeholder. The planner gives a selector
# and never invents a command.


def _with_acceptance(value: str, slug: str = "tsq", repo: str = "tsq-target") -> str:
    return (PROJECT.replace("slug: tsq", f"slug: {slug}")
            .replace("repo: tsq-target", f"repo: {repo}")
            + value)


def test_project_keys_include_acceptance():
    assert "acceptance" in projects.PROJECT_KEYS


def test_a_project_without_the_block_has_no_convention(tmp_path):
    project = projects.load_project(_project_file(tmp_path))
    assert project["acceptance"] is None


def test_a_project_with_the_block_parses_runner_test_dir_and_command(tmp_path):
    project = projects.load_project(_project_file(tmp_path, _with_acceptance(ACCEPTANCE_BLOCK)))
    assert project["acceptance"] == CONVENTION


def test_a_template_without_the_junit_variable_is_refused_naming_file_and_problem(tmp_path):
    block = ("acceptance:\n  runner: pytest\n  test_dir: tests\n"
             "  command: \"pytest {selector}\"\n")
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_acceptance(block)))

    message = str(caught.value)
    assert "tsq.yaml" in message, message
    assert "TOMSQUAD_JUNIT" in message, message


def test_a_template_with_no_selector_placeholder_is_refused(tmp_path):
    block = ("acceptance:\n  runner: pytest\n  test_dir: tests\n"
             "  command: \"pytest --junitxml=$TOMSQUAD_JUNIT\"\n")
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_acceptance(block)))

    message = str(caught.value)
    assert "tsq.yaml" in message, message
    assert "{selector}" in message, message


def test_a_template_with_two_selectors_is_refused(tmp_path):
    block = ("acceptance:\n  runner: pytest\n  test_dir: tests\n"
             "  command: \"pytest {selector} {selector}"
             " --junitxml=$TOMSQUAD_JUNIT\"\n")
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_acceptance(block)))

    assert "{selector}" in str(caught.value)


@pytest.mark.parametrize("missing", ["runner", "test_dir", "command"])
def test_a_block_missing_one_of_its_three_keys_is_refused(tmp_path, missing):
    block = dict(CONVENTION)
    del block[missing]
    text = "acceptance:\n" + "".join(
        f"  {key}: \"{value}\"\n" for key, value in block.items())
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_acceptance(text)))

    message = str(caught.value)
    assert missing in message and "tsq.yaml" in message, message


def test_an_unknown_key_in_the_block_is_refused_by_name(tmp_path):
    block = ACCEPTANCE_BLOCK + "  timeout: 10\n"
    with pytest.raises(ValueError) as caught:
        projects.load_project(_project_file(tmp_path, _with_acceptance(block)))

    message = str(caught.value)
    assert "timeout" in message and "tsq.yaml" in message, message


def test_sync_projects_writes_the_block_to_projects_acceptance(conn, tmp_path):
    project = projects.load_project(
        _project_file(tmp_path, _with_acceptance(ACCEPTANCE_BLOCK)))
    projects.sync_projects(conn, [project])

    row = conn.execute(
        "SELECT acceptance FROM projects WHERE slug = %s", ("tsq",)).fetchone()
    assert row[0] == CONVENTION


def test_sync_projects_leaves_a_project_without_the_block_null(conn, tmp_path):
    project = projects.load_project(_project_file(tmp_path))
    projects.sync_projects(conn, [project])

    row = conn.execute(
        "SELECT acceptance FROM projects WHERE slug = %s", ("tsq",)).fetchone()
    assert row[0] is None


def test_list_projects_reports_the_convention_or_none(conn, tmp_path):
    """The Planner reads how a project's tests run, or that it declared none."""
    _write(tmp_path, "with-convention.yaml",
           _with_acceptance(ACCEPTANCE_BLOCK, slug="with-convention",
                            repo="with-convention-repo"))
    _write(tmp_path, "without-convention.yaml",
           PROJECT.replace("slug: tsq", "slug: without-convention")
           .replace("repo: tsq-target", "repo: without-convention-repo"))
    projects.sync_projects(conn, projects.load_all(tmp_path))
    conn.commit()

    result = planner_tools.tool_list_projects(
        {}, conn, ctx=planner_tools.ToolContext("planner"))
    answer = json.loads(result["content"][0]["text"])
    by_slug = {entry["slug"]: entry for entry in answer["projects"]}

    assert by_slug["with-convention"]["acceptance"] == CONVENTION
    assert by_slug["without-convention"]["acceptance"] == "none"


# --- the convention's migration ------------------------------------------------


def test_the_convention_migration_is_the_one_the_card_names():
    names = [path.name for path in db.migration_files()]
    assert CONVENTION_MIGRATION.name == "0026_project_acceptance.sql"
    assert CONVENTION_MIGRATION.name in names
    # 0025_planner_reads.sql holds the prefix below this migration's.
    assert names.index("0025_planner_reads.sql") < names.index(CONVENTION_MIGRATION.name)


def test_the_convention_migration_adds_a_nullable_jsonb_column(conn):
    columns = {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            "SELECT column_name, is_nullable, data_type FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'projects'").fetchall()
    }
    assert "acceptance" in columns
    assert columns["acceptance"] == ("YES", "jsonb")


def test_the_convention_migration_adds_the_column_and_nothing_else():
    """The convention is a project-file fact cached, not a lifecycle state."""
    text = CONVENTION_MIGRATION.read_text(encoding="utf-8")
    assert "acceptance" in text
    assert "ALTER TABLE projects" in text
    for forbidden in ("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION",
                      "ALTER TABLE tasks", "ALTER TYPE", "ADD VALUE",
                      "CREATE TRIGGER", "DROP ", "CREATE TABLE", "INSERT INTO",
                      "UPDATE ", "DELETE ", "tomsquad_"):
        assert forbidden not in text, forbidden


# ---------------------------------------------------------------------------
# The template's Acceptance convention imports a package at the repository root
# ---------------------------------------------------------------------------
#
# Every project the panel creates takes its convention from the template. A
# `pytest` called directly puts the test file's directory on `sys.path` and not
# the directory it was called in, so `import expenses` fails for a module at the
# repository root — and every standard way out (`conftest.py`, `pytest.ini`,
# `pyproject.toml`) is a Protected Path. `python3 -m pytest` puts the working
# directory on the path, which is why the shipped rig already spells it so.


def _shipped_convention(name: str) -> dict:
    """A shipped file's `acceptance` section, read as YAML: the template is a
    document and no project, so the loader refuses it for its placeholders."""
    import yaml

    return yaml.safe_load((REPO / "config" / "projects" / name).read_text(
        encoding="utf-8"))["acceptance"]


def test_the_templates_convention_runs_pytest_as_a_module_like_the_shipped_rig():
    template = _shipped_convention("_example.yaml")

    assert template["command"] == _shipped_convention("smoke.yaml")["command"]
    assert template["command"].startswith("python3 -m pytest ")


def test_the_templates_convention_imports_a_module_at_the_repository_root(tmp_path):
    """The command as a Task runs it: filled with the selector, in the
    repository's root, with nothing but the two files a Task would have."""
    import os
    import subprocess

    from agentctl import stages

    (tmp_path / "expenses.py").write_text("def total(items):\n    return sum(items)\n",
                                          encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_expenses.py").write_text(
        "import expenses\n\n\ndef test_total():\n    assert expenses.total([1, 2]) == 3\n",
        encoding="utf-8")
    _plan, command = stages.plan_from_intent(
        {"test_paths": ["tests/test_expenses.py"], "impl_paths": ["expenses.py"],
         "selector": "tests/test_expenses.py"},
        profiles_dir=REPO / "profiles",
        convention=_shipped_convention("_example.yaml"))
    junit = tmp_path / "junit.xml"
    env = {key: value for key, value in os.environ.items()
           if key not in ("PYTHONPATH", "PYTEST_ADDOPTS")}
    env["TOMSQUAD_JUNIT"] = str(junit)

    ran = subprocess.run(["sh", "-c", command], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=120)

    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert 'tests="1"' in junit.read_text(encoding="utf-8")


def test_a_new_test_that_cannot_be_collected_does_not_stop_the_existing_ones(tmp_path):
    """The red run of a Task that adds a test file to a project with tests.

    The new file imports a module that does not exist yet, so pytest cannot
    collect it. Without `--continue-on-collection-errors` that one error ends
    the whole run ("1 test, 1 error") and the tests the project already had
    never run — the red run then says nothing about them. With it the report
    holds the error *and* the existing tests' results.
    """
    import os
    import subprocess

    command = _shipped_convention("_example.yaml")["command"].replace(
        "{selector}", "tests")
    (tmp_path / "shop.py").write_text("def price():\n    return 3\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_shop.py").write_text(
        "import shop\n\n\ndef test_price():\n    assert shop.price() == 3\n",
        encoding="utf-8")
    (tmp_path / "tests" / "test_discount.py").write_text(
        "import discount\n\n\ndef test_discount():\n    assert discount.rate() == 1\n",
        encoding="utf-8")
    junit = tmp_path / "junit.xml"
    env = {key: value for key, value in os.environ.items()
           if key not in ("PYTHONPATH", "PYTEST_ADDOPTS")}
    env["TOMSQUAD_JUNIT"] = str(junit)

    ran = subprocess.run(["sh", "-c", command], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=120)

    report = junit.read_text(encoding="utf-8")
    assert ran.returncode != 0
    assert 'errors="1"' in report and 'tests="2"' in report, report[:300]
    assert 'name="test_price"' in report
