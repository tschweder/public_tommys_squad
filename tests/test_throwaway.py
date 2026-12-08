"""tests/test_throwaway.py — the throwaway environment's own rules.

``scripts/throwaway.py`` brings one commit up as a second Compose project
beside whatever else the Docker host runs, runs the stack and e2e tiers in it,
and removes it again. On the host this was written for, "whatever else" is the
live deployment and two unrelated applications, so the script's rules are the
point and are proved here without Docker:

- **Nothing of the throwaway shares a name with anything else.** The Compose
  model the deployment's own file resolves to is rewritten whole: the project,
  both fixed container names, every network, every volume and every image this
  repository builds carry the throwaway's name, and no port is published.
- **Its secrets are its own.** The environment file is generated: every value
  the template leaves empty is random, no provider key is copied in, and the
  forge is addressed inside the project's own network.
- **It removes only itself.** A name that is not a throwaway's is refused
  before a single Docker command, and removal goes by that name alone — there
  is no prune in the file.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "throwaway", ROOT / "scripts" / "throwaway.py")
throwaway = importlib.util.module_from_spec(spec)
sys.modules["throwaway"] = throwaway
spec.loader.exec_module(throwaway)

NAME = "tomsquad-e2e-0123abcd"


def a_model() -> dict:
    """The shape ``docker compose config --format json`` answers, cut down."""
    return {
        "name": "tomsquad",
        "services": {
            "forgejo": {"image": "data.forgejo.org/forgejo/forgejo:16.0.3",
                        "container_name": "tomsquad-forgejo",
                        "ports": [{"host_ip": "127.0.0.1", "published": "3000",
                                   "target": 3000}],
                        "networks": {"tomsquad": None}},
            "builder": {"image": "tomsquad-app:latest",
                        "build": {"context": "/x", "dockerfile": "docker/app/Dockerfile"},
                        "environment": {"POSTGRES_DB": "tomsquad"},
                        "volumes": [{"type": "volume", "source": "builder-data",
                                     "target": "/var/lib/tomsquad"}]},
            "check": {"image": "tomsquad-app:latest", "profiles": ["tools"],
                      "build": {"context": "/x",
                                "tags": ["tomsquad-app-check:latest"]},
                      "environment": {"TOMSQUAD_DOCKER": "1"}},
            "searxng": {"build": {"context": "/x"}},
            "postgres": {"image": "postgres:17-alpine"},
        },
        "networks": {"tomsquad": {"name": "tomsquad"},
                     "research": {"name": "research", "internal": True},
                     "default": {"name": "tomsquad_default"}},
        "volumes": {"pgdata": {"name": "tomsquad-pgdata"},
                    "builder-data": {"name": "tomsquad-builder-data"}},
    }


# --- the name ---------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "tomsquad", "tomsquad-e2e", "tomsquad-e2e-", "nudel-liefer-app",
    "tomsquad-e2e-ABC", "tomsquad-e2e-a b", "tomsquad-e2e-a/..", "",
    "x-tomsquad-e2e-abc", "tomsquad-e2e-" + "a" * 60])
def test_a_name_that_is_not_a_throwaways_is_refused(name):
    with pytest.raises(throwaway.Refused):
        throwaway.checked_name(name)


def test_a_throwaways_name_is_the_prefix_and_the_commit():
    assert throwaway.name_for("0123abcd" * 5) == "tomsquad-e2e-0123abcd0123"
    assert throwaway.checked_name(NAME) == NAME


# --- the Compose model --------------------------------------------------------------


def test_nothing_in_the_rewritten_model_keeps_a_shared_name():
    model = throwaway.isolate(a_model(), NAME)

    assert model["name"] == NAME
    assert model["services"]["forgejo"]["container_name"] == f"{NAME}-forgejo"
    assert {network["name"] for network in model["networks"].values()} == {
        f"{NAME}-tomsquad", f"{NAME}-research", f"{NAME}-default"}
    assert {volume["name"] for volume in model["volumes"].values()} == {
        f"{NAME}-pgdata", f"{NAME}-builder-data"}
    assert model["networks"]["research"]["internal"] is True   # the seal stays


def test_only_this_repositorys_images_are_retagged():
    """An image this repository builds would otherwise be rebuilt over the tag
    the live deployment runs; an image it only pulls is the same image."""
    services = throwaway.isolate(a_model(), NAME)["services"]

    assert services["builder"]["image"] == f"tomsquad-app:{NAME}"
    assert services["check"]["image"] == f"tomsquad-app:{NAME}"
    assert services["check"]["build"]["tags"] == [f"tomsquad-app-check:{NAME}"]
    assert services["searxng"]["image"] == f"tomsquad-searxng:{NAME}"
    assert services["postgres"]["image"] == "postgres:17-alpine"
    assert services["forgejo"]["image"] == "data.forgejo.org/forgejo/forgejo:16.0.3"


def test_the_gate_keeps_the_tags_its_own_tests_name():
    """The gate's tests run containers from `tomsquad-app:latest`. A throwaway
    for the gate keeps the committed tags — and everything else is still its
    own — which is why the gate is for a daemon that holds no deployment."""
    model = throwaway.isolate(a_model(), NAME, retag=False)

    assert model["services"]["builder"]["image"] == "tomsquad-app:latest"
    assert model["services"]["check"]["build"]["tags"] == ["tomsquad-app-check:latest"]
    assert model["services"]["searxng"]["image"] == f"tomsquad-searxng:{NAME}"
    assert model["name"] == NAME
    assert model["volumes"]["pgdata"]["name"] == f"{NAME}-pgdata"


def test_no_port_is_published_unless_one_is_asked_for():
    """The tiers run inside the project's own network. A published port is the
    one thing two projects on a host can still collide on."""
    bare = throwaway.isolate(a_model(), NAME)
    asked = throwaway.isolate(a_model(), NAME, ports={"forgejo": 3900})

    assert "ports" not in bare["services"]["forgejo"]
    assert asked["services"]["forgejo"]["ports"] == [
        {"host_ip": "127.0.0.1", "published": "3900", "target": 3000,
         "protocol": "tcp", "mode": "ingress"}]


def test_everything_carries_the_label_removal_goes_by():
    model = throwaway.isolate(a_model(), NAME)

    for group in ("services", "networks", "volumes"):
        for entry in model[group].values():
            assert entry["labels"][throwaway.LABEL] == NAME, group


def test_the_gate_inside_it_never_prunes_and_knows_its_project():
    environment = throwaway.isolate(a_model(), NAME)["services"]["check"]["environment"]

    assert environment["DOCKER_PRUNE"] == "0"
    assert environment["TOMSQUAD_PROJECT"] == NAME
    # Not Compose's own variable: the gate's tests run the committed file as it
    # is, and renaming the project under it would collide on its fixed names.
    assert "COMPOSE_PROJECT_NAME" not in environment
    assert environment["TOMSQUAD_DOCKER"] == "1"


def test_the_original_model_is_not_changed():
    original = a_model()

    throwaway.isolate(original, NAME)

    assert original == a_model()


# --- the environment file ------------------------------------------------------------

TEMPLATE = """\
# a comment
POSTGRES_USER=
POSTGRES_PASSWORD=
POSTGRES_DB=tomsquad
FORGEJO_ROOT_URL=http://127.0.0.1:3000/
FORGEJO_DOMAIN=127.0.0.1
FORGEJO_ADMIN_USER=
FORGEJO_ADMIN_EMAIL=
FORGEJO_BOT_USER=tomsquad-bot
WORKER_BASE_URL=
WORKER_MODEL_ID=
WORKER_API_KEY=
PLANNER_API_KEY=
PANEL_PASSWORD=
RETRY_MAX_ATTEMPTS=2
"""


def _values(text: str) -> dict:
    return dict(line.split("=", 1) for line in text.splitlines()
                if line and not line.startswith("#"))


def test_every_secret_of_a_throwaway_is_its_own_and_random():
    first = _values(throwaway.environment(TEMPLATE, NAME))
    second = _values(throwaway.environment(TEMPLATE, NAME))

    for key in ("POSTGRES_PASSWORD", "PANEL_PASSWORD"):
        assert re.fullmatch(r"[0-9a-f]{32}", first[key]), key
        assert first[key] != second[key], key


def test_a_throwaway_holds_no_provider_key_and_names_no_real_model():
    values = _values(throwaway.environment(TEMPLATE, NAME))

    assert values["WORKER_API_KEY"] == "" and values["PLANNER_API_KEY"] == ""
    assert values["WORKER_BASE_URL"] == throwaway.NO_MODEL_URL
    assert values["WORKER_MODEL_ID"] == throwaway.NO_MODEL_ID


def test_a_throwaway_addresses_its_own_forge_and_its_own_database():
    values = _values(throwaway.environment(TEMPLATE, NAME))

    assert values["FORGEJO_ROOT_URL"] == "http://forgejo:3000/"
    assert values["FORGEJO_DOMAIN"] == "forgejo"
    # A Sandbox carries its database's name as a label, and a builder sweeps by
    # it: a throwaway that shared the name would sweep the live one's Sandboxes.
    assert values["POSTGRES_DB"] == "tomsquad_e2e_0123abcd"
    assert values["POSTGRES_USER"] == "tomsquad"
    assert values["FORGEJO_ADMIN_EMAIL"].endswith("@example.invalid")
    assert values["RETRY_MAX_ATTEMPTS"] == "2"          # a default is kept


# --- removal --------------------------------------------------------------------------


def test_removal_is_refused_for_any_other_name_before_docker_is_asked(tmp_path):
    asked = []

    with pytest.raises(throwaway.Refused):
        throwaway.down("tomsquad", workdir=tmp_path, run=asked.append)

    assert asked == []


def test_removal_names_only_the_throwaway_and_never_prunes(tmp_path):
    asked = []

    def run(argv, **kwargs):
        asked.append(list(argv))
        return throwaway.Ran(0, "")

    (tmp_path / NAME).mkdir()
    (tmp_path / NAME / "compose.json").write_text("{}", encoding="utf-8")
    (tmp_path / NAME / "database").write_text("tomsquad_e2e_0123abcd",
                                              encoding="utf-8")

    throwaway.down(NAME, workdir=tmp_path, run=run)

    flat = [" ".join(str(part) for part in argv) for argv in asked]
    assert not any("prune" in line for line in flat)
    assert any(f"-p {NAME}" in line and " down " in f" {line} " for line in flat)
    # Every command that removes something names the throwaway, or its database.
    for line in flat:
        assert NAME in line or "tomsquad_e2e_0123abcd" in line, line
    assert not (tmp_path / NAME).exists()


def test_the_gate_is_refused_on_a_daemon_that_holds_a_deployment():
    """Three of the gate's tests start a container under the project name the
    committed Compose file gives. Where a deployment has that name, the gate
    says so and starts nothing."""
    held = lambda argv, **kwargs: throwaway.Ran(0, "abc123\n")       # noqa: E731
    free = lambda argv, **kwargs: throwaway.Ran(0, "")               # noqa: E731
    unknown = lambda argv, **kwargs: throwaway.Ran(1, "")            # noqa: E731

    assert throwaway.shared_with_a_deployment(run=held) is True
    assert throwaway.shared_with_a_deployment(run=free) is False
    # A daemon that cannot be asked is treated as shared: refusing is the safe answer.
    assert throwaway.shared_with_a_deployment(run=unknown) is True


def test_bringing_it_up_starts_no_tool(tmp_path):
    """`up` with the `tools` profile on would start the gate, the browser and
    the release beside the deployment's services — the first throwaway did. No
    Compose command of the script switches a profile on; `run check` starts
    the gate by name."""
    line = " ".join(str(part) for part in throwaway._compose(tmp_path, NAME, "up", "-d"))

    assert "--profile" not in line
    assert line.endswith("up -d") and f"-p {NAME}" in line


def test_the_script_holds_no_host_wide_removal():
    """The file itself: no prune of any kind, and `down` only with `-p`."""
    source = (ROOT / "scripts" / "throwaway.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in source.splitlines()
                     if not line.lstrip().startswith("#"))
    code = re.sub(r'"""[\s\S]*?"""', "", code)

    assert '"prune"' not in code
    assert "system" not in re.findall(r'"docker",\s*"(\w+)"', code)


def test_the_rewrite_serves_a_name_that_is_not_a_throwaways_and_down_still_refuses_it():
    """A deploy target with a project of its own is renamed by the same
    rewrite. Its name is not a throwaway's, so the interlock is not in the
    rewrite — and stays in front of everything that removes."""
    model = throwaway.renamed(a_model(), "tomsquad-dev", ports={"forgejo": 3100},
                              label="tomsquad.environment")

    assert model["name"] == "tomsquad-dev"
    assert model["services"]["forgejo"]["container_name"] == "tomsquad-dev-forgejo"
    assert model["services"]["forgejo"]["ports"][0]["published"] == "3100"
    assert model["services"]["builder"]["image"] == "tomsquad-app:tomsquad-dev"
    assert model["services"]["builder"]["labels"] == {
        "tomsquad.environment": "tomsquad-dev"}
    with pytest.raises(throwaway.Refused):
        throwaway.isolate(a_model(), "tomsquad-dev")
    with pytest.raises(throwaway.Refused):
        throwaway.down("tomsquad-dev", run=lambda *a, **k: pytest.fail("ran"))
