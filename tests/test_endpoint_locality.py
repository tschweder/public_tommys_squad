"""tests/test_endpoint_locality.py — endpoint locality, in three parts.

Three things hold about where a Worker's conversation goes, and this
file proves each of them:

- **consent.** A project file may carry ``allow_remote_source: true``; absent
  means no. A remote endpoint without that consent is refused by the builder
  with the gate ``config`` and a message naming the project, the profile and
  the endpoint's host; nothing reaches the endpoint. An endpoint's locality is
  declared, never inferred: a catalog provider is remote by construction, a
  custom provider's Endpoint Settings declare it, the deployment provider's
  Endpoint Settings declare it, and an undeclared locality is a config refusal
  rather than an assumption of ``local``.
- **redaction.** The outgoing request body is the sink's own redaction
  (``debuglog._redact``) of the text that would have been sent — one function,
  not a second implementation that could drift from it.
- **the surface.** The panel's endpoint answer says, per profile, whether that
  profile sends data off this host, and it carries no key value.

The model is never called and no network request is made here. The one
Scheduler case needs a database, so it runs in the Docker tier where the check
service provides one; it is the real ``carry()`` and proves the ``config`` gate
the record names.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, carry, config, debuglog, endpoints, profiles, projects, queue,
)
from agentctl.agent import model as model_mod  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import endpoints as endpoint_routes  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

PROJECT = "demo"
PROFILE = "implementer"
LOCAL_PROFILE = "local-writer"
CARRY_PROFILE = "reporter"
REMOTE_HOST = "api.deepseek.com"  # the committed catalog's own address


@pytest.fixture(scope="module")
def catalog() -> dict:
    return endpoints.load_catalog(CATALOG_PATH)


# --- the consent: project files and endpoint localities -------------------------


def _project_file(directory: Path, slug: str = PROJECT, **over) -> Path:
    """One project file the loader accepts, with ``over`` replacing a key."""
    data = {
        "slug": slug,
        "owner": "acme",
        "repo": slug,
        "default_branch": "main",
        "concurrency_limit": 1,
        "worker_image": None,
        "protected_paths": [],
    }
    data.update(over)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{slug}.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def consent_dir(tmp_path, monkeypatch) -> Path:
    """The directory the consent reader looks in, empty: no project consents."""
    directory = tmp_path / "config" / "projects"
    directory.mkdir(parents=True)
    monkeypatch.setattr(projects, "PROJECTS_DIR", directory)
    return directory


def _remote(catalog) -> endpoints.Endpoint:
    """A catalog provider's endpoint: remote by construction."""
    return endpoints.validate_endpoint(
        PROFILE, {"provider": "deepseek", "model": "a-model"}, providers=catalog)


def _project_row(slug: str = PROJECT):
    return type("ProjectRow", (), {"slug": slug})()


def _deps(endpoint) -> object:
    resolver = type("Resolver", (), {"resolve": lambda self, name: endpoint})()
    return type("Deps", (), {"endpoints": resolver})()


def test_a_remote_endpoint_without_consent_is_refused_naming_the_three_facts(
        catalog, consent_dir):
    endpoint = _remote(catalog)
    project = _project_row()

    reason = carry._locality_refusal(endpoint, project, PROFILE)

    assert reason, "a remote endpoint must be refused without project consent"
    assert PROJECT in reason, "the refusal must name the project"
    assert PROFILE in reason, "the refusal must name the profile"
    assert REMOTE_HOST in reason, "the refusal must name the endpoint's host"

    refused = carry._endpoint_for(_deps(endpoint), {"name": PROFILE}, project)
    with pytest.raises(EndpointRefused) as excinfo:
        refused()
    assert excinfo.value.reason == "locality"
    assert PROJECT in excinfo.value.detail
    assert PROFILE in excinfo.value.detail
    assert REMOTE_HOST in excinfo.value.detail


def test_a_project_that_allows_a_remote_endpoint_is_not_refused(catalog,
                                                                consent_dir):
    _project_file(consent_dir, allow_remote_source=True)
    endpoint = _remote(catalog)
    project = _project_row()

    assert carry._locality_refusal(endpoint, project, PROFILE) is None
    assert carry._endpoint_for(_deps(endpoint), {"name": PROFILE}, project)() \
        is endpoint


def test_the_project_key_is_absent_means_no(consent_dir):
    _project_file(consent_dir)  # no allow_remote_source at all
    loaded = projects.load_project(consent_dir / f"{PROJECT}.yaml")
    assert "allow_remote_source" in projects.PROJECT_KEYS
    assert loaded["allow_remote_source"] is False
    assert projects.allows_remote_source(PROJECT) is False

    _project_file(consent_dir, allow_remote_source=True)
    assert projects.allows_remote_source(PROJECT) is True


def test_the_consent_is_a_boolean_and_the_example_documents_it(consent_dir):
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(consent_dir, allow_remote_source="yes"))
    assert "allow_remote_source" in str(excinfo.value)
    example = (REPO / "config" / "projects" / "_example.yaml").read_text(
        encoding="utf-8")
    assert "allow_remote_source" in example, \
        "the committed template must document the consent key"


def test_a_local_endpoint_is_never_refused(catalog, consent_dir):
    """A declared-local endpoint needs no project consent."""
    declaration = endpoints.validate_endpoint(
        PROFILE, {"provider": "deployment", "locality": "local"},
        providers=catalog)
    assert carry._locality_refusal(declaration, _project_row(), PROFILE) is None


def test_an_undeclared_deployment_locality_is_refused_not_assumed_local(
        monkeypatch, consent_dir):
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "a-worker-model")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    endpoint = endpoints.default_endpoint(PROFILE)
    assert endpoint.locality is None, "the deployment's locality is undeclared here"

    reason = carry._locality_refusal(endpoint, _project_row(), PROFILE)
    assert reason and PROJECT in reason and PROFILE in reason
    assert "worker.example.invalid" in reason


def test_the_deployment_provider_declares_its_locality_in_its_settings(
        tmp_path, monkeypatch):
    """The deployment provider's declaration is an Endpoint
    Settings field, and the resolver still uses the deployment's address."""
    root = tmp_path
    (root / "profiles" / "endpoints").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "providers.yaml").write_text(
        CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (root / "profiles" / "endpoints" / f"{PROFILE}.yaml").write_text(
        "provider: deployment\nlocality: local\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "a-worker-model")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)

    resolved = endpoints.Resolver(root, root / "config" / "providers.yaml") \
        .resolve(PROFILE)
    assert resolved.provider.name == endpoints.DEPLOYMENT
    assert resolved.locality == "local"
    assert resolved.model == "a-worker-model"
    assert resolved.provider.base_url == "https://worker.example.invalid/v1"


def test_the_builder_and_tph_read_endpoints_under_the_repo_root():
    """The deployed services pass the repository root, not the mount.

    ``Resolver(root, ...)`` reads ``root/profiles/endpoints``. The builder and
    TPH passed ``/srv/profiles`` — the Compose mount — so they looked for
    ``/srv/profiles/profiles/endpoints`` and every profile fell back to the
    deployment default, whose locality is undeclared. They must use the same
    root as the panel: the repository root.
    """
    from agentctl import builder
    from agentctl.tph import server as tph_server

    for module in (builder, tph_server):
        assert module.REPO_ROOT == profiles.REPO_ROOT
        assert endpoints._endpoints_dir(module.REPO_ROOT) == (
            profiles.REPO_ROOT / "profiles" / "endpoints")


def test_a_catalog_provider_is_remote_and_cannot_be_declared_local(catalog):
    endpoint = _remote(catalog)
    assert endpoint.locality == "remote"
    with pytest.raises(endpoints.EndpointError) as excinfo:
        endpoints.validate_endpoint(
            PROFILE, {"provider": "deepseek", "model": "a-model",
                      "locality": "local"}, providers=catalog)
    assert "locality" in str(excinfo.value)


def test_a_custom_provider_endpoint_must_declare_its_locality(tmp_path, catalog):
    (tmp_path / "profiles" / "endpoints").mkdir(parents=True)
    (tmp_path / "profiles" / "endpoints" / "providers.yaml").write_text(
        "lab:\n"
        "  api: openai-chat\n"
        "  base_url: http://127.0.0.1:9/v1\n"
        "  api_key_env: LAB_API_KEY\n"
        "  thinking_format: none\n"
        "  levels: null\n"
        "  temperature: never\n"
        "  tool_choice: false\n"
        "  passback: none\n",
        encoding="utf-8")
    providers = {**catalog, **endpoints.load_custom(tmp_path, catalog=catalog)}

    with pytest.raises(endpoints.EndpointError) as excinfo:
        endpoints.validate_endpoint(
            PROFILE, {"provider": "lab", "model": "lab-model"},
            providers=providers)
    assert "locality" in str(excinfo.value)

    local = endpoints.validate_endpoint(
        PROFILE, {"provider": "lab", "model": "lab-model", "locality": "local"},
        providers=providers)
    assert local.locality == "local"


# --- redaction: one function, byte for byte ------------------------------------


def test_the_outgoing_body_is_the_sinks_redaction_of_the_same_text(
        monkeypatch, catalog):
    secret = "sk-live-not-a-real-secret-0123456789"  # secret-scan: allow — a fixture
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)
    messages = [{"role": "user",
                 "content": f"a committed key: {secret} and Bearer abc.def "
                            "and token=shh"}]
    endpoint = _remote(catalog)
    body = model_mod._endpoint_body(endpoint, messages, [])
    expected = debuglog._redact(json.dumps(body))
    sent = {}

    def capture(url, payload, headers, timeout):
        sent["text"] = payload.decode("utf-8")
        return {"choices": [{"message": {"content": "ok"},
                             "finish_reason": "stop"}], "usage": {}}

    monkeypatch.setattr(model_mod, "_request_json", capture)
    client = ModelClient(config.ModelSettings(
        base_url="https://deployment.example.invalid/v1",
        model_id="deployment-model", api_key=None), timeout=5)
    client.chat(messages, [], endpoint=endpoint)

    assert sent["text"] == expected
    assert secret not in sent["text"]
    assert "Bearer <redacted>" in sent["text"]
    assert "token=<redacted>" in sent["text"]


# --- the surface: per-profile egress, and no key -------------------------------


def _profile_file(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.yaml").write_text(
        f"name: {name}\n"
        "stage: implementation\n"
        "scope: project:acme\n"
        f"system_prompt: prompts/{name}.md\n"
        "allowed_tools: [read_file, list_dir]\n"
        "max_turns: 10\n"
        "timeout: 60\n",
        encoding="utf-8")


@pytest.fixture
def panel_root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "providers.yaml").write_text(
        CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "endpoints").mkdir()
    for name in (PROFILE, LOCAL_PROFILE):
        _profile_file(tmp_path / "profiles", name)
        (tmp_path / "prompts" / f"{name}.md").write_text(
            "You are a Worker.\n", encoding="utf-8")
    (tmp_path / "profiles" / "endpoints" / f"{PROFILE}.yaml").write_text(
        "provider: deepseek\nmodel: a-model\n", encoding="utf-8")
    (tmp_path / "profiles" / "endpoints" / f"{LOCAL_PROFILE}.yaml").write_text(
        "provider: deployment\nlocality: local\n", encoding="utf-8")
    return tmp_path


def _listing(root, monkeypatch) -> dict:
    monkeypatch.setattr(endpoint_routes, "ROOT", root)
    router = app.Router()
    routes.register_all(router, routes.Deps(db=None))
    request = app.Request(method="GET", path="/api/endpoints", headers={},
                          body=b"", session="test-session")
    response = router.dispatch(request)
    assert response.status == 200, response.body
    return json.loads(response.body)


def test_the_panel_answers_local_and_remote_per_profile(panel_root, monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "a-worker-model")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    data = _listing(panel_root, monkeypatch)
    by_name = {entry["name"]: entry["effective"] for entry in data["profiles"]}

    assert by_name[PROFILE]["locality"] == "remote"
    assert by_name[PROFILE]["off_host"] is True
    assert by_name[PROFILE]["locality_source"] == "catalog"
    assert by_name[LOCAL_PROFILE]["locality"] == "local"
    assert by_name[LOCAL_PROFILE]["off_host"] is False
    assert by_name[LOCAL_PROFILE]["locality_source"] == "declared"
    assert by_name[LOCAL_PROFILE]["model"] is None, \
        "the panel holds no deployment model; it names what it can know"


def test_the_panel_renders_no_provider_key(panel_root, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-panel-must-not-render-this")
    data = _listing(panel_root, monkeypatch)
    rendered = json.dumps(data)
    assert "sk-panel-must-not-render-this" not in rendered
    assert "DEEPSEEK_API_KEY" in rendered  # the name is a fact, the value is not


# --- the gate: the real Scheduler records `config` and sends nothing ----------


class _StubSandbox:
    """The Attempt seam's container, stood in for: this case is the Scheduler's
    gate, not Docker (the seam owns the container, so a replaced loop replaces
    it too)."""

    @classmethod
    def create(cls, image, *, name, labels):
        return cls()

    def copy_in(self, src):
        pass

    def copy_out(self, dest):
        pass

    def destroy(self):
        pass


def test_a_task_with_a_remote_unconsented_endpoint_records_the_config_gate(
        conn, tmp_path, monkeypatch):
    """The real carry: gate ``config``, the three facts in the reason, and the
    model never called. Runs where a database exists."""
    from _support import _git, _project_row as project_row

    # A project whose file does not consent, and a remote endpoint for the
    # report Stage's profile.
    directory = tmp_path / "projects"
    directory.mkdir()
    (directory / f"{PROJECT}.yaml").write_text(
        "slug: demo\nowner: acme\nrepo: demo\ndefault_branch: main\n"
        "concurrency_limit: 1\n", encoding="utf-8")
    monkeypatch.setattr(projects, "PROJECTS_DIR", directory)

    root = tmp_path / "deployment"
    (root / "profiles" / "endpoints").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "providers.yaml").write_text(
        CATALOG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (root / "profiles" / "endpoints" / f"{CARRY_PROFILE}.yaml").write_text(
        "provider: deepseek\nmodel: a-model\n", encoding="utf-8")

    remote = tmp_path / "forge"
    (remote / "acme").mkdir(parents=True)
    bare = remote / "acme" / "demo.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", "main", cwd=seed)

    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES ('demo', 'acme', 'demo', 'main') RETURNING id").fetchone()[0]
    stages = [{"type": "report",
               "workers": [{"profile": CARRY_PROFILE, "paths": []}]}]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'write the note', 'a goal',"
        " '', %s::jsonb, 0, 'planner')", (json.dumps(stages),)).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()

    project = project_row(conn, project_id)
    forge = type("Forge", (), {
        "find_open_pull": lambda self, *a: None,
        "create_pull": lambda self, *a, **k: {
            "number": 1, "state": "open", "html_url": "http://forge.test/1",
            "head": {"ref": k.get("head", "")},
            "base": {"ref": k.get("base", "")}},
    })()
    deps = carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url="https://deployment.example.invalid/v1",
            model_id="deployment-model", api_key=None)),
        model_id="deployment-model",
        git_user="tomsquad-bot",
        git_token="not-a-real-token",
        forge_url=str(remote),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
        endpoints=endpoints.Resolver(root, root / "config" / "providers.yaml"),
    )

    def first_request(*, sandbox, briefing, profile, client, correlation,
                      deadline_s, endpoint_for=None, tiers=None):
        # The loop's own first act, without a model: the real loop resolves its
        # endpoint before it builds or sends a request.
        endpoint_for()
        raise AssertionError("the loop went on to send a request")

    monkeypatch.setattr(attempt, "Sandbox", _StubSandbox)
    monkeypatch.setattr(attempt, "run_worker", first_request)

    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None
    assert carry.carry(conn, claim, project, deps) == "failed"

    rows = conn.execute(
        "SELECT outcome, reason FROM attempts WHERE task_id = %s AND epoch = %s"
        " ORDER BY id", (task_id, claim.epoch)).fetchall()
    assert rows, "the Scheduler recorded no attempt"
    assert {row[0] for row in rows} == {"infra_error"}
    for _outcome, reason in rows:
        assert reason.startswith("config: "), reason
        assert PROJECT in reason and CARRY_PROFILE in reason
        assert REMOTE_HOST in reason