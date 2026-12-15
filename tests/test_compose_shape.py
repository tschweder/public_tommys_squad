"""tests/test_compose_shape.py — the shape of the Compose file.

Asserts the deployment's packaging shape with ``yaml.safe_load`` — no Docker
daemon needed. Every packaging change adds one function per service it
changes.

The one exception is the last function: it boots the ``searxng`` service
on a throwaway network for real, so it carries the ``docker`` tier.
"""

import json
import os
import posixpath
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _support import requires_docker  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def load_compose() -> dict:
    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def ignored(path: str) -> bool:
    """Whether git ignores ``path``; the deployment files that must not land."""
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "check-ignore", "-q", path],
        cwd=REPO, capture_output=True)
    assert proc.returncode in (0, 1), proc.stderr.decode("utf-8", "replace")
    return proc.returncode == 0


def instructions(path: str) -> list[str]:
    """A Dockerfile's instructions, comments and blank lines removed."""
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines
            if line.strip() and not line.strip().startswith("#")]


def pip_runs(path: str) -> list[str]:
    """Every ``RUN pip install`` of a Dockerfile, continuations included."""
    text = (REPO / path).read_text(encoding="utf-8")
    return re.findall(r"RUN pip install[^\n]*(?:\\\n[^\n]*)*", text)


def mount_parts(mount) -> tuple[str, str, str]:
    """A volume entry as ``(source, target, mode)``, in either Compose syntax.

    Most of this file reads the short ``source:target:ro`` form; the
    deployment file's mount is declared in the long form, because a short bind mount
    creates a missing source path as a *directory* on the host. One helper reads
    both, so neither form has to be special-cased at each assertion.
    """
    if isinstance(mount, dict):
        return (mount["source"], mount["target"],
                "ro" if mount.get("read_only") else "rw")
    parts = mount.rsplit(":", 2)
    if len(parts) == 3 and parts[2] in ("ro", "rw"):
        return parts[0], parts[1], parts[2]
    source, _, target = mount.partition(":")
    return source, target, "rw"


def test_postgres_service():
    compose = load_compose()
    postgres = compose["services"]["postgres"]
    assert "ports" not in postgres
    assert "profiles" not in postgres
    assert postgres["image"].startswith("postgres:")
    assert "pgdata:/var/lib/postgresql/data" in postgres["volumes"]
    assert compose["volumes"]["pgdata"]["name"] == "tomsquad-pgdata"


def test_postgres_healthcheck():
    compose = load_compose()
    test = compose["services"]["postgres"]["healthcheck"]["test"]
    assert any("pg_isready" in str(part) for part in test)


def test_check_service():
    compose = load_compose()
    check = compose["services"]["check"]
    assert check["profiles"] == ["tools"]
    assert check["entrypoint"] == ["sh", "-c"]
    assert "ports" not in check
    assert check["depends_on"]["postgres"]["condition"] == "service_healthy"


def test_builder_service():
    compose = load_compose()
    builder = compose["services"]["builder"]
    assert "ports" not in builder
    assert "profiles" not in builder
    assert builder["restart"] == "unless-stopped"
    assert builder["image"] == "tomsquad-app:latest"
    assert builder["build"]["dockerfile"] == "docker/app/Dockerfile"
    assert builder["command"] == ["python3", "-m", "agentctl", "run"]
    assert builder["depends_on"]["postgres"]["condition"] == "service_healthy"
    # The builder also joins the internal network the `structurizr`
    # service sits on, and still the tomsquad network.
    assert builder["networks"] == ["tomsquad", "tomsquad-arch"]
    mounts = builder["volumes"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in mounts
    assert "builder-data:/var/lib/tomsquad" in mounts
    assert "secrets:/run/tomsquad/secrets:ro" in mounts
    assert "./config:/srv/config:ro" in mounts
    assert "./profiles:/srv/profiles:ro" in mounts
    # A profile's `system_prompt` is a path under the repository root, so
    # an approved custom prompt (`prompts/<name>.md`) reaches the Worker here.
    assert "./prompts:/srv/prompts:ro" in mounts
    for mount in mounts:  # no repository bind mount, no other host bind
        source = mount.split(":")[0]
        assert source in ("/var/run/docker.sock", "builder-data", "secrets",
                          "./config", "./profiles", "./prompts",
                          # The deployment's own projects and Endpoint
                          # Settings, read-only, from the folder beside the
                          # checkout — not the repository, and not a new host.
                          "../tommys_squad.deploy/projects",
                          "../tommys_squad.deploy/endpoints",
                          # Where the owner may keep the key Evidence Packages
                          # are signed with; the builder only ever reads it.
                          "../tommys_squad.deploy/evidence-keys")
    assert ("../tommys_squad.deploy/evidence-keys:/run/tomsquad/evidence-keys:ro"
            in mounts)
    for name, value in builder["environment"].items():  # no literal secret value
        assert value.startswith("${") or name == "POSTGRES_HOST"
    assert compose["volumes"]["builder-data"]["name"] == "tomsquad-builder-data"
    assert compose["volumes"]["secrets"]["name"] == "tomsquad-secrets"


def test_panel_service():
    compose = load_compose()
    panel = compose["services"]["panel"]
    assert panel["restart"] == "unless-stopped"
    assert panel["image"] == "tomsquad-app:latest"
    assert panel["build"]["dockerfile"] == "docker/app/Dockerfile"
    assert panel["command"] == ["python3", "-m", "planner_panel"]
    assert panel["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert panel["networks"] == ["tomsquad"]
    # the whole exposure decision: one port entry, loopback by default
    ports = panel["ports"]
    assert len(ports) == 1
    assert ports[0].startswith("${PANEL_PUBLISH:-127.0.0.1}:")
    env = panel["environment"]
    assert env["PANEL_BIND"] == "0.0.0.0"  # inside the container, all interfaces
    assert env["PANEL_PASSWORD"].startswith("${PANEL_PASSWORD:?")
    assert env["PANEL_DB_PASSWORD"].startswith("${PANEL_DB_PASSWORD:?")
    assert env["POSTGRES_DB"].startswith("${POSTGRES_DB:?")
    assert env["FORGEJO_ROOT_URL"].startswith("${FORGEJO_ROOT_URL:?")
    assert env["AGENTCTL_DEBUG_ROOT"] == "/var/lib/tomsquad/debug"
    mounts = panel["volumes"]
    assert "builder-data:/var/lib/tomsquad:ro" in mounts  # read-only
    assert "./profiles:/srv/profiles" in mounts
    # The approval writes a profile and its prompt together, so the panel
    # is `prompts/`'s only writer and the builder and TPH read the same files.
    assert "./prompts:/srv/prompts" in mounts
    # Read-write for `config/projects/<slug>.yaml` alone — the
    # New and Delete project controls. Every other service reads `config/`.
    assert "./config:/srv/config" in mounts
    assert "./config/projects:/srv/shipped/projects:ro" in mounts
    for mount in mounts:  # no Docker socket, no other host bind
        assert "docker.sock" not in mount
        assert mount.split(":")[0] in ("builder-data", "./profiles", "./prompts",
                                       "./config",
                                       # The shipped project files, read-only:
                                       # New project reads its template there.
                                       "./config/projects",
                                       # The deployment's own projects
                                       # and Endpoint Settings, which the panel
                                       # writes beside the checkout.
                                       "../tommys_squad.deploy/projects",
                                       "../tommys_squad.deploy/endpoints",
                                       # The deploy record: requests the
                                       # panel files and the runner's record
                                       # it reads. The targets file beside it
                                       # is not mounted.
                                       "../tommys_squad.deploy/deploys",
                                       # The approved Planner skills the
                                       # panel alone writes, and the Manager
                                       # Repo's skills it only reads.
                                       "tomsquad-skills", "./.agents/skills")
    assert "../tommys_squad.deploy/deploys:/srv/deploys" in mounts
    assert not any("deploy-targets" in mount for mount in mounts)


def test_panel_owns_the_planner_skills_volume_and_reads_the_manager_skills():
    """The panel writes the approved Planner skills.

    The volume TPH mounts read-only is mounted read-write by the panel and by
    no other service, and the Manager Repo's own skills — the reserved names a
    proposal is validated against — are read-only to it.
    """
    compose = load_compose()
    panel = compose["services"]["panel"]
    mounts = panel["volumes"]
    assert "tomsquad-skills:/srv/skills/planner" in mounts      # read-write
    assert "./.agents/skills:/srv/skills/manager:ro" in mounts  # read-only
    writers = [name for name, service in compose["services"].items()
               for mount in service.get("volumes") or []
               if mount_parts(mount)[0] == "tomsquad-skills"
               and mount_parts(mount)[2] != "ro"]
    assert writers == ["panel"]


def test_forgejo_service():
    compose = load_compose()
    forgejo = compose["services"]["forgejo"]
    ports = forgejo["ports"]
    assert len(ports) == 1
    assert ports[0].startswith("${FORGEJO_PUBLISH:-127.0.0.1}:")
    env = forgejo["environment"]
    assert env["GITEA__security__INSTALL_LOCK"] == "true"
    assert env["GITEA__server__ROOT_URL"].startswith("${FORGEJO_ROOT_URL:?")
    assert env["GITEA__server__DOMAIN"].startswith("${FORGEJO_DOMAIN:?")
    assert "healthcheck" in forgejo


def test_forgejo_admin_service():
    compose = load_compose()
    admin = compose["services"]["forgejo-admin"]
    assert "profiles" not in admin
    assert admin["image"] == compose["services"]["forgejo"]["image"]
    assert admin["user"] == "1000:1000"
    assert admin["restart"] == "no"
    assert "./forgejo-data:/data" in admin["volumes"]
    assert admin["depends_on"] == {"forgejo": {"condition": "service_healthy"}}
    for name in ("FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD", "FORGEJO_ADMIN_EMAIL"):
        assert admin["environment"][name].startswith("${" + name + ":?")
    command = " ".join(admin["command"])
    assert "--admin" in command
    assert "--must-change-password=false" in command


def test_bootstrap_service():
    compose = load_compose()
    bootstrap = compose["services"]["bootstrap"]
    assert "profiles" not in bootstrap
    assert bootstrap["image"] == "tomsquad-app:latest"
    assert bootstrap["command"] == ["python3", "-m", "agentctl.bootstrap"]
    assert bootstrap["restart"] == "no"
    assert bootstrap["networks"] == ["tomsquad"]
    env = bootstrap["environment"]
    for name in ("POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
                 "BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD",
                 "FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD", "FORGEJO_BOT_USER",
                 "FORGEJO_ROOT_URL"):
        assert name in env, f"bootstrap needs {name}"
        assert env[name].startswith("${") or name == "POSTGRES_HOST"
    for name in ("POSTGRES_PASSWORD", "POSTGRES_DB", "POSTGRES_USER",
                 "BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD",
                 "FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD"):
        assert env[name].startswith("${" + name + ":?"), f"{name} is ':'?'-required"
    mounts = bootstrap["volumes"]
    assert "secrets:/run/tomsquad/secrets" in mounts
    assert "./config:/srv/config:ro" in mounts
    for mount in mounts:
        assert "docker.sock" not in mount
    assert bootstrap["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert bootstrap["depends_on"]["forgejo-admin"]["condition"] == "service_completed_successfully"


def test_builder_and_panel_run_after_bootstrap():
    compose = load_compose()
    for name in ("builder", "panel"):
        assert compose["services"][name]["depends_on"]["bootstrap"] == {
            "condition": "service_completed_successfully"}


def test_cli_service():
    """The human's merge tool, in the `tools` profile.

    It carries the human's token per run (``-e FORGEJO_USER_TOKEN``), never a
    stored one: no secrets volume, no bot credential, no Docker socket,
    and the panel's database role to read the queue.
    """
    compose = load_compose()
    cli = compose["services"]["cli"]
    assert cli["profiles"] == ["tools"]
    assert cli["image"] == "tomsquad-app:latest"
    assert cli["entrypoint"] == ["python3", "-m", "agentctl"]
    assert "ports" not in cli
    assert "build" not in cli
    assert cli["networks"] == ["tomsquad"]
    assert cli["depends_on"]["postgres"]["condition"] == "service_healthy"
    env = cli["environment"]
    for name in ("POSTGRES_HOST", "POSTGRES_DB", "PANEL_DB_PASSWORD", "FORGEJO_ROOT_URL"):
        assert name in env, f"cli needs {name}"
    assert "FORGEJO_USER_TOKEN" not in env  # the human passes it per run
    assert "FORGEJO_BOT_USER" not in env
    mounts = cli["volumes"]
    # `config/` and, over its `projects/`, the deployment's own project files.
    assert mounts == ["./config:/srv/config:ro",
                      "../tommys_squad.deploy/projects:/srv/config/projects:ro"]
    for mount in mounts:
        assert "docker.sock" not in mount
        assert "secrets" not in mount


def test_the_cli_service_needs_no_docker_socket():
    """The `cli` service holds no Docker socket.

    The Task actions and the merge guard run here, and none of them starts a
    container; the release command is its own service (`test_release_service`
    below), because reading the images and bringing the stack up needs the
    daemon. The service stays what it was: no socket, no writable mount,
    no stored credential, and no way to start a container of its own.
    """
    compose = load_compose()
    cli = compose["services"]["cli"]
    assert "docker.sock" not in yaml.safe_dump(cli), "the cli must hold no Docker socket"
    assert not cli.get("secrets"), "no stored secret reaches the cli"
    assert not cli.get("env_file"), "no provider key or stored credential reaches the cli"
    for mount in cli.get("volumes") or []:
        assert "docker.sock" not in mount, mount
        assert mount.endswith(":ro"), f"{mount} is writable by the human's tool"


def test_release_service():
    """The human's release command, in its own service.

    `plan` reads the images on the machine and `apply` starts the stack on the
    manifest's images; both need the daemon. So this is the one tools-profile
    service that holds the socket, and it sees the checkout at the path it has on
    the host — otherwise Compose would resolve the stack's own relative bind
    mounts against a container path that does not exist on the host.
    It starts nothing on its own: it runs only when a person asks.
    """
    compose = load_compose()
    service = compose["services"]["release"]
    assert service["profiles"] == ["tools"]
    assert service["image"] == "tomsquad-app:latest"
    assert service["entrypoint"] == ["python3", "-m", "agentctl"]
    assert "ports" not in service
    assert "build" not in service
    assert service["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert service["networks"] == ["tomsquad"]

    env = service["environment"]
    for name in ("POSTGRES_HOST", "POSTGRES_DB", "PANEL_DB_PASSWORD",
                 "FORGEJO_ROOT_URL", "FORGEJO_ADMIN_USER", "FORGEJO_BOT_USER",
                 "WORKER_BASE_URL", "WORKER_MODEL_ID"):
        assert name in env, f"release needs {name}"
    # The code and the compose file are the checkout being released, at the path
    # the host has it: the project directory Compose resolves relative mounts from.
    assert env["PYTHONPATH"] == "${PWD:?run the release from the repository root}"
    assert service["working_dir"] == "${PWD:?run the release from the repository root}"

    mounts = service["volumes"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in mounts, mounts
    assert (".:${PWD:?run the release from the repository root}:ro") in mounts, mounts


def test_check_carries_the_admin_credentials():
    compose = load_compose()
    env = compose["services"]["check"]["environment"]
    assert env["FORGEJO_ADMIN_USER"] == "${FORGEJO_ADMIN_USER:?set FORGEJO_ADMIN_USER in .env}"
    assert env["FORGEJO_ADMIN_PASSWORD"].startswith("${FORGEJO_ADMIN_PASSWORD:?")


def test_tph_mounts_the_approved_planner_skills_read_only():
    """The approved Planner skills
    reach the Planner through the one volume the panel writes, mounted
    read-only — so TPH reads instructions it can never change."""
    compose = load_compose()
    assert "tomsquad-skills:/srv/skills/planner:ro" in compose["services"]["tph"]["volumes"]
    assert compose["volumes"]["tomsquad-skills"]["name"] == "tomsquad-skills"
    for name, service in compose["services"].items():
        for mount in service.get("volumes") or []:
            if mount_parts(mount)[0] != "tomsquad-skills":
                continue
            assert name in ("tph", "panel"), f"{name} mounts the approved skills"
            assert mount_parts(mount)[2] == "ro" or name == "panel"


def test_tph_service():
    """TPH runs as its own sealed
    service — the application image, its own command, the Planner's database
    role, no published port, no Docker socket, a read-only root, `prompts/`
    and `profiles/` read-only, on `tomsquad`, the `tomsquad-arch` network the
    Structurizr service is on, and the internal `research`
    network the sealed reader answers on.
    """
    compose = load_compose()
    tph = compose["services"]["tph"]
    assert "ports" not in tph
    assert "profiles" not in tph
    assert tph["restart"] == "unless-stopped"
    assert tph["image"] == "tomsquad-app:latest"
    assert tph["build"]["dockerfile"] == "docker/app/Dockerfile"
    assert tph["command"] == ["python3", "-m", "agentctl.tph"]
    assert tph["read_only"] is True
    assert tph["networks"] == ["tomsquad", "tomsquad-arch", "research"]
    assert tph["depends_on"]["postgres"] == {"condition": "service_healthy"}
    assert tph["depends_on"]["bootstrap"] == {"condition": "service_completed_successfully"}
    mounts = tph["volumes"]
    assert "./prompts:/srv/prompts:ro" in mounts
    assert "./profiles:/srv/profiles:ro" in mounts
    for mount in mounts:
        assert "docker.sock" not in mount
        assert mount.endswith(":ro"), f"{mount} is writable"
    env = tph["environment"]
    assert env["PLANNER_DB_PASSWORD"].startswith("${PLANNER_DB_PASSWORD:?")
    assert env["TPH_PANEL_TOKEN"].startswith("${TPH_PANEL_TOKEN:?")
    for name in ("POSTGRES_HOST", "POSTGRES_DB"):
        assert name in env, f"tph needs {name}"
    # The reader's address is a name on the internal network, never a
    # secret — the second committed value that is not an interpolation.
    assert env["RESEARCH_URL"].startswith("http://research:")
    for name, value in env.items():  # no literal secret value
        assert value.startswith("${") or name in ("POSTGRES_HOST", "RESEARCH_URL"), name


def test_tph_is_given_the_planners_deployment_default_from_env():
    """`tph` reads the Planner's deployment default, ``PLANNER_*``, so
    the compose file passes all three from `.env`, the way it passes
    ``WORKER_*`` to the builder. All three are optional: with them empty the
    Planner uses the Endpoint Settings saved in the panel, and the stack still
    starts.
    """
    compose = load_compose()
    env = compose["services"]["tph"]["environment"]
    for name in ("PLANNER_BASE_URL", "PLANNER_MODEL_ID", "PLANNER_API_KEY"):
        assert env.get(name) == "${" + name + ":-}", f"tph is not given {name}"


def test_the_env_example_does_not_say_tph_misses_the_planners_model():
    """The comment above ``PLANNER_*`` in `.env.example` said the compose file
    did not pass them; it does now, and the comment must not say otherwise."""
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    section = text.split("PLANNER_BASE_URL=")[0].rsplit("# ---", 1)[1]
    assert "not pass" not in section, section


def test_tph_and_the_panel_share_the_one_token():
    """TPH has no login of its own — the panel's service token
    is the one credential both sides read."""
    compose = load_compose()
    panel_env = compose["services"]["panel"]["environment"]
    tph_env = compose["services"]["tph"]["environment"]
    assert panel_env["TPH_PANEL_TOKEN"].startswith("${TPH_PANEL_TOKEN:?")
    assert panel_env["TPH_PANEL_TOKEN"] == tph_env["TPH_PANEL_TOKEN"]


def test_the_env_example_names_tph_panel_token():
    values = {}
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value
    assert values["TPH_PANEL_TOKEN"] == ""


def test_the_builder_reads_providers_env_only_when_it_exists():
    """Provider keys are an optional Compose `env_file`.

    A deployment that keeps no provider keys — the deployment default serves
    every profile — still starts, so the file is optional, and exactly two
    services read it: the builder, which sends a probe and a Worker's request,
    and `tph`, which resolves the Planner's provider key by name.
    No other service holds a provider key.
    """
    compose = load_compose()
    readers = ("builder", "tph")
    for name in readers:
        assert compose["services"][name]["env_file"] == \
            [{"path": "providers.env", "required": False}]
    for name, service in compose["services"].items():
        if name not in readers:
            assert not service.get("env_file"), f"{name} reads providers.env"


def test_the_uncommittable_deployment_files_are_ignored():
    """providers.env and profiles/endpoints/* are
    deployment values like .env; only their examples are committed."""
    assert ignored("providers.env")
    assert ignored("profiles/endpoints/implementer.yaml")
    assert ignored("profiles/endpoints/providers.yaml")
    assert ignored("profiles/endpoints/planner.yaml")
    assert not ignored("profiles/endpoints/_example.yaml")
    assert not ignored("providers.env.example")


# --- the backup and restore inventory ------------------------
# A recovery that trusts prose loses state silently. The inventory in README.md is
# therefore checked *against the Compose file* rather than trusted: a new stateful
# volume or path cannot be added without a line saying what is in it and how it
# comes back.

BACKUP_HEADING = "## Data and backups"
RESTORE_HEADING = "### Restoring"


def readme() -> str:
    return (REPO / "README.md").read_text(encoding="utf-8")


def backup_section() -> str:
    """README's backup and restore section: its heading to the next ``## ``."""
    text = readme()
    assert BACKUP_HEADING in text, f"README has no {BACKUP_HEADING!r} section"
    section = text.split(BACKUP_HEADING, 1)[1]
    end = section.find("\n## ")
    return section[:end] if end != -1 else section


def restore_section() -> str:
    section = backup_section()
    assert RESTORE_HEADING in section, (
        "the inventory has no ordered restore procedure: it needs the "
        "steps that put every store back, not only a list of what to copy")
    return section.split(RESTORE_HEADING, 1)[1]


def inventory_rows() -> list[list[str]]:
    """The inventory table's data rows, as cells, header row dropped."""
    rows = []
    for line in backup_section().splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue  # the |---|---| separator
        rows.append(cells)
    assert len(rows) >= 2, f"the inventory table has no data rows: {rows}"
    return rows[1:]


def store_key(token: str) -> str:
    """One spelling for a store: no backticks, no ``./``, no trailing slash."""
    return token.strip().strip("`").strip().removeprefix("./").rstrip("/")


def inventory_stores() -> set[str]:
    """Every store the inventory names, from the backticks in its first column.

    A store is named in the first column of its own row; the rows that name more
    than one thing name them all, and each of them has to come back.
    """
    return {store_key(token) for row in inventory_rows()
            for token in re.findall(r"`([^`]+)`", row[0])}


def tracked(path: str) -> bool:
    """Whether Git tracks anything under ``path`` — a committed path is not state."""
    proc = subprocess.run(["git", "-c", "safe.directory=*", "ls-files", "--", path],
                          cwd=REPO, capture_output=True, text=True)
    assert proc.returncode in (0, 128), proc.stderr
    return proc.returncode == 0 and bool(proc.stdout.strip())


def stores_the_compose_file_keeps(compose: dict) -> dict[str, str]:
    """Every place the Compose file says the deployment keeps state, derived.

    Nothing here is a hand-written list, so a store added to the file appears
    here without an edit to this test, and its absence from README.md fails:

    - every **named volume**, by the name Docker gives it, from Compose's own
      ``volumes:`` block;
    - every **host path the deployment writes**: a bind mount over a service
      ``docker compose up -d`` starts — never one in the ``tools`` profile, which
      the human runs by hand and whose ``check`` mount is the repository itself —
      that is not read-only everywhere it appears or is not a committed path (a
      committed read-only path is configuration, and Git is its backup);
    - every **``env_file``**, which is where the provider keys live.

    The value is why the store was derived, so a failure names what was missed.
    """
    stores: dict[str, str] = {}
    volumes = compose.get("volumes") or {}
    for key, volume in volumes.items():
        stores[store_key(volume["name"])] = f"named volume ({key})"
    mounts: dict[str, list[tuple[str, bool]]] = {}
    for name, service in compose["services"].items():
        if "tools" in (service.get("profiles") or []):
            continue
        for mount in service.get("volumes") or []:
            source, _, target = mount.partition(":")
            if source in volumes or source.endswith(".sock"):
                # A named volume, derived above, or the Docker socket: the
                # builder's accepted risk is a device to create Sandboxes with,
                # not state to back up.
                continue
            mounts.setdefault(store_key(source), []).append(
                (name, target.endswith(":ro")))
        for entry in service.get("env_file") or []:
            path = entry["path"] if isinstance(entry, dict) else entry
            stores[store_key(path)] = f"env_file ({name})"
    for store, users in mounts.items():
        if all(read_only for _, read_only in users) and tracked(store):
            continue
        stores[store] = "bind mount (" + ", ".join(n for n, _ in users) + ")"
    return stores


def test_the_inventory_names_every_store_the_compose_file_keeps():
    """The inventory is checked against the file, so a new store cannot slip in."""
    derived = stores_the_compose_file_keeps(load_compose())
    named = inventory_stores()
    missing = {store: why for store, why in derived.items() if store not in named}
    assert not missing, ("README.md's backup inventory omits "
                         + "; ".join(f"{store} ({why})"
                                     for store, why in sorted(missing.items())))


def test_the_inventory_names_the_stores_of_the_requirement():
    """The required stores, each by the name the deployment uses.

    The harness's state volume is removed from the deployment, so it is not
    one of them: an inventory of a store that no longer exists is a
    recovery step nobody can run.
    """
    required = {
        "tomsquad-pgdata": "the queue's database volume",
        "forgejo-data": "Forgejo's data",
        "tomsquad-skills": "the approved-skills volume",
        "providers.env": "the provider keys",
        "tomsquad-builder-data": "the job data",
        # The endpoints directory is the deployment's own folder now,
        # mounted over the repository's `profiles/endpoints/`.
        "../tommys_squad.deploy/endpoints": "the endpoints directory",
    }
    named = inventory_stores()
    missing = {what: store for store, what in required.items() if store not in named}
    assert not missing, f"the inventory does not name {missing}"


def test_the_restore_steps_name_every_store_in_an_order():
    """A list is not a recovery: ordered steps put every store back."""
    stores = inventory_stores()
    restore = restore_section()
    unnamed = sorted(store for store in stores if store not in restore)
    assert not unnamed, f"the restore procedure never names {unnamed}"
    numbers = [int(number) for number in re.findall(r"^(\d+)\.\s", restore, re.M)]
    assert numbers == list(range(1, len(numbers) + 1)), \
        f"the restore steps are not an ordered list: {numbers}"
    assert len(numbers) >= len(stores), \
        f"{len(stores)} stores but only {len(numbers)} restore steps"


def test_the_document_no_longer_claims_a_volume_holds_everything():
    """The old sentence was false, and a recovery that trusts it loses state."""
    text = readme()
    assert "Everything the system knows lives in two named volumes" not in text
    assert not re.search(r"everything[^.\n]{0,80}volume", text, re.IGNORECASE), \
        "README still claims a volume holds everything the system knows"


def test_a_new_stateful_store_cannot_slip_in_without_the_inventory():
    """The derivation is sensitive to a store the file did not have before.

    This is what 'the test fails if a new stateful volume or path is added
    without the inventory' means, run rather than asserted about the test.
    """
    compose = load_compose()
    compose["volumes"]["newstore"] = {"name": "tomsquad-newstore"}
    builder = compose["services"]["builder"]
    builder["volumes"].append("newstore:/var/lib/tomsquad/new")
    builder["volumes"].append("./new-state:/srv/new")
    builder["env_file"].append({"path": "new.env", "required": False})
    derived = stores_the_compose_file_keeps(compose)
    invented = {"tomsquad-newstore", "new-state", "new.env"}
    assert invented <= set(derived), f"a new store was not derived: {derived}"
    missing = {store for store in derived if store not in inventory_stores()}
    assert invented <= missing, \
        "a store added to the Compose file must fail the inventory check"


# --- the browser service -------------------------------
# A browser must run with its sandbox off as root, so it must never share a
# container with the Docker socket: that is the difference between a test failure
# and host access. These tests are that difference, stated as a shape.


def test_the_browser_service_holds_nothing_it_could_escape_with():
    """No socket, no mount, no published port — the reason the service exists.

    It also has no ``env_file`` and no ``secrets``: a browser renders whatever
    the panel serves, and a provider key or a session secret has no business in
    it.

    **This shape is also the evidence's only way out**. A mount is what a
    screenshot would ride out of the container on, and there is none, so the
    evidence leaves by stdout. A volume on this service would
    make that reason invisible; this assertion is
    what a reader would blame.
    """
    browser = load_compose()["services"]["browser"]
    assert not browser.get("volumes"), "the browser mounts nothing at all"
    assert not browser.get("ports"), "the browser publishes nothing at all"
    assert not browser.get("secrets"), "the browser holds no secret"
    assert not browser.get("env_file"), "the browser holds no provider key"
    assert "docker.sock" not in yaml.safe_dump(browser)
    assert "./" not in yaml.safe_dump(browser), "no host path in a browser service"


def test_the_docker_socket_stays_with_the_services_that_need_it():
    """One assertion about the whole file: the browser can never be added to it.

    The builder creates Sandboxes, `check` runs the Docker tier, and `release` is
    the human's own deployment command — it reads the images and starts the stack
    on a manifest's images. Three named services, and no fourth: a service that
    only renders or reads what others hold is refused the daemon.
    """
    socketed = {name for name, service in load_compose()["services"].items()
                for mount in service.get("volumes") or [] if "docker.sock" in mount}
    assert socketed == {"builder", "check", "release"}


def test_the_browser_service_is_a_service_the_human_starts_by_hand():
    """In the `tools` profile and nothing else, so `up -d` never starts it."""
    compose = load_compose()
    browser = compose["services"]["browser"]
    assert browser["profiles"] == ["tools"]
    assert "restart" not in browser, "a browser run is not a service to keep alive"
    for name, service in compose["services"].items():
        assert "browser" not in (service.get("depends_on") or {}), \
            f"{name} waits for the browser"


def test_the_browser_runs_the_application_image_plus_a_browser():
    """A fourth image built *from* the application image — never a new base.

    The driver is a check-only pin the application image already installed, so
    there is no second ``pip install`` here: this image adds a browser and
    nothing else. The base is wired declaratively through the `check` service's
    own image, so one build gets both on a machine that has neither.
    """
    browser = load_compose()["services"]["browser"]
    assert browser["build"]["dockerfile"] == "docker/browser/Dockerfile"
    assert browser["build"]["context"] == "."
    # `deps` is the cached half of the application image (docker/app/Dockerfile's
    # first stage): Chromium sits on it, so a change that edits a test does not
    # rebuild a 1+ GB layer. The repository is copied on top from `app`.
    assert browser["build"]["additional_contexts"] == {
        "app": "service:check", "deps": "service:app-deps"}
    deps = load_compose()["services"]["app-deps"]
    assert deps["build"]["target"] == "deps"
    assert deps["build"]["dockerfile"] == "docker/app/Dockerfile"
    assert load_compose()["services"]["check"]["build"]["target"] == "app"
    assert deps["profiles"] == ["tools"]
    assert load_compose()["services"]["check"]["image"] == "tomsquad-app:latest"
    assert browser["image"] != browser["build"]["additional_contexts"]["app"]

    steps = instructions("docker/browser/Dockerfile")
    bases = [step for step in steps if step.upper().startswith("FROM ")]
    assert len(bases) == 1, "one base, the application image's dependency stage"
    assert bases[0].split()[1] == "deps", bases[0]
    assert "COPY --from=app /srv /srv" in steps, "the repository comes from the app image"
    body = "\n".join(steps)
    assert "playwright install" in body
    assert "chromium" in body
    assert not [step for step in steps if step.lower().startswith("pip install")], \
        "the driver is already installed; only the browser is added"


def test_the_browser_version_is_derived_never_written_by_hand():
    """The pin is Playwright's; the Chromium it drives is what it answers with.

    A browser version written into a Dockerfile is a second thing to upgrade and
    a way to pair a driver with a browser it does not support, so the pair moves
    together: the pin is exact, and the image records what the driver installed.
    """
    dockerfile = (REPO / "docker" / "browser" / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"chromium[-=@:]\s*\d", dockerfile), \
        "no browser version is written by hand"
    assert "ms-playwright" in dockerfile, "the installed revision is recorded"


def test_no_image_but_the_browsers_installs_a_browser():
    """The one browser in this stack, in the one image built for it."""
    installers = {path.relative_to(REPO).as_posix()
                  for path in sorted((REPO / "docker").rglob("Dockerfile*"))
                  if re.search(r"playwright install|install chromium|puppeteer",
                               path.read_text(encoding="utf-8"))}
    assert installers == {"docker/browser/Dockerfile"}
    builders = {name for name, service in load_compose()["services"].items()
                if (service.get("build") or {}).get("dockerfile") == "docker/browser/Dockerfile"}
    assert builders == {"browser"}


def test_the_playwright_pin_is_check_only():
    """A test dependency can never become a runtime one.

    The application image installs the runtime pins and then the check-only pins
    in two separate invocations, so a reader can see which is which, and the
    runtime file names neither Playwright nor the check file, so no service's
    image grows a browser.
    """
    lines = [line.strip() for line
             in (REPO / "docker" / "app" / "requirements-check.txt")
             .read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.strip().startswith("#")]
    assert len(lines) == 1, f"one pin, the driver, and nothing else: {lines}"
    name, separator, version = lines[0].partition("==")
    assert (name, separator) == ("playwright", "==")
    assert version and all(part.isdigit() for part in version.split(".")), \
        f"pinned exactly, never a range or a tag: {lines[0]}"

    runtime_runs = pip_runs("docker/app/Dockerfile")
    assert any("requirements.txt" in run and "requirements-check.txt" not in run
               for run in runtime_runs), "the runtime pins in their own install"
    assert any("requirements-check.txt" in run for run in runtime_runs), \
        "the check-only pins in their own install"

    runtime = (REPO / "docker" / "app" / "requirements.txt").read_text(encoding="utf-8")
    assert "requirements-check.txt" not in runtime
    assert "playwright" not in runtime.lower()
    validate_runs = [run for run in runtime_runs
                     if "requirements-check.txt" in run and "requirements.txt" in run]
    assert validate_runs == [], "the check-only pins never ride the runtime install"


def test_the_research_reader_pins_its_two_dependencies_in_the_application_image():
    """`trafilatura` and `httpx` are runtime pins of the one
    application image, so every service that runs the reader has them — and the
    check-only file names neither, which is the same line
    `test_the_playwright_pin_is_check_only` draws for Playwright."""
    runtime = (REPO / "docker" / "app" / "requirements.txt").read_text(encoding="utf-8")
    check_only = (REPO / "docker" / "app" / "requirements-check.txt").read_text(encoding="utf-8")
    in_runtime = {}
    for line in runtime.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        name, _, version = line.partition("==")
        in_runtime[name.strip().lower()] = version
    for name in ("trafilatura", "httpx"):
        assert name in in_runtime, f"{name} is not a runtime pin"
    for name in ("trafilatura", "httpx"):
        assert name not in check_only.lower(), f"{name} is a check-only pin"


# --- the step the gate starts, and the shapes it leans on ------------------
# `run_checks.py --browser` starts the browser service from inside the
# `check` container: the check image carries the Compose plugin, so the
# step runs the service and these three cases pin what it depends on. None of them
# changes the Compose file or a Dockerfile: they state what the tree already is.


def run_blocks(path: str) -> list[str]:
    """A Dockerfile's ``RUN`` instructions, continuation lines included.

    Read line by line rather than with one regular expression: a greedy
    ``[^\\n]*`` swallows the trailing backslash of a continued line, which is
    exactly the line the Docker repository is named on.
    """
    blocks: list[str] = []
    current: list[str] = []
    for line in (REPO / path).read_text(encoding="utf-8").splitlines():
        if current:
            current.append(line)
        elif line.startswith("RUN "):
            current = [line]
        else:
            continue
        if not line.rstrip().endswith("\\"):
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    return blocks


def test_the_application_image_carries_the_docker_cli_and_the_compose_plugin():
    """The application image carries the plugin because the
    `release` command starts the stack with it — and, since 2026-11-10's measurement,
    because the gate's browser step starts the `browser` service with it too.

    Both are *clients* of the host's daemon and never a daemon: installing the
    plugin grants nothing on its own, only a mounted socket does, and the two
    services that hold one are named where they are tested.
    """
    docker_runs = [block for block in run_blocks("docker/app/Dockerfile")
                   if "download.docker.com" in block]
    assert len(docker_runs) == 1, "one RUN adds Docker's repository and its clients"
    installed = re.findall(r"apt-get install -y --no-install-recommends ([^\\\n]+)",
                           docker_runs[0])
    packages = set(" ".join(installed).split())
    assert packages == {"docker-ce-cli", "docker-compose-plugin"}, (
        f"the CLI and the plugin, and no daemon ({sorted(packages)})")
    assert not re.search(r"dockerd|docker-ce\b(?!-cli)", docker_runs[0])

    # Both stages of the image matter: the plugin is installed before the `app`
    # stage, so every service built from this Dockerfile — check, release, the
    # builder, the panel, the browser's base — answers `docker compose`.
    text = (REPO / "docker" / "app" / "Dockerfile").read_text(encoding="utf-8")
    assert text.index("docker-compose-plugin") < text.index("FROM deps AS app"), \
        "the plugin is in the stage every service inherits"


def test_the_check_tier_builds_the_application_image_and_adds_only_the_check_pins():
    """The check tier runs an image of its own — the
    application image plus the check-only pins — and it is built by the application
    image's own Dockerfile, not by a check Dockerfile of its own.

    The dependency is the other half of what the browser step leans on: the step shells out to
    `docker compose`, so the tier that runs the gate must be the image that carries
    the plugin, and the only file it adds for a test is the check-only pins.
    """
    compose = load_compose()
    check = compose["services"]["check"]
    assert check["build"]["dockerfile"] == "docker/app/Dockerfile"
    assert check["build"]["target"] == "app", "the application image's own final stage"
    assert check["image"] == "tomsquad-app:latest"

    # No second Dockerfile builds the gate: one application image, and the check
    # tier is that image.
    assert not (REPO / "docker" / "check").exists(), \
        "the check tier is not a second image beside the application image"
    assert "docker/check/Dockerfile" not in {
        (service.get("build") or {}).get("dockerfile")
        for service in compose["services"].values()}

    # The only file the test tier adds is the check-only pins, installed after the
    # runtime pins and in its own invocation, so a reader sees which is which.
    runs = pip_runs("docker/app/Dockerfile")
    check_only = [run for run in runs if "requirements-check.txt" in run]
    assert len(check_only) == 1, check_only
    assert "requirements.txt" not in check_only[0].replace(
        "requirements-check.txt", ""), "the check-only pins never ride the runtime install"
    assert runs.index(check_only[0]) > next(
        index for index, run in enumerate(runs)
        if "requirements-check.txt" not in run and "requirements.txt" in run)


def test_the_browser_step_runs_the_service_whose_shape_it_needs():
    """The step and the shape, in one place: `run_checks.py` runs
    `docker compose run --rm browser`, so the service must be in the `tools`
    profile (never started by `up -d`), must hold no volume, socket, port or
    `env_file` (its evidence leaves by stdout), and must carry
    one `sh -c` string (a list would run bare `python3` and exit zero)."""
    from scripts import run_checks

    assert run_checks.browser_step() == ["docker", "compose", "run", "--rm", "browser"]

    browser = load_compose()["services"]["browser"]
    assert browser["profiles"] == ["tools"]
    assert not browser.get("volumes"), "the browser mounts nothing at all"
    assert not browser.get("ports"), "the browser publishes nothing at all"
    assert not browser.get("env_file"), "the browser holds no provider key"
    assert not browser.get("secrets"), "the browser holds no secret"
    assert "docker.sock" not in yaml.safe_dump(browser)
    assert browser["entrypoint"] == ["sh", "-c"]
    assert len(browser["command"]) == 1, browser["command"]


def test_the_browser_pass_builds_its_image_from_this_checkout_first(monkeypatch):
    """The browser service mounts nothing, so the panel it tests is the one in
    its image. Run on an image built before a change it tests the old panel
    and can be green for a checkout it never saw (package 11 of the
    2026-12-13 findings). The step builds the image first, and an image that
    did not build is never run in its place."""
    from scripts import run_checks

    ran = []

    def fake_run(command, cwd=None):
        ran.append(command)
        return type("Proc", (), {"returncode": codes.pop(0)})()

    monkeypatch.setattr(run_checks.subprocess, "run", fake_run)

    codes = [0, 0]
    assert run_checks.run_browser_step() == 0
    assert ran == [["docker", "compose", "--profile", "tools", "build", "browser"],
                   ["docker", "compose", "run", "--rm", "browser"]]

    ran.clear()
    codes = [1]
    assert run_checks.run_browser_step() == 1
    assert ran == [run_checks.browser_build_step()], "the old image is not run"


def test_a_shell_variable_in_a_compose_command_is_escaped():
    """Compose interpolates ``$name`` out of this file **before** ``sh`` sees it.

    A shell variable written as ``$pass_code`` therefore arrives as whatever the
    host's environment holds — usually nothing — so ``[ "$pass_code" -eq 0 ]``
    becomes ``[ "" -eq 0 ]``, which is an error on stderr and a service that
    exits 2 having run a green pass. ``$$`` is the escape, and the forgejo
    service already uses it. This is the whole of the check: a bare ``$`` in any
    ``sh -c`` command is a variable Compose is about to eat.
    """
    compose = load_compose()["services"]
    for name, service in compose.items():
        if service.get("entrypoint") != ["sh", "-c"]:
            continue
        for element in service["command"]:
            # An odd number of dollars means Compose reads a name and substitutes
            # it; an even one is the `$$` escape, which reaches `sh` as `$`.
            bare = [match.group(0) for match in
                    re.finditer(r"(\$+)([A-Za-z_][A-Za-z0-9_]*)", element)
                    if len(match.group(1)) % 2 == 1]
            assert not bare, (
                f"{name}: {bare} is a bare variable — Compose interpolates it "
                f"away; write $${bare[0].lstrip('$')} for a shell variable")


def test_a_shell_entrypoint_never_carries_a_multi_element_command():
    """`sh -c` runs the FIRST element and passes the rest as arguments.

    So ``command: ["python3", "-m", "pytest", ...]`` becomes ``python3`` with
    four positional parameters: no script, an empty stdin, and exit zero having
    run nothing at all. A service that way is a service that reports green
    without a single test having been collected, so every ``sh -c`` service
    carries one string — `check` and `browser` both do.
    """
    for name, service in load_compose()["services"].items():
        if service.get("entrypoint") == ["sh", "-c"]:
            assert len(service["command"]) == 1, f"{name}: {service['command']}"


def test_the_browser_shots_land_where_a_failure_can_find_them_and_git_cannot():
    """`.browser-shots/` is a failure artefact, never a committed file."""
    assert ignored(".browser-shots/board.png")
    assert ".browser-shots/" in (REPO / ".gitignore").read_text(encoding="utf-8")



def test_every_service_rotates_its_logs():
    """Docker's default json-file driver never rotates; a long run did
    fill the disk with container logs. Every service carries the shared cap."""
    services = load_compose()["services"]
    for name, service in services.items():
        options = (service.get("logging") or {}).get("options") or {}
        assert options.get("max-size") and options.get("max-file"), \
            f"{name} has no log rotation"


# --- the search engine -------------------------
# SearXNG and the `research` reader are the only two services with an
# internet route, on a network only they join. This is the engine's half of that:
# a pinned image, a committed settings file that answers JSON, and two networks
# with a named membership. What the image's own entrypoint does — the chown,
# the CA hook, root at runtime — is measured by the boot below and recorded in
# `docker/searxng/Dockerfile`'s comment.

#: The pin, measured on 2026-11-04 against Docker Hub's tag list (newest
#: first) and its registry: the newest date tag at least two weeks older than
#: that day is `2026.10.19-81371861f`, pushed 2026-10-19T21:34:09Z, and its
#: index digest is the one below. `docker pull` of the reference returns the
#: same digest. `docker/searxng/Dockerfile` bases its image on the digest.
SEARXNG_TAG = "2026.10.19-81371861f"
SEARXNG_DIGEST = "sha256:5ed0323b5f5f8701264ef65e239a2bd83cb57098f2b971fa30bf79c06eeae271"
SEARXNG_PUBLISHED = "2026-10-19"
#: The engines the settings file may name: the image's own default engine list,
#: by the name each entry carries there.
SEARXNG_ENGINES = ("duckduckgo", "brave", "wikipedia", "github", "stackoverflow",
                   "pypi", "npm", "mdn", "docker hub")
#: The settings file the engine boots with. The engine's entrypoint chowns
#: `/etc/searxng` to the `searxng` user, so this file reaches it copied into
#: the image rather than bind-mounted (Dockerfile below), and the image is
#: what the gate's own Docker tier boots.
SEARXNG_SETTINGS = "config/searxng/settings.yml"
SEARXNG_SERVICE_SETTINGS = "/etc/searxng/settings.yml"
SEARXNG_DOCKERFILE = "docker/searxng/Dockerfile"
#: The tag the Docker tier builds and runs, removed again when the test ends.
C197_IMAGE = "tomsquad-searxng-c197:test"


def searxng_settings() -> dict:
    return yaml.safe_load((REPO / SEARXNG_SETTINGS).read_text(encoding="utf-8"))


def test_searxng_runs_a_tag_and_a_digest_and_nothing_else():
    """The image is pinned twice: a date tag a reader can recognise and a digest
    Docker enforces. A floating tag would let the one internet-facing search
    engine change without a commit.

    The pin lives on the Dockerfile's ``FROM``, and only there: this engine is
    built from a committed settings file, so ``docker-compose.yml`` names the
    ``build`` rather than an ``image``. Putting the digest in ``image:`` as well
    made every build fail with "build tag cannot contain a
    digest", so the reference appears once, where Docker builds from it."""
    service = load_compose()["services"]["searxng"]
    assert "image" not in service, \
        "the engine's digest belongs on the Dockerfile's FROM, where the build reads it"
    assert service["build"] == {"context": ".", "dockerfile": SEARXNG_DOCKERFILE}
    steps = instructions(SEARXNG_DOCKERFILE)
    froms = [step for step in steps if step.upper().startswith("FROM ")]
    assert len(froms) == 1, froms
    base = froms[0].split()[1]
    assert base == f"searxng/searxng:{SEARXNG_TAG}@{SEARXNG_DIGEST}", base
    assert re.search(r":\d{4}\.\d+\.\d+-[0-9a-f]{7,}@sha256:[0-9a-f]{64}$", base), \
        f"{base} carries no date tag and digest"
    assert SEARXNG_PUBLISHED <= "2026-10-21", \
        "the pin is the newest date tag at least two weeks older than the day it was measured"


def test_searxng_publishes_no_port_and_drops_every_capability():
    """Sealed like `structurizr` where the engine allows it: no
    published port, no root capability, no privilege escalation, memory and
    pids limits, and no volume at all. The root is writable because the
    engine's entrypoint writes it — `update-ca-certificates` and a chown of
    `/etc/searxng` — and tests/test_searxng_boot.py records that from a real
    boot of this service; no flag here is a judgement, each is measured."""
    service = load_compose()["services"]["searxng"]
    assert "ports" not in service
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service.get("mem_limit") or service.get("deploy", {}).get("resources"), \
        "searxng carries no memory limit"
    assert service.get("pids_limit"), "searxng carries no pids limit"
    assert "volumes" not in service, "the engine mounts nothing from the host"
    assert "read_only" not in service or service["read_only"] is False, \
        "a read-only root cannot serve this image's entrypoint"


def test_searxng_boots_its_settings_from_its_own_image():
    """`docker/searxng/Dockerfile` carries the committed settings into the
    place the engine reads them, from the pinned digest and no other base.

    A bind mount is not an option: the entrypoint chowns `/etc/searxng` to the
    `searxng` user, so a read-only settings file whose parent is that
    directory fails its `searxng:searxng` check and the start stops, and a
    tmpfs directory needs a writable root for the CA hook. The image is
    therefore the one way the settings reach the engine, and it is also what
    `tests/test_searxng_boot.py` boots.
    """
    service = load_compose()["services"]["searxng"]
    assert service["build"] == {"context": ".", "dockerfile": SEARXNG_DOCKERFILE}
    steps = instructions(SEARXNG_DOCKERFILE)
    froms = [step for step in steps if step.upper().startswith("FROM ")]
    assert len(froms) == 1, froms
    assert froms[0].split()[1] == f"searxng/searxng:{SEARXNG_TAG}@{SEARXNG_DIGEST}", froms[0]
    assert f"COPY {SEARXNG_SETTINGS} {SEARXNG_SERVICE_SETTINGS}" in steps, steps


def test_searxng_reads_its_secret_from_the_environment_only():
    """One credential, its name in the environment and its value in `.env`."""
    service = load_compose()["services"]["searxng"]
    assert service["environment"] == {"SEARXNG_SECRET": "${SEARXNG_SECRET:?set SEARXNG_SECRET in .env}"}
    assert "env_file" not in service, "the engine reads no provider key"
    assert "secrets" not in service
    for line in (REPO / "docker-compose.yml").read_text(encoding="utf-8").splitlines():
        code = line.split("  #", 1)[0].rstrip()
        if "SEARXNG_SECRET" in code and "${" not in code:
            raise AssertionError(f"a literal secret in the Compose file: {line}")
    settings = searxng_settings()
    assert settings["server"]["secret_key"] == "SEARXNG_SECRET"


def test_searxng_joins_the_research_networks_and_nothing_else():
    """Only `searxng` and `research` on `research-egress`, and
    TPH's `research` network that only those three join."""
    compose = load_compose()
    service = compose["services"]["searxng"]
    assert service["networks"] == ["research", "research-egress"]
    assert compose["networks"]["research"]["name"] == "research"
    assert compose["networks"]["research-egress"]["name"] == "research-egress"
    on_research = {name for name, other in compose["services"].items()
                   if "research" in (other.get("networks") or [])}
    on_egress = {name for name, other in compose["services"].items()
                 if "research-egress" in (other.get("networks") or [])}
    # `research` is on both networks; `tph` is on `research`
    # alone — the Planner's two research tools reach the reader there, and the
    # reader is what reaches the internet.
    assert on_research == {"searxng", "research", "tph"}, \
        f"`research` is joined by {sorted(on_research)}"
    assert on_egress == {"searxng", "research"}, \
        f"`research-egress` is joined by {sorted(on_egress)}"
    # The boundary: TPH has no internet route.
    assert "tph" not in on_egress and "panel" not in on_egress


def test_tph_reaches_the_research_reader_and_keeps_no_route_of_its_own():
    """TPH joins the internal `research`
    network the reader answers on and the address it dials is set in the
    environment, so no route is a literal.

    "Internal" is a property of the network, not of the container: an internal
    network has no route to the internet *by default route*, and a container on
    it still falls back to the default bridge for an address that network does
    not answer. So this asserts the membership that matters — TPH on `research`
    and not on `research-egress`, the only network with an internet route — and
    that the reader is the one service on both."""
    compose = load_compose()
    tph = compose["services"]["tph"]
    assert "research" in tph["networks"], tph["networks"]
    assert "research-egress" not in tph["networks"], tph["networks"]
    assert compose["networks"]["research"]["internal"] is True
    # The only internet route in the deployment: `research-egress`, and its
    # membership is the engine and the reader, nothing else.
    on_egress = {name for name, other in compose["services"].items()
                 if "research-egress" in (other.get("networks") or [])}
    assert on_egress == {"searxng", "research"}, f"`research-egress` is joined by {sorted(on_egress)}"
    env = tph["environment"]
    assert env["RESEARCH_URL"].startswith("http://research:"), env.get("RESEARCH_URL")
    # The reader is started before the Planner can call it.
    assert "research" in tph["depends_on"]


def test_the_search_engine_answers_json_and_reads_a_short_engine_list():
    """`config/searxng/settings.yml`: JSON on (it answers 403 without it), the
    limiter off (the service is internal), and the nine engines and no others."""
    settings = searxng_settings()
    # The image's own settings stay underneath, with one engine list kept.
    assert settings["use_default_settings"]["engines"]["keep_only"] == list(SEARXNG_ENGINES)
    assert "json" in settings["search"]["formats"]
    assert settings["server"]["limiter"] is False
    names = [engine["name"] for engine in settings["engines"]]
    assert names == list(SEARXNG_ENGINES), names
    for engine in settings["engines"]:
        assert engine.get("disabled") is False or engine.get("disabled") is None, \
            f"{engine['name']} is listed and disabled"


def test_the_env_example_names_the_searxng_secret():
    values = {}
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value
    assert values["SEARXNG_SECRET"] == "", "the secret's value is never committed"


# --- the Docker-tier boot --------------------------------------------------
# The shape above is a claim about a file. This is the claim about the service:
# booted from that file's own spec on a throwaway egress network and an internal
# one, it answers GET /search?format=json, and the probe is the only other thing
# on the internal network.

SEARXNG_PORT = 8080
SEARCH_PATH = "/search?q=python&format=json"
BOOT_DEADLINE = 120.0
#: One probe request's budget: a cold engine waits on Brave's and DuckDuckGo's
#: first answer while the request is open, so the wait is generous.
PROBE_TIMEOUT_S = 60
#: The probe is the engine's own image: it is pulled for the boot below, it
#: stands on the engine's network, and it carries the interpreter the probe
#: runs. Nothing else is fetched.
PROBE_CODE = """
import sys, urllib.request

with urllib.request.urlopen("http://" + sys.argv[1] + ":" + sys.argv[2] + sys.argv[3],
                            timeout=int(sys.argv[4])) as response:
    sys.stdout.write(response.read().decode("utf-8"))
"""
#: The engine image's interpreter, by absolute path: its `/usr/sbin/python3`
#: is not first on `PATH`, so a bare `python3` would resolve to something else
#: and the arguments would be read as a file to open.
PROBE_PYTHON = "/usr/sbin/python3"


@requires_docker
def test_the_searxng_service_answers_a_json_search_on_a_throwaway_network():
    """A pinned, sealed SearXNG answers a JSON search.

    The image is built from `docker/searxng/Dockerfile` (which is how the
    committed settings reach it), and run from `docker-compose.yml`'s own
    environment, capability and limit declarations, on a throwaway egress
    network and an `--internal` one: the boot is the deployment's shape, not a
    paraphrase of it, and the probe is the only other thing on the internal
    network.
    """
    if not _has_internet():
        pytest.skip("the host has no internet route, so SearXNG's engines cannot "
                    "be reached and no result list could come back (the same TCP "
                    "probe tests/test_architecture_service.py uses)")
    service = load_compose()["services"]["searxng"]
    built = _docker(["build", "-q", "-t", C197_IMAGE, "-f", SEARXNG_DOCKERFILE, "."],
                    timeout=900, check=False)
    assert built.returncode == 0, f"the engine's image did not build: {built.stderr[-2000:]}"
    # Every later container is created from the image's ID: a daemon reached
    # through a mounted socket that is asked to create a container from a name
    # does not find the image the build just tagged, and tries to pull it.
    image = _docker(["image", "inspect", C197_IMAGE, "--format", "{{.Id}}"]).stdout.strip()
    prefix = f"tsq-c197-{secrets.token_hex(3)}"
    egress, internal = f"{prefix}-egress", f"{prefix}-research"
    name, probe = f"{prefix}-searxng", f"{prefix}-probe"
    _docker(["network", "create", egress])
    _docker(["network", "create", "--internal", internal])
    try:
        _docker(["run", "-d", "--name", name, "--network", egress,
                 "--network", internal, "--network-alias", "searxng",
                 "--read-only", "--tmpfs", "/tmp", "--tmpfs", "/run",
                 *sum((["--cap-drop", cap] for cap in service["cap_drop"]), []),
                 "--security-opt", "no-new-privileges",
                 "--memory", "1g", "--pids-limit", str(service["pids_limit"]),
                 "-e", service["environment"]["SEARXNG_SECRET"],
                 image])
        _await_boot(name)
        code, body = _poll_search(name, probe, internal, image)
    finally:
        _docker(["rm", "-f", f"{probe}-request", name], check=False)
        for network in (egress, internal):
            _docker(["network", "rm", network], check=False)
        _docker(["image", "rm", "-f", C197_IMAGE], check=False)
    assert code == "0", f"the JSON search answered with exit {code}: {body[-2000:]}"
    document = json.loads(body)
    assert isinstance(document["results"], list), document
    assert document["results"], "a JSON search answered with no results"
    answering = {engine for hit in document["results"] for engine in hit["engines"]}
    assert answering <= set(SEARXNG_ENGINES), \
        f"an engine outside the short list answered: {sorted(answering)}"
    for field in ("title", "url", "engines"):  # what the reader will keep
        assert field in document["results"][0], document["results"][0]


def _docker(args, timeout=180, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True,
                          timeout=timeout, check=check)


def _has_internet(host: str = "1.1.1.1", port: int = 80, timeout: float = 5.0) -> bool:
    """Whether a TCP route to the internet exists — the skip's own named reason."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _await_boot(container: str) -> None:
    """Wait until the engine has started, which is when it can be executed in."""
    end = time.monotonic() + BOOT_DEADLINE
    while time.monotonic() < end:
        if _docker(["exec", container, "hostname", "-i"], check=False).stdout.strip():
            return
        time.sleep(2)
    state = _docker(["inspect", container, "--format",
                     "{{.State.Status}} exit={{.State.ExitCode}}"], check=False)
    logs = _docker(["logs", container], check=False)
    raise AssertionError(f"the engine never started ({state.stdout.strip()})"
                         f"\n{(logs.stdout + logs.stderr)[-2000:]}")


def ip_address(container: str, network: str) -> str:
    """The container's IPv4 address on ``network``, as the daemon reports it."""
    networks = json.loads(_docker(["inspect", container, "--format",
                                   "{{json .NetworkSettings.Networks}}"]).stdout)
    assert networks[network]["IPAddress"], f"{container} has no address on {network}"
    return networks[network]["IPAddress"]


def _poll_search(container: str, probe: str, network: str, image: str,
                 deadline: float = BOOT_DEADLINE) -> tuple[str, str]:
    """`GET /search?q=python&format=json` from a probe on the engine's network.

    The probe runs on the engine's internal network — the one the deployment
    gives no route out of — against the engine's own address there, so no name
    resolution on that network is part of what is tested. Its exit code is the
    answer: 0 with the document on stdout, anything else with its reason.
    """
    address = ip_address(container, network)
    name = f"{probe}-request"
    end = time.monotonic() + deadline
    last = "the engine never became reachable"
    while time.monotonic() < end:
        _docker(["rm", "-f", name], check=False)
        _docker(["create", "--name", name, "--network", network,
                 "--entrypoint", PROBE_PYTHON, image, "-c", PROBE_CODE,
                 address, str(SEARXNG_PORT), SEARCH_PATH, str(PROBE_TIMEOUT_S)])
        _docker(["start", name], check=False)
        finished = _docker(["wait", name], timeout=PROBE_TIMEOUT_S + 120,
                           check=False).stdout.strip()
        output = _docker(["logs", name], check=False)
        _docker(["rm", "-f", name], check=False)
        if finished == "0":
            return finished, output.stdout
        last = (output.stdout + output.stderr).strip()[-400:] or f"exit {finished!r}"
        time.sleep(3)
    state = _docker(["inspect", container, "--format",
                     "{{.State.Status}} exit={{.State.ExitCode}}"], check=False)
    logs = _docker(["logs", container], check=False)
    raise AssertionError(f"searxng never answered (last: {last!r}; {state.stdout.strip()})"
                         f"\n{(logs.stdout + logs.stderr)[-2000:]}")


# --- the pointer inside the containers that run Compose ---
# The deployment's values live outside the checkout and `.env` is a
# symlink into `../tommys_squad.deploy/`. On the host the link resolves; inside a
# container that mounts only the checkout it does not — and two services run this
# Compose project from inside: `check`, whose browser step starts the `browser`
# service, and `release`, the human's own command. The wiring is
# one read-only bind mount per service of the deployment's own file, at the path
# the link names from that service's own checkout.
#
# A mount, and not a list of variables in `environment:`, because the file stays
# the one source of truth: a knob added to `.env` reaches both services with no
# edit here, while a variable list would have to be kept in step with every
# required value — and the day it was not, the gate would lose its browser step
# again, which is the same defect and not a different one. `tests/
# test_deploy_pointer.py` is the other half: the same questions asked inside the
# two containers.


def pointer_target() -> str:
    """The path ``.env`` names, read from the link rather than written down."""
    link = REPO / ".env"
    if not link.is_symlink():
        pytest.skip("`.env` is not a pointer in this checkout; the pointer shape is not applied")
    return os.readlink(link)


def inside(path: str, checkout: str) -> str:
    """``path`` as a container sees it, given the service's checkout root.

    ``${PWD}`` stands for the checkout's path on the host, which is where
    ``release`` mounts it — the same place, so one placeholder stands for both
    sides and keeps them comparable without a host path in this file.
    """
    def place(value: str) -> str:
        return re.sub(r"\$\{[^}]*\}", "/checkout", value)

    return posixpath.normpath(posixpath.join(place(checkout), place(path)))


def test_the_services_that_run_compose_reach_the_pointer_s_target():
    """The pointer resolves for the services that use it.

    Each mounts the deployment's **own** file — the pointer's target, not a copy —
    read-only, at the path the link names from that service's own checkout:
    ``/tommys_squad.deploy/.env`` from ``/srv`` in ``check``, and
    ``${PWD}/../tommys_squad.deploy/.env`` in ``release``, which is the same place
    seen from the checkout's host path. Declared in the long form with
    ``create_host_path: false``, so a checkout with no deployment beside it fails
    loudly instead of having a directory created where the file belongs.

    A fourth service that runs Compose joins this test by mounting the same file
    the same way, and by nothing else: it needs no variable list, and it inherits
    every knob `.env` grows.
    """
    target = pointer_target()
    compose = load_compose()
    readers: dict[str, tuple[str, str, object]] = {}
    for name, service in compose["services"].items():
        for mount in service.get("volumes") or []:
            source, destination, mode = mount_parts(mount)
            if source == target:
                readers[name] = (destination, mode, mount)
    assert set(readers) == {"check", "release"}, (
        f"the deployment file is mounted by {sorted(readers)}: the services that run "
        "Compose need it, and no other service needs it")
    for name, (destination, mode, declaration) in readers.items():
        service = compose["services"][name]
        assert mode == "ro", f"{name} mounts the deployment file writable"
        assert inside(destination, service["working_dir"]) == inside(
            target, service["working_dir"]), (
            f"{name} mounts the deployment file at {destination}, not at the path the "
            "pointer names from its own checkout")
        assert isinstance(declaration, dict), (
            f"{name} declares the deployment file's mount in the short form, which "
            "creates a missing source path as a directory on the host")
        assert declaration.get("read_only") is True, f"{name}: the mount is not read-only"
        assert (declaration.get("bind") or {}).get("create_host_path") is False, (
            f"{name}: a checkout with no deployment beside it must fail, not have a "
            "directory created where the deployment's file belongs")


def test_the_services_that_run_compose_carry_names_and_not_values():
    """In the file's own shape: names, never values.

    Every value either service passes is a ``${…}`` name Compose resolves on the
    host. Two literals are not deployment values and are declared as such: the
    database's network name, and the gate's own "this is a Docker test" switch.
    """
    compose = load_compose()
    literals = {"POSTGRES_HOST", "TOMSQUAD_DOCKER"}
    for name in ("check", "release"):
        environment = compose["services"][name]["environment"]
        assert environment, f"{name} passes no deployment value at all"
        for key, value in environment.items():
            assert isinstance(value, str) and (value.startswith("${") or key in literals), (
                f"{name} carries a literal value for {key}")
