"""tests/test_new_project_sections.py — documentation and the model, on for a new project.

A project created from now on carries ``docs.enabled: true`` and
``architecture.enabled: true`` with a default ``architecture.path``, written
into its project file at creation by one function, whatever the template it
was made from says. An absent section still means "not opted in", so a project
file that has neither reads exactly as it always did.

Both are switches of the project's settings: the one function that edits a
project file turns each off and on again, through the loader the project file
is read with, and keeps the model's path while the model is off.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import projects  # noqa: E402
from agentctl.projects import ProjectFileError  # noqa: E402

TEMPLATE = REPO / "config" / "projects" / "_example.yaml"

EXISTING = """# A project made before this change. Its comments are the human's.
slug: demo
owner: acme
repo: demo
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
allow_remote_source: false
"""


def _form(**overrides) -> dict:
    body = {"slug": "my-app", "owner": "acme", "repo": "my-app",
            "default_branch": "main"}
    body.update(overrides)
    return body


def _directory(tmp_path, template: str | None = None) -> Path:
    directory = tmp_path / "projects"
    directory.mkdir()
    (directory / projects.TEMPLATE_NAME).write_text(
        template if template is not None else TEMPLATE.read_text(encoding="utf-8"),
        encoding="utf-8")
    return directory


# --- creation -----------------------------------------------------------------------


def test_a_newly_created_project_file_carries_both_sections_enabled(tmp_path):
    directory = _directory(tmp_path)

    written = projects.create_project_file(directory, _form())

    loaded = projects.load_project(written["path"])
    assert loaded["docs"] == {"enabled": True, "directory": projects.DEFAULT_DOCS_DIR}
    assert loaded["architecture"] == {"enabled": True,
                                      "path": projects.DEFAULT_ARCHITECTURE_PATH}
    # Written into the file itself, so the file says what the project runs under.
    raw = yaml.safe_load(written["path"].read_text(encoding="utf-8"))
    assert raw["docs"]["enabled"] is True
    assert raw["architecture"] == {"enabled": True,
                                   "path": projects.DEFAULT_ARCHITECTURE_PATH}


def test_a_template_that_switches_them_off_does_not_switch_off_a_new_project(tmp_path):
    """One function writes the two sections for every creation, so a
    deployment's own template cannot leave a new project without them."""
    off = TEMPLATE.read_text(encoding="utf-8")
    assert "docs:\n  enabled: false" in off and "architecture:\n  enabled: false" in off
    directory = _directory(tmp_path, off)

    loaded = projects.load_project(
        projects.create_project_file(directory, _form())["path"])

    assert loaded["docs"]["enabled"] is True
    assert loaded["architecture"]["enabled"] is True


def test_a_template_that_names_its_own_places_keeps_them(tmp_path):
    template = yaml.safe_dump({
        "slug": "example", "owner": "change-me", "repo": "change-me",
        "default_branch": "main", "concurrency_limit": 1,
        "docs": {"enabled": False, "directory": "handbook"},
        "architecture": {"enabled": False, "path": "model/c4.dsl"}})
    directory = _directory(tmp_path, template)

    loaded = projects.load_project(
        projects.create_project_file(directory, _form())["path"])

    assert loaded["docs"] == {"enabled": True, "directory": "handbook"}
    assert loaded["architecture"] == {"enabled": True, "path": "model/c4.dsl"}


def test_the_sections_are_written_by_one_function():
    document = projects.new_project_sections({"slug": "x"})

    assert document["docs"] == {"enabled": True, "directory": projects.DEFAULT_DOCS_DIR}
    assert document["architecture"] == {"enabled": True,
                                        "path": projects.DEFAULT_ARCHITECTURE_PATH}
    source = (REPO / "agentctl" / "projects.py").read_text(encoding="utf-8")
    create = source.split("def create_project_file", 1)[1]
    assert "_document(" in create
    assert "new_project_sections(" in source.split("def _document", 1)[1].split(
        "def create_project_file", 1)[0]


def test_a_file_copied_by_hand_from_the_template_keeps_both_off():
    """Only a creation switches them on, because only a creation asks for the
    starter pull request that adds their files."""
    raw = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))

    assert raw["docs"]["enabled"] is False
    assert raw["architecture"] == {"enabled": False,
                                   "path": projects.DEFAULT_ARCHITECTURE_PATH}


# --- an existing project ------------------------------------------------------------


def test_an_existing_project_without_the_sections_still_reads_as_off(tmp_path):
    path = tmp_path / "demo.yaml"
    path.write_text(EXISTING, encoding="utf-8")

    loaded = projects.load_project(path)

    assert loaded["docs"] == {"enabled": False, "directory": projects.DEFAULT_DOCS_DIR}
    assert loaded["architecture"] == {"enabled": False, "path": None}
    assert projects.DEFAULT_ARCHITECTURE_PATH not in projects.protected_paths(loaded)


# --- the switches -------------------------------------------------------------------


def _existing(tmp_path, text=EXISTING) -> Path:
    path = tmp_path / "demo.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_settings_list_both_switches_with_their_values(tmp_path):
    _existing(tmp_path)

    rows = {row["key"]: row for row in
            projects.describe_project(tmp_path, "demo")["settings"]}

    for key in ("docs.enabled", "architecture.enabled"):
        assert rows[key]["kind"] == "bool"
        assert rows[key]["group"] == projects.SETTINGS_GROUP_PROJECT
        assert rows[key]["value"] is False and rows[key]["source"] == "default"


@pytest.mark.parametrize("key, section", [("docs.enabled", "docs"),
                                          ("architecture.enabled", "architecture")])
def test_each_switch_turns_its_section_on_and_off_again(tmp_path, key, section):
    path = _existing(tmp_path)

    projects.update_project_file(tmp_path, "demo", {key: True})
    assert projects.load_project(path)[section]["enabled"] is True
    rows = {row["key"]: row for row in
            projects.describe_project(tmp_path, "demo")["settings"]}
    assert rows[key]["value"] is True and rows[key]["source"] == "project"

    projects.update_project_file(tmp_path, "demo", {key: False})
    assert projects.load_project(path)[section]["enabled"] is False

    projects.update_project_file(tmp_path, "demo", {key: True})
    assert projects.load_project(path)[section]["enabled"] is True
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# A project made before this change.")
    assert text.count(f"{section}:") == 1


def test_switching_the_model_on_names_the_default_path(tmp_path):
    path = _existing(tmp_path)

    projects.update_project_file(tmp_path, "demo", {"architecture.enabled": True})

    loaded = projects.load_project(path)
    assert loaded["architecture"] == {"enabled": True,
                                      "path": projects.DEFAULT_ARCHITECTURE_PATH}
    assert projects.DEFAULT_ARCHITECTURE_PATH in projects.protected_paths(loaded)


def test_the_models_path_survives_switching_it_off_and_on(tmp_path):
    path = _existing(tmp_path, EXISTING + "architecture:\n  enabled: true\n"
                                          "  path: model/c4.dsl\n"
                                          "docs:\n  enabled: true\n"
                                          "  directory: handbook\n")

    projects.update_project_file(tmp_path, "demo", {"architecture.enabled": False,
                                                    "docs.enabled": False})
    off = projects.load_project(path)
    assert off["architecture"] == {"enabled": False, "path": None}
    assert off["docs"] == {"enabled": False, "directory": "handbook"}
    assert "model/c4.dsl" in path.read_text(encoding="utf-8")

    projects.update_project_file(tmp_path, "demo", {"architecture.enabled": True,
                                                    "docs.enabled": True})
    on = projects.load_project(path)
    assert on["architecture"] == {"enabled": True, "path": "model/c4.dsl"}
    assert on["docs"] == {"enabled": True, "directory": "handbook"}


@pytest.mark.parametrize("value", ["on", 1, None, []])
def test_a_switch_is_true_or_false_and_nothing_else(tmp_path, value):
    path = _existing(tmp_path)
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ProjectFileError) as refused:
        projects.update_project_file(tmp_path, "demo", {"docs.enabled": value})

    assert "docs.enabled" in str(refused.value)
    assert path.read_text(encoding="utf-8") == before
    with pytest.raises(ProjectFileError):
        projects.check_change("architecture.enabled", value)
    assert projects.check_change("architecture.enabled", False) is False


def test_the_rest_of_either_section_is_still_changed_by_hand(tmp_path):
    _existing(tmp_path)

    for key in ("docs", "architecture", "docs.directory", "architecture.path"):
        with pytest.raises(ProjectFileError):
            projects.update_project_file(tmp_path, "demo", {key: "elsewhere"})
