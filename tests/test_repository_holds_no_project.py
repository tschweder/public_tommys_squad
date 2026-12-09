"""tests/test_repository_holds_no_project.py — the repository holds no project.

A deployment's projects grow in the deployment, never in this repository. What
the repository commits is the template, the worked example of a case and of an
overlay, and the two rigs the product's own commands build in: ``smoke`` (the
release's smoke Task) and ``proof`` (the end-to-end proof's sandbox). Anything
else under these directories is a project somebody's deployment owns, and a
recipient of this repository would be handed it.

These read the tracked files — ``git ls-files`` — so a file a deployment wrote
into its own checkout can neither pass nor fail them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import cases, projects  # noqa: E402

#: The project files the repository commits: the template and the two rigs.
COMMITTED_PROJECTS = ("_example.yaml", "proof.yaml", "smoke.yaml")
#: The rigs' own slugs, as their files declare them.
RIG_SLUGS = ("proof", "release-smoke")

EXAMPLE_CASE = REPO / "config" / "cases" / "_example.yaml"


def tracked(prefix: str) -> list[str]:
    """Every tracked path under ``prefix``, or a skip where Git cannot answer."""
    listing = subprocess.run(["git", "ls-files", "--", prefix], cwd=REPO,
                             capture_output=True, text=True)
    if listing.returncode != 0:
        pytest.skip(f"git ls-files could not run here: {listing.stderr.strip()}")
    return sorted(line for line in listing.stdout.splitlines() if line)


# --- The cases, their projects and their overlays -------------------------------


def test_the_repository_commits_the_template_and_the_two_rigs_and_no_other_project():
    names = [Path(path).name for path in tracked("config/projects")]

    assert names == sorted(COMMITTED_PROJECTS), names


def test_the_two_rigs_load_under_their_own_slugs():
    loaded = projects.load_all(REPO / "config" / "projects")

    assert sorted(project["slug"] for project in loaded) == sorted(RIG_SLUGS)


def test_the_repository_names_no_case_of_its_own():
    """``load_all`` skips the template, so a repository with no case answers []."""
    assert cases.load_all(REPO / "config" / "cases") == []
    assert tracked("config/cases") == ["config/cases/_example.yaml",
                                       "config/cases/example-case/issue.md"]


def test_the_example_case_is_one_the_loader_accepts_and_its_files_exist():
    """A template nobody can load teaches the wrong shape: the example is a
    whole case — manifest, issue text and overlay — the loader reads as it is."""
    case = cases.load_case(EXAMPLE_CASE)

    assert case["slug"] == "example-case"
    assert (REPO / case["issue"]).read_text(encoding="utf-8").strip()
    assert (REPO / case["overlay"]).is_file(), case["overlay"]
    assert "$TOMSQUAD_JUNIT" in case["test_command"]


def test_the_only_overlay_the_repository_ships_is_the_example():
    # The example twice: as it builds with an index, and as it builds with
    # no network from its own wheels (docs/LOCAL.md). Its wheels are never
    # committed — scripts/wheelhouse.py fetches them where they are needed.
    assert tracked("docker/worker/overlays") == [
        "docker/worker/overlays/example-offline.Dockerfile",
        "docker/worker/overlays/example.Dockerfile",
        "docker/worker/overlays/example/requirements.txt",
    ]


def test_no_committed_project_names_an_overlay_or_a_case():
    for name in COMMITTED_PROJECTS:
        data = yaml.safe_load(
            (REPO / "config" / "projects" / name).read_text(encoding="utf-8"))
        assert data.get("worker_image") is None, name
        assert data.get("repo_origin") != "imported", name


# --- The Planner benchmark asks about the proof rig -----------------------------


# --- A deployment's projects and endpoints live in the deployment ---------------

#: Where a deployment keeps what it grows, beside the checkout (studio rule:
#: secrets and state live in ``<product>.deploy/``). Compose names it the way it
#: already names the deployment's ``.env``.
DEPLOYMENT = "../tommys_squad.deploy"
PROJECTS_MOUNT = f"{DEPLOYMENT}/projects:/srv/config/projects"
ENDPOINTS_MOUNT = f"{DEPLOYMENT}/endpoints:/srv/profiles/endpoints"
SHIPPED_MOUNT = "./config/projects:/srv/shipped/projects:ro"

#: Which services read the project files, and which of them may write one. The
#: panel writes what a person creates or saves; the bootstrap
#: installs a rig the deployment does not have yet; everyone else reads.
PROJECT_WRITERS = ("bootstrap", "panel")
PROJECT_READERS = ("builder", "cli", "tph")
#: Which services read the Endpoint Settings, and the one that writes them.
ENDPOINT_WRITERS = ("panel",)
ENDPOINT_READERS = ("builder", "tph")


def _volumes(name: str) -> list:
    compose = yaml.safe_load(
        (REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"][name].get("volumes", [])


@pytest.mark.parametrize("name", PROJECT_WRITERS)
def test_a_writer_mounts_the_deployments_projects_read_write(name):
    assert PROJECTS_MOUNT in _volumes(name), name


@pytest.mark.parametrize("name", PROJECT_READERS)
def test_a_reader_mounts_the_deployments_projects_read_only(name):
    assert f"{PROJECTS_MOUNT}:ro" in _volumes(name), name


def test_every_service_that_reads_config_reads_the_deployments_projects():
    """A service that mounts ``config/`` and not the deployment's projects would
    read the repository's three files and call them the deployment's."""
    compose = yaml.safe_load(
        (REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        mounts = [m for m in service.get("volumes", []) if isinstance(m, str)]
        if any(m.startswith("./config:/srv/config") for m in mounts):
            assert any(m.startswith(PROJECTS_MOUNT) for m in mounts), name


def test_only_the_bootstrap_and_the_panel_see_what_the_repository_ships():
    """The bootstrap reads the rigs it installs there, and the panel reads the
    template New project is created from — a deployment's own folder holds no
    template, because a template is not a rig. Both read-only, and nobody else."""
    assert SHIPPED_MOUNT in _volumes("bootstrap")
    assert SHIPPED_MOUNT in _volumes("panel")
    compose = yaml.safe_load(
        (REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    others = [name for name, service in compose["services"].items()
              if name not in ("bootstrap", "panel")
              and any("/srv/shipped" in str(m) for m in service.get("volumes", []))]
    assert others == []
    for name in ("bootstrap", "panel"):
        shipped = [m for m in _volumes(name) if "/srv/shipped" in str(m)]
        assert shipped == [SHIPPED_MOUNT], name


@pytest.mark.parametrize("name", ENDPOINT_WRITERS)
def test_the_panel_writes_the_deployments_endpoint_settings(name):
    assert ENDPOINTS_MOUNT in _volumes(name), name


@pytest.mark.parametrize("name", ENDPOINT_READERS)
def test_a_reader_mounts_the_deployments_endpoint_settings_read_only(name):
    assert f"{ENDPOINTS_MOUNT}:ro" in _volumes(name), name


def _ignored(path: str) -> bool:
    proc = subprocess.run(["git", "-c", "safe.directory=*", "check-ignore", "-q", path],
                          cwd=REPO, capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        pytest.skip(f"git check-ignore could not run here: {proc.stderr.strip()}")
    return proc.returncode == 0


def test_a_project_or_endpoint_file_written_into_the_checkout_stays_uncommittable():
    """The files moved; the guard did not. A project file or an Endpoint Settings
    file somebody writes into the checkout by hand is still ignored, and the
    allowlist is exactly the template and the two rigs."""
    assert _ignored("config/projects/mine.yaml")
    assert _ignored("profiles/endpoints/implementer.yaml")
    for name in COMMITTED_PROJECTS:
        assert not _ignored(f"config/projects/{name}"), name
    assert not _ignored("profiles/endpoints/_example.yaml")

    allowed = sorted(
        line.strip().removeprefix("!/config/projects/")
        for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("!/config/projects/"))
    assert allowed == sorted(COMMITTED_PROJECTS)


def test_a_committed_rig_carries_no_decision_a_deployment_makes():
    """Whether a project's source may leave the machine is the consent of the
    person whose machine it is: a committed file cannot give it, and a
    committed file names no model."""
    for name in ("proof.yaml", "smoke.yaml"):
        data = yaml.safe_load(
            (REPO / "config" / "projects" / name).read_text(encoding="utf-8"))
        assert not data.get("allow_remote_source"), name
        assert "settings" not in data, name


# --- the bootstrap installs a rig the deployment does not have ------------------

RIG = """slug: {slug}
owner: tomsquad-proof
repo: {slug}-sandbox
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""


def _rig(directory: Path, name: str, slug: str, extra: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(RIG.format(slug=slug) + extra, encoding="utf-8")
    return path


def test_install_rigs_copies_a_rig_the_deployment_does_not_have(tmp_path):
    from agentctl import bootstrap

    shipped, deployed = tmp_path / "shipped", tmp_path / "deployed"
    source = _rig(shipped, "proof.yaml", "proof")
    _rig(shipped, "_example.yaml", "example")

    installed = bootstrap.install_rigs(shipped, deployed)

    assert installed == ["proof"]
    assert (deployed / "proof.yaml").read_bytes() == source.read_bytes()
    assert not (deployed / "_example.yaml").exists(), "a template is not a rig"


def test_install_rigs_never_touches_a_file_the_deployment_already_has(tmp_path):
    """The deployment's copy is where its consent and its settings live: a
    second bootstrap, or a newer shipped file, must not write over them."""
    from agentctl import bootstrap

    shipped, deployed = tmp_path / "shipped", tmp_path / "deployed"
    _rig(shipped, "proof.yaml", "proof")
    mine = _rig(deployed, "proof.yaml", "proof", "allow_remote_source: true\n")
    before = mine.read_bytes()

    assert bootstrap.install_rigs(shipped, deployed) == []
    assert mine.read_bytes() == before


def test_install_rigs_knows_a_rig_by_its_slug_and_not_its_file_name(tmp_path):
    """``smoke.yaml`` declares ``release-smoke``: a deployment that keeps that
    project under another name has it, and gets no second file for one slug."""
    from agentctl import bootstrap

    shipped, deployed = tmp_path / "shipped", tmp_path / "deployed"
    _rig(shipped, "smoke.yaml", "release-smoke")
    _rig(deployed, "release-smoke.yaml", "release-smoke")

    assert bootstrap.install_rigs(shipped, deployed) == []
    assert sorted(p.name for p in deployed.iterdir()) == ["release-smoke.yaml"]


def test_install_rigs_does_nothing_without_a_shipped_directory_or_on_itself(tmp_path):
    """A tree run without the mount (a test, an old layout) has its projects in
    the one directory: there is nothing to install and nothing to copy onto itself."""
    from agentctl import bootstrap

    deployed = tmp_path / "deployed"
    _rig(deployed, "proof.yaml", "proof")

    assert bootstrap.install_rigs(tmp_path / "absent", deployed) == []
    assert bootstrap.install_rigs(deployed, deployed) == []
    assert sorted(p.name for p in deployed.iterdir()) == ["proof.yaml"]


def test_install_rigs_says_which_rig_it_installed(tmp_path, capsys):
    from agentctl import bootstrap

    shipped, deployed = tmp_path / "shipped", tmp_path / "deployed"
    _rig(shipped, "proof.yaml", "proof")

    bootstrap.install_rigs(shipped, deployed)

    assert "installed the rig proof" in capsys.readouterr().out
