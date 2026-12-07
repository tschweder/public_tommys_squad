"""tests/test_project_settings_file.py — the one function that edits a project file.

The panel's settings control
and the approval of a Settings Proposal both change a project through
``projects.update_project_file`` and through nothing else. These cases prove
what that function owes the file it rewrites:

- the result is a file ``load_project`` accepts — the loader ``bootstrap``
  reads every project with — or nothing is written at all;
- a save names the revision it read, and a save against a stale revision is
  refused rather than merged (the panel's stale-save rule, applied to this file);
- what the human wrote by hand survives: the comments and every key the change
  did not name are byte for byte what they were, whenever the block can be
  rewritten in place;
- a key the catalog does not declare cannot be written, whoever asks.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import projects, settings  # noqa: E402
from agentctl.projects import ProjectFileError  # noqa: E402

FILE = """# The demo project. This comment is the human's and must survive a save.
slug: demo
owner: acme
repo: demo
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []

# Maintained documentation stays off for this project.
docs:
  enabled: false
  directory: docs
allow_remote_source: false
"""


def _write(tmp_path: Path, text: str = FILE, name: str = "demo.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _revision(tmp_path) -> str:
    return projects.describe_project(tmp_path, "demo")["revision"]


def test_the_description_lists_the_file_keys_and_every_catalog_setting(tmp_path):
    _write(tmp_path)
    described = projects.describe_project(tmp_path, "demo", roles=("implementer-small",))
    assert described["slug"] == "demo" and described["file"] == "demo.yaml"
    assert len(described["revision"]) == 16
    rows = {row["key"]: row for row in described["settings"]}
    assert rows["allow_remote_source"]["value"] is False
    assert rows["allow_remote_source"]["group"] == "project"
    assert rows["concurrency_limit"]["value"] == 1
    assert rows["retries.model"]["source"] == settings.SOURCE_DEFAULT
    assert "roles.implementer-small.max_turns" in rows
    assert {entry.key for entry in settings.CATALOG if "*" not in entry.key} <= set(rows)


def test_a_save_writes_the_block_and_keeps_what_the_human_wrote(tmp_path):
    path = _write(tmp_path)
    result = projects.update_project_file(
        tmp_path, "demo", {"retries.model": 3, "sandbox.memory": "4g"},
        revision=_revision(tmp_path))
    text = path.read_text(encoding="utf-8")
    assert text.startswith(FILE), "every byte the change did not name is kept"
    assert projects.load_project(path)["settings"] == {
        "retries.model": 3, "sandbox.memory": "4g"}
    assert result["changed"] == ["retries.model", "sandbox.memory"]
    assert result["revision"] == _revision(tmp_path) != ""
    assert sorted(item.name for item in tmp_path.iterdir()) == ["demo.yaml"]


def test_a_second_save_replaces_the_block_and_none_removes_an_override(tmp_path):
    path = _write(tmp_path)
    projects.update_project_file(tmp_path, "demo", {"retries.model": 3,
                                                    "sandbox.memory": "4g"})
    projects.update_project_file(tmp_path, "demo", {"retries.model": None,
                                                    "gates.parse": False})
    assert projects.load_project(path)["settings"] == {
        "sandbox.memory": "4g", "gates.parse": False}
    assert path.read_text(encoding="utf-8").count("settings:") == 1
    projects.update_project_file(tmp_path, "demo", {"sandbox.memory": None,
                                                    "gates.parse": None})
    assert path.read_text(encoding="utf-8") == FILE, "an empty block leaves no key behind"


def test_a_file_key_is_changed_on_its_own_line(tmp_path):
    path = _write(tmp_path)
    projects.update_project_file(tmp_path, "demo", {"allow_remote_source": True,
                                                    "concurrency_limit": 2,
                                                    "max_changed_files": 12})
    loaded = projects.load_project(path)
    assert (loaded["allow_remote_source"], loaded["concurrency_limit"],
            loaded["max_changed_files"]) == (True, 2, 12)
    text = path.read_text(encoding="utf-8")
    assert "# The demo project." in text and "# Maintained documentation" in text
    assert text.count("allow_remote_source:") == 1
    projects.update_project_file(tmp_path, "demo", {"max_changed_files": None})
    assert projects.load_project(path)["max_changed_files"] is None


def test_a_stale_revision_is_refused_and_nothing_is_written(tmp_path):
    path = _write(tmp_path)
    stale = _revision(tmp_path)
    projects.update_project_file(tmp_path, "demo", {"retries.model": 3}, revision=stale)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ProjectFileError) as refused:
        projects.update_project_file(tmp_path, "demo", {"retries.model": 4},
                                     revision=stale)
    assert refused.value.status == 409 and "changed since" in str(refused.value)
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("changes, word", [
    ({"retries.model": 0}, "retries.model"),
    ({"gates.red": False}, "gates.red"),
    ({"sandbox.network": "bridge"}, "sandbox.network"),
    ({"slug": "other"}, "slug"),
    ({"owner": "someone"}, "owner"),
    ({"worker_image": "x"}, "worker_image"),
    ({"concurrency_limit": 0}, "concurrency_limit"),
    ({"allow_remote_source": "yes"}, "allow_remote_source"),
    ({}, "no change"),
])
def test_a_refused_change_names_its_key_and_leaves_the_file_alone(tmp_path, changes, word):
    path = _write(tmp_path)
    with pytest.raises(ProjectFileError) as refused:
        projects.update_project_file(tmp_path, "demo", changes)
    assert word in str(refused.value)
    assert refused.value.status == 400
    assert path.read_text(encoding="utf-8") == FILE
    assert sorted(item.name for item in tmp_path.iterdir()) == ["demo.yaml"]


def test_every_problem_of_one_save_is_named_at_once(tmp_path):
    _write(tmp_path)
    with pytest.raises(ProjectFileError) as refused:
        projects.update_project_file(tmp_path, "demo", {
            "retries.model": 0, "sandbox.cpus": "lots", "gates.red": False})
    assert len(refused.value.problems) == 3


def test_a_project_that_has_no_file_is_a_404(tmp_path):
    with pytest.raises(ProjectFileError) as refused:
        projects.update_project_file(tmp_path, "demo", {"retries.model": 3})
    assert refused.value.status == 404
    with pytest.raises(ProjectFileError) as refused:
        projects.describe_project(tmp_path, "demo")
    assert refused.value.status == 404


def test_a_file_named_differently_from_its_slug_is_found_and_kept_in_place(tmp_path):
    path = _write(tmp_path, name="hand-written.yaml")
    projects.update_project_file(tmp_path, "demo", {"allow_remote_source": True})
    assert projects.load_project(path)["allow_remote_source"] is True
    assert projects.allows_remote_source("demo", tmp_path) is True
    assert sorted(item.name for item in tmp_path.iterdir()) == ["hand-written.yaml"]


def test_a_block_that_cannot_be_rewritten_in_place_is_rewritten_whole(tmp_path):
    """A comment at column 0 inside the block hides its end from a line edit.

    The save must still be correct: the file is then written from the parsed
    document — the comments are lost and the values are right — rather than
    left half-edited or refused.
    """
    awkward = FILE + "settings:\n  retries:\n# a comment in an awkward place\n    model: 3\n"
    path = _write(tmp_path, awkward)
    assert projects.load_project(path)["settings"] == {"retries.model": 3}
    projects.update_project_file(tmp_path, "demo", {"retries.model": 4,
                                                    "sandbox.pids": 256})
    loaded = projects.load_project(path)
    assert loaded["settings"] == {"retries.model": 4, "sandbox.pids": 256}
    assert loaded["docs"] == {"enabled": False, "directory": "docs"}


def test_guidance_text_and_a_projects_own_gates_round_trip(tmp_path):
    path = _write(tmp_path)
    guidance = "Use pnpm, never npm.\nKeep handlers under 40 lines: split early."
    checks = [{"name": "lint", "stage": "implementation",
               "command": "ruff check . && echo \"ok: done\"", "timeout": 120}]
    projects.update_project_file(tmp_path, "demo", {
        "roles.implementer-small.instructions": guidance, "gates.checks": checks})
    loaded = projects.load_project(path)["settings"]
    assert loaded["roles.implementer-small.instructions"] == guidance
    assert loaded["gates.checks"] == checks
