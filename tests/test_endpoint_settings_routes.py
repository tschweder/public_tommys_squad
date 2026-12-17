"""tests/test_endpoint_settings_routes.py — the Settings tab.

The Settings tab is the human's surface for Endpoint Settings: one place listing every
Agent Profile and the Planner with the endpoint that serves each, a form per
entry, and a form for the custom providers. The panel is the control plane
and this module is its server half, in exactly the shapes of
*Panel views*:

- ``GET /api/endpoints`` — every profile from ``profiles/*.yaml`` plus the
  Planner, each with its Endpoint Settings (``null`` when it has none) and the
  endpoint actually in force (``"settings"`` or ``"deployment"``), the catalog
  and custom providers with their source, ``LEVELS`` and the key *names* the
  builder published on its heartbeat;
- ``PUT /api/endpoints/<profile>`` — validate, **probe**, and only then write
  ``profiles/endpoints/<profile>.yaml``; a failed probe is a 422 and a timed-out
  one a 503, and neither writes a byte;
- ``POST /api/endpoints/<profile>/reset`` — remove the settings file, so the
  next request uses the deployment default again;
- ``PUT /api/providers/<name>`` — a custom provider, validated against the
  committed catalog.

Two properties hold it together and are proved here against a tmp tree,
never against the repository's own ``profiles/``:

- **Nothing is written before a passed probe.** The probe is the builder's,
  reached through the queue alone; it is stubbed here, and
  the tests assert both that a passed probe produces a file the resolver reads
  back *equal* and that every other verdict writes nothing at all.
- **The write is atomic and inside ``profiles/endpoints/`` only.** A save goes
  to a temp file in the same directory and ``os.replace`` puts it in place, so a
  crash leaves the old file or the new one. A profile's own file, ``prompts/``
  and ``config/`` are never touched, and a name that could escape the directory
  is refused before a path is built.

No key value is ever accepted or echoed: a body that carries one is refused
naming the field, never the value.

The route cases dispatch through the panel's own router (``app.Router``), so
its structural rules are exercised rather than restated: 401 without
a session and 403 without ``X-Requested-With`` are the router's answers, exactly
as ``planner_panel/public/api.js`` sends them.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, endpoints  # noqa: E402
from agentctl.agent import model  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import endpoints as endpoint_routes  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402

CATALOG = REPO / "config" / "providers.yaml"

# The Agent Profile the tests edit, and the Planner's reserved name.
PROFILE = "implementer"
PLANNER = "planner"

# The deployment default, which a profile with no Endpoint Settings uses. The
# panel does not hold these values (``providers.env`` belongs to the
# builder and to ``tph`` only), so the test sets them where the resolver reads
# them: the environment.
DEPLOYMENT_BASE = "https://deployment.example.invalid/v1"
DEPLOYMENT_MODEL = "deployment-model"

# The Planner's deployment default is its own pair — ``PLANNER_*``, as a
# Worker's is ``WORKER_*`` — and never the Worker's, so a test can tell which
# pair served (planning and implementation are separate).
PLANNER_DEPLOYMENT_BASE = "https://planner.example.invalid/v1"
PLANNER_DEPLOYMENT_MODEL = "planner-deployment-model"

# The file the Planner's settings are, and the layer they were rendered
# into before. The layer belonged to the deleted harness; the
# Planner's endpoint is a profile setting.
PLANNER_FILE = "planner.yaml"
PATCH_FILE = "harness.patch.yml"

# A key *value* — never a real key, and never accepted by any route.
FAKE_KEY = "sk-not-a-real-key-0123456789"

# The three probe verdicts the route distinguishes (``request_probe``).
PASSED = {"state": "passed", "detail": "answered by fake-model",
          "models": ["fake-model"]}
FAILED = {"state": "failed",
          "detail": "model: HTTP 404 — the model does not exist", "models": []}
TIMEOUT = {"state": "timeout",
           "detail": "the builder did not answer — is it running?", "models": []}

# A custom provider body every rule accepts (``endpoints.validate_provider``).
PROVIDER = {
    "api": "openai-chat",
    "base_url": "http://gpu-box.invalid:8000/v1",
    "api_key_env": "LAB_VLLM_API_KEY",
    "thinking_format": "qwen-chat-template",
    "levels": {"off": "off", "minimal": None, "low": None, "medium": None,
               "high": "high", "xhigh": None, "max": None},
    "temperature": "always",
    "tool_choice": True,
    "passback": "none",
}


# --- the tmp tree: profiles/, prompts/ and the committed catalog ----------------

# The endpoint's directory every route may write, and nothing else (HARD RULES).
ENDPOINTS_DIR = ("profiles", "endpoints")


@pytest.fixture
def root(tmp_path):
    """A throwaway root: the catalog, one Agent Profile, and ``profiles/endpoints/``.

    Nothing here ever writes to the repository's own ``profiles/``: a test that
    did would be editing the manager repo it is proving (AGENTS.md section 6).
    """
    (tmp_path / "config").mkdir()
    shutil.copy(CATALOG, tmp_path / "config" / "providers.yaml")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "implementer.md").write_text(
        "You are the implementer.\n", encoding="utf-8")
    (tmp_path / "profiles").mkdir()
    # A custom profile names its project (there is no global scope for
    # one), so the fixture profile is project-scoped and the route lists it.
    (tmp_path / "profiles" / f"{PROFILE}.yaml").write_text(
        f"name: {PROFILE}\n"
        "stage: implementation\n"
        "scope: project:acme\n"
        "system_prompt: prompts/implementer.md\n"
        "allowed_tools: [read_file, write_file, list_dir, run]\n"
        "max_turns: 40\n"
        "timeout: 900\n",
        encoding="utf-8")
    (tmp_path / "profiles" / "endpoints").mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def _deployment(monkeypatch):
    """The deployment default a profile without settings falls back to.

    The Planner's default is ``PLANNER_*`` and the Workers' is
    ``WORKER_*``, so both pairs are set and neither is the other.
    """
    monkeypatch.setenv("WORKER_BASE_URL", DEPLOYMENT_BASE)
    monkeypatch.setenv("WORKER_MODEL_ID", DEPLOYMENT_MODEL)
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    monkeypatch.setenv("PLANNER_BASE_URL", PLANNER_DEPLOYMENT_BASE)
    monkeypatch.setenv("PLANNER_MODEL_ID", PLANNER_DEPLOYMENT_MODEL)
    monkeypatch.delenv("PLANNER_API_KEY", raising=False)
    # A default that points anywhere but a loopback: a route that spent the
    # default on a real request would fail here rather than reach out.
    monkeypatch.setenv("DEFAULT_AGENT_BASE_URL", DEPLOYMENT_BASE)
    monkeypatch.setenv("DEFAULT_AGENT_MODEL_ID", DEPLOYMENT_MODEL)
    monkeypatch.delenv("DEFAULT_AGENT_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch, tmp_path):
    """A pristine debug sink, and no Planner skills volume to rebuild.

    ``routes.register_all`` rebuilds the approved Planner skills when its mount
    exists; a test must not have that volume created for it.
    """
    monkeypatch.setattr(skills_routes, "PLANNER_SKILLS_ROOT",
                        str(tmp_path / "no-volume"))
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


# --- helpers --------------------------------------------------------------------


def settings(model="fake-model", **extra) -> dict:
    """Valid Endpoint Settings for the catalog's ``vllm`` provider.

    ``vllm`` names no public address, so the settings give one — the settings
    the Settings tab's form would send.
    """
    data = {"provider": "vllm", "model": model,
            "base_url": "http://127.0.0.1:9/v1"}
    data.update(extra)
    return data


def providers_for(root) -> dict:
    """Every provider a profile may name under ``root``: the committed catalog."""
    return endpoints.load_catalog(root / "config" / "providers.yaml")


def settings_path(root, name=PROFILE) -> Path:
    return root.joinpath(*ENDPOINTS_DIR) / f"{name}.yaml"


def written(root, name=PROFILE):
    """What the routes left on disk, or None when they wrote nothing."""
    path = settings_path(root, name)
    return path.read_text(encoding="utf-8") if path.exists() else None


def stub_probe(monkeypatch, answer):
    """Stub the builder's probe and record what it was asked.

    The panel never sends the probe itself: it inserts a queue row and the
    builder answers. Only that answer is faked here.
    """
    seen = []

    def stub(connection, profile, settings, actor, **kwargs):
        seen.append({"profile": profile, "settings": settings, "actor": actor})
        return dict(answer) if isinstance(answer, dict) else answer(profile, settings)

    monkeypatch.setattr(endpoint_routes.probes, "request_probe", stub)
    return seen


@contextmanager
def _db(connection):
    """``deps.db()`` around the test's own connection, as the panel's is."""
    yield connection


def call(root, connection, method, path, *, body=None, session="test-session",
         csrf=True, monkeypatch):
    """One request through the panel's own router, with the routes rooted at ``root``."""
    monkeypatch.setattr(endpoint_routes, "ROOT", root)
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    router = app.Router()
    routes.register_all(router, routes.Deps(db=lambda: _db(connection)))
    request = app.Request(method=method, path=path, headers=headers,
                          body=b"" if body is None else body, session=session)
    return router.dispatch(request)


def put(root, connection, name, body, *, session="test-session", csrf=True,
        monkeypatch):
    return call(root, connection, "PUT", f"/api/endpoints/{name}",
                body=json.dumps(body).encode("utf-8"), session=session,
                csrf=csrf, monkeypatch=monkeypatch)


def reset(root, connection, name=PROFILE, *, monkeypatch):
    # The *Panel views* contract declares no request payload for this
    # route and ``_reset_handler`` never reads one, so the ``{}`` this helper
    # used to send satisfied nothing. The CSRF rule is the ``x-requested-with``
    # header ``call()`` already sets, never a body.
    return call(root, connection, "POST", f"/api/endpoints/{name}/reset",
                monkeypatch=monkeypatch)


def save_provider(root, connection, name, body, *, monkeypatch):
    return call(root, connection, "PUT", f"/api/providers/{name}",
                body=json.dumps(body).encode("utf-8"), monkeypatch=monkeypatch)


def listing(root, connection, *, monkeypatch):
    response = call(root, connection, "GET", "/api/endpoints",
                    monkeypatch=monkeypatch)
    assert response.status == 200, response.body
    return json.loads(response.body)


# --- 1. the read: the shape of *Panel views* ------------------------------------


def test_the_list_answers_the_panel_views_shape(root, conn, monkeypatch):
    data = listing(root, conn, monkeypatch=monkeypatch)

    assert set(data) == {"profiles", "planner", "providers", "levels", "key_names"}
    assert [entry["name"] for entry in data["profiles"]] == [PROFILE]
    entry = data["profiles"][0]
    assert set(entry) == {"name", "stage", "settings", "effective"}
    assert entry["stage"] == "implementation"
    assert entry["settings"] is None, "no settings file yet"
    assert entry["effective"] == {"provider": endpoints.DEPLOYMENT, "model": None,
                                  "base_url": None, "version": None,
                                  "source": "deployment", "locality": None,
                                  "off_host": None, "locality_source": None}
    assert set(data["planner"]) == {"settings", "effective", "temperature_supported"}
    assert data["planner"]["settings"] is None
    assert data["planner"]["effective"]["source"] == "deployment"
    # The Planner's runtime is TPH, which has the field the old layer had
    # no room for.
    assert data["planner"]["temperature_supported"] is True
    assert data["levels"] == list(endpoints.LEVELS)
    assert data["key_names"] == [], "no builder has beaten yet"


def test_the_providers_carry_their_source_and_every_provider_key(root, conn,
                                                                monkeypatch):
    data = listing(root, conn, monkeypatch=monkeypatch)

    found = {entry["name"]: entry for entry in data["providers"]}
    assert "vllm" in found, "the committed catalog is listed"
    assert set(found["vllm"]) == {"name", "source", *endpoints.PROVIDER_KEYS,
                                  *endpoints.OPTIONAL_PROVIDER_KEYS}
    assert found["vllm"]["source"] == "catalog"
    assert found["vllm"]["api"] == "openai-chat"


def test_an_existing_settings_file_is_listed_with_its_effective_endpoint(
        root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch).status == 200

    entry = listing(root, conn, monkeypatch=monkeypatch)["profiles"][0]

    assert entry["settings"]["model"] == "fake-model"
    assert entry["settings"]["provider"] == "vllm"
    assert entry["effective"]["source"] == "settings"
    assert entry["effective"]["provider"] == "vllm"
    assert entry["effective"]["model"] == "fake-model"
    assert entry["effective"]["base_url"] == "http://127.0.0.1:9/v1"
    assert entry["effective"]["version"] == endpoints.validate_endpoint(
        PROFILE, settings(), providers=providers_for(root)).version


# --- 2. the save: probed, then written atomically -------------------------------


def test_a_valid_put_whose_probe_passes_writes_a_file_the_resolver_reads_back_equal(
        root, conn, monkeypatch):
    seen = stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    body = json.loads(response.body)
    # The answer also says when the save takes effect — the next request.
    assert set(body) == {"ok", "version", "probe", "applies", "note"}
    assert body["ok"] is True
    assert body["probe"] == PASSED

    # The probe was asked about this profile, with exactly the settings about to
    # be saved, and never by the panel's own hand.
    assert len(seen) == 1
    assert seen[0]["profile"] == PROFILE
    assert seen[0]["settings"]["model"] == "fake-model"
    assert seen[0]["actor"] == "panel"

    # The resolver — the builder's own reader — reads back the same endpoint.
    expected = endpoints.validate_endpoint(PROFILE, settings(),
                                           providers=providers_for(root))
    resolved = endpoints.Resolver(root, root / "config" / "providers.yaml") \
        .resolve(PROFILE)
    assert resolved.version == body["version"] == expected.version
    assert endpoints.canonical(resolved) == endpoints.canonical(expected)

    data = yaml.safe_load(written(root))
    assert data["provider"] == "vllm"
    assert data["model"] == "fake-model"
    assert FAKE_KEY not in written(root)


def test_a_failed_probe_is_422_and_writes_nothing(root, conn, monkeypatch):
    stub_probe(monkeypatch, FAILED)

    response = put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)

    assert response.status == 422
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["error"] == FAILED["detail"]
    assert body["probe"] == FAILED, "the frontend reads probe.detail and probe.models"
    assert written(root) is None


def test_a_timeout_is_503_with_the_probe_and_writes_nothing(root, conn, monkeypatch):
    stub_probe(monkeypatch, TIMEOUT)

    response = put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)

    assert response.status == 503
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["probe"] == TIMEOUT
    assert body["error"] == TIMEOUT["detail"]
    assert written(root) is None


def test_the_probe_is_asked_before_anything_is_written(root, conn, monkeypatch):
    """Order is the guarantee: a probe that never answers writes no file."""
    def explode(profile, settings):
        assert written(root) is None, "the file was written before the probe"
        return FAILED

    stub_probe(monkeypatch, explode)

    response = put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)

    assert response.status == 422
    assert written(root) is None


def test_the_write_is_atomic_through_os_replace(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    seen = {}
    real_replace = endpoint_routes.os.replace

    def spy(source, target):
        seen["source"] = Path(source)
        seen["target"] = Path(target)
        return real_replace(source, target)

    monkeypatch.setattr(endpoint_routes.os, "replace", spy)
    assert put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch).status == 200

    assert seen["target"] == settings_path(root)
    assert seen["source"].parent == settings_path(root).parent
    assert seen["source"] != seen["target"]
    assert not seen["source"].exists(), "the temp file is gone after the replace"


def test_an_os_replace_that_raises_leaves_the_old_file(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings("first-model"),
               monkeypatch=monkeypatch).status == 200
    before = written(root)

    def refuse(source, target):
        raise OSError("the disk is full")

    monkeypatch.setattr(endpoint_routes.os, "replace", refuse)
    response = put(root, conn, PROFILE, settings("second-model"),
                   monkeypatch=monkeypatch)

    assert response.status == 500
    assert written(root) == before, "the old settings file is untouched"
    assert sorted(p.name for p in settings_path(root).parent.iterdir()) == \
        [f"{PROFILE}.yaml"], "no half-written temp file survives"


# --- 3. the refusals: the body, the name and the key ----------------------------


def test_an_invalid_body_is_400_naming_the_key_and_writes_nothing(root, conn,
                                                                 monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(temperature_unit="celsius"),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert "temperature_unit" in json.loads(response.body)["error"]
    assert written(root) is None


def test_an_unknown_provider_is_400_and_writes_nothing(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE,
                   {"provider": "no-such-provider", "model": "fake-model"},
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert "no-such-provider" in json.loads(response.body)["error"]
    assert written(root) is None


def test_a_key_shaped_value_is_refused_and_never_echoed(root, conn, monkeypatch):
    """A key is only ever named, never accepted and never returned."""
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(api_key_env=FAKE_KEY),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    body = json.loads(response.body)
    assert "api_key_env" in body["error"], "the refusal names the field"
    assert FAKE_KEY not in response.body.decode("utf-8"), "the value is echoed back"
    assert written(root) is None


def test_a_key_shaped_value_in_an_unknown_field_is_refused(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(api_key=FAKE_KEY),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert "api_key" in json.loads(response.body)["error"]
    assert FAKE_KEY not in response.body.decode("utf-8")
    assert written(root) is None


@pytest.mark.parametrize("name", ["..", "..%2F..%2Fescape", "Upper", "a b"])
def test_a_name_that_is_not_a_safe_file_name_is_400(root, conn, name, monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, name, settings(), monkeypatch=monkeypatch)

    assert response.status == 400
    assert json.loads(response.body)["ok"] is False
    assert written(root) is None
    assert not (root / "escape.yaml").exists()
    assert list(root.parent.glob("*.yaml")) == []


def test_an_unknown_profile_is_404_and_writes_nothing(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, "absent", settings(), monkeypatch=monkeypatch)

    assert response.status == 404
    assert json.loads(response.body)["ok"] is False
    assert written(root, "absent") is None


def test_no_route_writes_outside_the_endpoints_directory(root, conn, monkeypatch):
    """HARD RULES: only ``profiles/endpoints/*.yaml`` is ever written."""
    def snapshot():
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    before = snapshot()
    stub_probe(monkeypatch, PASSED)

    put(root, conn, PROFILE, settings(unknown_key=1), monkeypatch=monkeypatch)
    put(root, conn, "..%2Fescape", settings(), monkeypatch=monkeypatch)
    put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)
    save_provider(root, conn, "lab-vllm", PROVIDER, monkeypatch=monkeypatch)
    reset(root, conn, monkeypatch=monkeypatch)

    after = snapshot()
    changed = {path for path in set(before) | set(after)
               if before.get(path) != after.get(path)}
    assert changed, "the routes wrote nothing at all"
    for path in changed:
        assert path.parent == root.joinpath(*ENDPOINTS_DIR), \
            f"{path} is outside profiles/endpoints/"


# --- 4. the reset ---------------------------------------------------------------


def test_reset_removes_the_file_and_the_resolver_falls_back_to_the_default(
        root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch).status == 200
    assert settings_path(root).is_file()

    response = reset(root, conn, monkeypatch=monkeypatch)

    assert response.status == 200
    body = json.loads(response.body)
    assert body["ok"] is True and body["applies"] == "next_request", body
    assert written(root) is None
    resolved = endpoints.Resolver(root, root / "config" / "providers.yaml") \
        .resolve(PROFILE)
    assert resolved.provider.name == endpoints.DEPLOYMENT
    assert resolved.model == DEPLOYMENT_MODEL
    assert resolved.base_url is None
    assert resolved.provider.base_url == DEPLOYMENT_BASE, \
        "the deployment default carries its address on its provider"


def test_resetting_when_there_is_no_file_is_fine(root, conn, monkeypatch):
    response = reset(root, conn, monkeypatch=monkeypatch)

    assert response.status == 200
    body = json.loads(response.body)
    assert body["ok"] is True and body["applies"] == "next_request", body


def test_reset_removes_the_planners_settings_too(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    body = {"provider": "vllm", "model": "planner-model",
            "base_url": "http://127.0.0.1:9/v1"}
    assert put(root, conn, PLANNER, body, monkeypatch=monkeypatch).status == 200
    assert settings_path(root, PLANNER).is_file()

    assert reset(root, conn, PLANNER, monkeypatch=monkeypatch).status == 200

    assert written(root, PLANNER) is None
    assert listing(root, conn, monkeypatch=monkeypatch)["planner"]["settings"] is None


# --- 5. the custom providers ----------------------------------------------------


def test_a_custom_provider_named_like_a_catalog_one_is_400(root, conn, monkeypatch):
    response = save_provider(root, conn, "vllm", PROVIDER, monkeypatch=monkeypatch)

    assert response.status == 400
    assert "vllm" in json.loads(response.body)["error"]
    assert not (root.joinpath(*ENDPOINTS_DIR) / "providers.yaml").exists()


def test_a_custom_provider_is_written_and_listed_as_custom(root, conn, monkeypatch):
    response = save_provider(root, conn, "lab-vllm", PROVIDER, monkeypatch=monkeypatch)

    assert response.status == 200
    assert json.loads(response.body) == {"ok": True}
    stored = yaml.safe_load(
        (root.joinpath(*ENDPOINTS_DIR) / "providers.yaml").read_text(encoding="utf-8"))
    assert stored["lab-vllm"]["api_key_env"] == "LAB_VLLM_API_KEY"
    assert "sk-" not in json.dumps(stored), "a key value reached the file"

    found = {entry["name"]: entry for entry
             in listing(root, conn, monkeypatch=monkeypatch)["providers"]}
    assert found["lab-vllm"]["source"] == "custom"
    assert found["vllm"]["source"] == "catalog", "the catalog is still listed"

    # A profile may now name it: the one validation the resolver uses accepts
    # settings that name the custom provider, with no base URL of their own.
    catalog = providers_for(root)
    custom = endpoints.load_custom(root, catalog=catalog)
    endpoint = endpoints.validate_endpoint(
        PROFILE, {"provider": "lab-vllm", "model": "lab-model",
                  "locality": "remote"},
        providers={**catalog, **custom})
    assert endpoint.provider.name == "lab-vllm"
    assert endpoint.base_url is None
    assert endpoint.provider.base_url == PROVIDER["base_url"]


def test_a_provider_in_use_may_be_changed_and_is_never_removed(root, conn,
                                                               monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert save_provider(root, conn, "lab-vllm", PROVIDER,
                         monkeypatch=monkeypatch).status == 200
    own = {"provider": "lab-vllm", "model": "lab-model",
           "locality": "remote",
           "base_url": "http://gpu-box.invalid:8000/v1"}
    assert put(root, conn, PROFILE, own, monkeypatch=monkeypatch).status == 200

    # Changing a provider a settings file names is allowed: the next request
    # re-reads both files.
    changed = dict(PROVIDER, thinking_format="openai")
    assert save_provider(root, conn, "lab-vllm", changed,
                         monkeypatch=monkeypatch).status == 200
    # Saving another provider does not remove the one in use.
    other = dict(PROVIDER, api_key_env="OTHER_LAB_API_KEY")
    assert save_provider(root, conn, "other-lab", other,
                         monkeypatch=monkeypatch).status == 200

    stored = yaml.safe_load(
        (root.joinpath(*ENDPOINTS_DIR) / "providers.yaml").read_text(encoding="utf-8"))
    assert set(stored) == {"lab-vllm", "other-lab"}
    assert stored["lab-vllm"]["thinking_format"] == "openai"
    resolved = endpoints.Resolver(root, root / "config" / "providers.yaml") \
        .resolve(PROFILE)
    assert resolved.provider.name == "lab-vllm"
    assert resolved.provider.thinking_format == "openai"


def test_a_provider_body_with_a_key_shaped_value_is_refused(root, conn, monkeypatch):
    response = save_provider(root, conn, "lab-vllm",
                             dict(PROVIDER, api_key_env=FAKE_KEY),
                             monkeypatch=monkeypatch)

    assert response.status == 400
    assert "api_key_env" in json.loads(response.body)["error"]
    assert FAKE_KEY not in response.body.decode("utf-8")
    assert not (root.joinpath(*ENDPOINTS_DIR) / "providers.yaml").exists()


# --- 6. the router's own structural rules ---------------------------------------


def test_the_routes_need_a_session(root, conn, monkeypatch):
    response = call(root, conn, "GET", "/api/endpoints", session=None,
                    monkeypatch=monkeypatch)

    assert response.status == 401
    assert json.loads(response.body) == {"error": "authentication required"}


def test_a_put_needs_the_custom_header(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(), csrf=False,
                   monkeypatch=monkeypatch)

    assert response.status == 403
    assert written(root) is None


def test_a_provider_put_needs_the_custom_header(root, conn, monkeypatch):
    response = call(root, conn, "PUT", "/api/providers/lab-vllm",
                    body=json.dumps(PROVIDER).encode("utf-8"), csrf=False,
                    monkeypatch=monkeypatch)

    assert response.status == 403
    assert not (root.joinpath(*ENDPOINTS_DIR) / "providers.yaml").exists()


# --- 7. the component's own events ---------------------------------------------


def test_a_save_emits_the_old_and_the_new_version(root, conn, monkeypatch):
    events = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda *args, **kwargs: events.append((args, kwargs)))
    stub_probe(monkeypatch, PASSED)

    assert put(root, conn, PROFILE, settings("first-model"),
               monkeypatch=monkeypatch).status == 200
    first = json.loads(put(root, conn, PROFILE, settings("second-model"),
                           monkeypatch=monkeypatch).body)["version"]

    saves = [kwargs for args, kwargs in events
             if args[:2] == ("panel", "panel.endpoint_saved")]
    assert len(saves) == 2, events
    assert saves[0]["profile"] == PROFILE
    assert saves[0]["old_version"] is None
    assert saves[1]["old_version"] == saves[0]["new_version"]
    assert saves[1]["new_version"] == first


def test_a_reset_emits_panel_endpoint_reset(root, conn, monkeypatch):
    events = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda *args, **kwargs: events.append((args, kwargs)))

    reset(root, conn, monkeypatch=monkeypatch)

    assert any(args[:2] == ("panel", "panel.endpoint_reset")
               and kwargs.get("profile") == PROFILE for args, kwargs in events), events


# --- 8. the frontend the routes must fit ----------------------------------------


def test_the_settings_view_never_builds_html_from_data():
    """*Panel views*: API data is rendered as text, never as HTML."""
    text = (REPO / "planner_panel" / "public" / "view-endpoints.js") \
        .read_text(encoding="utf-8")

    assert "innerHTML" not in text


# --- 9. the key selection and the header it really produces ---------------------
#
# The frontend's key selection once offered "No key — a keyless server" and its
# hint promised that "No Authorization header is sent.", but that selection
# omits ``api_key_env`` from the payload it sends — and
# ``endpoints.validate_endpoint`` reads an omitted variable as *inherit the
# provider's own key variable*, never as "no key" (an explicit empty string is
# refused). The real header builder (``model._endpoint_headers``) therefore
# sends ``Authorization`` with the builder's value for the provider's variable,
# including to an overridden base URL: the displayed promise and the behaviour
# disagree.
#
# These cases drive the real seam — the exact payload the
# rendered selection produces, through the real validator and the real header
# builder. The frontend file is read as the source of the text a person reads
# and of the payload rule; it is never restated here.

VIEW = REPO / "planner_panel" / "public" / "view-endpoints.js"

# The provider whose entry the Settings form lists, and the variable its catalog
# entry names (config/providers.yaml). ``vllm`` names no public address, so a
# profile's settings give one.
KEY_PROVIDER = "vllm"
KEY_ENV = "VLLM_API_KEY"

# A value the test puts in the environment as ``providers.env`` would — never a
# real key, and never accepted or echoed by any route.
KEY_VALUE = "a-value-from-providers-env"

# The payload the rendered key selection produces, less ``api_key_env``.
BASE_PAYLOAD = {"provider": KEY_PROVIDER, "model": "fake-model",
                "base_url": "http://127.0.0.1:9/v1"}

# The frontend's payload rule: a variable is named only when one is selected, so
# the selection whose value is '' sends no ``api_key_env`` key at all.
PAYLOAD_RULE = r"if \(keySel\.value\) out\.api_key_env = keySel\.value;"


def view_source() -> str:
    return VIEW.read_text(encoding="utf-8")


def key_payload(value: str) -> dict:
    """The exact payload the rendered key selection of this value produces."""
    data = dict(BASE_PAYLOAD)
    if value:
        data["api_key_env"] = value
    return data


def rendered_text(expr: str, source: str, name: str = KEY_ENV) -> str:
    """The text a person reads, from the frontend expression that builds it.

    The frontend writes a literal, a template literal, or a call to
    ``inheritLabel()`` — which is the one template that text comes from.
    """
    expr = expr.strip()
    literal = re.fullmatch(r"'([^']*)'", expr) or re.fullmatch(r'"([^"]*)"', expr)
    if literal:
        return literal.group(1)
    if expr.startswith("inheritLabel("):
        return re.sub(r"\$\{[^}]*\}", name, inherit_template(source))
    template = re.search(r"`([^`]*)`", expr)
    if template:
        return re.sub(r"\$\{[^}]*\}", name, template.group(1))
    raise AssertionError(f"the frontend builds this text as {expr!r}: model it here")


def inherit_template(source: str) -> str:
    """The one template the inherit selection's text is rendered from."""
    match = re.search(r"function inheritLabel\([^)]*\)\s*\{\s*return `([^`]*)`",
                      source)
    assert match, "view-endpoints.js declares no inheritLabel() template"
    return match.group(1)


def no_key_texts(source: str) -> list:
    """Every text rendered for the selection whose value is ''.

    The option's own label and the field hint beside it: both are what the human
    reads for that one selection.
    """
    option = re.search(r"h\('option', \{ value: '', text: (?P<expr>[^\n]+?) \}\)",
                       source)
    assert option, "the no-key option is gone: model its replacement here"
    hint = re.search(r"keySel\.value === ''\s*\n\s*\? (?P<expr>[^\n]+?)\n\s*:",
                     source)
    assert hint, "the no-key hint is gone: model its replacement here"
    return [rendered_text(option.group("expr"), source),
            rendered_text(hint.group("expr"), source)]


def test_the_frontend_names_a_variable_only_when_one_is_chosen():
    """``key_payload()`` models the frontend's own rule; keep the two together."""
    assert re.search(PAYLOAD_RULE, view_source()), \
        "the payload builder changed: key_payload() models it, update both"


def test_the_no_key_selection_promises_exactly_what_its_payload_does(root,
                                                                     monkeypatch):
    """The failing case: the rendered text versus the real behaviour."""
    source = view_source()
    payload = key_payload("")
    assert "api_key_env" not in payload, \
        "the empty selection now names a variable: this test must model it"

    # The real validator fills the omitted variable in with the provider's own.
    endpoint = endpoints.validate_endpoint(PROFILE, payload,
                                           providers=providers_for(root))
    # ... and the real header builder sends the builder's value for it.
    monkeypatch.setenv(KEY_ENV, KEY_VALUE)
    headers = model._endpoint_headers(endpoint)

    assert endpoint.api_key_env == KEY_ENV, "the validator no longer inherits"
    assert headers["Authorization"] == f"Bearer {KEY_VALUE}", headers

    # No text rendered for this selection may promise less than that.
    for text in no_key_texts(source):
        assert not re.search(r"\bno\s+(authorization\s+)?header\b", text, re.I), \
            f"the rendered text promises no header, and one is sent: {text!r}"


def test_the_inherit_selection_names_the_variable_and_the_header(root, monkeypatch):
    """A selection that means "inherit the provider key" says so."""
    source = view_source()
    endpoint = endpoints.validate_endpoint(PROFILE, key_payload(""),
                                           providers=providers_for(root))
    monkeypatch.setenv(KEY_ENV, KEY_VALUE)
    headers = model._endpoint_headers(endpoint)
    assert headers.get("Authorization"), "the header builder sent none: the case is moot"

    texts = no_key_texts(source)
    assert texts, "no text is rendered for the inherit selection"
    for text in texts:
        assert KEY_ENV in text, \
            f"the rendered text does not name the inherited variable: {text!r}"
        assert re.search(r"authorization", text, re.I), \
            f"the rendered text does not say a header is sent: {text!r}"


def test_a_named_key_selection_makes_no_claim_and_sends_its_own_variable(
        root, monkeypatch):
    """The selections that name a variable make no claim this test cannot check."""
    source = view_source()
    named = re.search(r"h\('option', \{ value: n, text: (?P<expr>[^\n]+?) \}\)",
                      source)
    assert named, "the named key option is gone: model its replacement here"
    text = rendered_text(named.group("expr"), source, name="OPENAI_API_KEY")
    assert not re.search(r"authoriz|header", text, re.I), \
        f"a named selection makes a credential claim this test does not check: {text!r}"

    endpoint = endpoints.validate_endpoint(
        PROFILE, key_payload("OPENAI_API_KEY"), providers=providers_for(root))
    monkeypatch.setenv("OPENAI_API_KEY", KEY_VALUE)
    assert model._endpoint_headers(endpoint)["Authorization"] == \
        f"Bearer {KEY_VALUE}"


def test_an_explicit_empty_key_variable_is_still_refused(root):
    """The schema makes no keyless override: an empty variable is invalid today."""
    with pytest.raises(endpoints.EndpointError):
        endpoints.validate_endpoint(PROFILE,
                                    {**key_payload(""), "api_key_env": ""},
                                    providers=providers_for(root))


# --- 10. the cut-over to TPH ----------------------------------------------------
#
# The Planner's runtime is TPH, and the old rule — the
# panel renders the Planner's endpoint into a layer read at its next start —
# no longer describes it: TPH resolves the Planner's endpoint like a Worker
# profile, before every request, so the layer stops
# being written, the restart is no longer needed and the tab no longer offers
# it. The hardware is proved here against a tmp tree, a stubbed probe and the
# repository's own frontend read as text — never restated from it.

#: The Planner's launch token, which the panel's own ``/tph/`` proxy adds to
#: every request it relays. A throwaway value.
TPH_TOKEN = "c194-tph-token"  # noqa: S105 - a throwaway test credential

#: Who answers "applies to the next request", in the panel's own words. The
#: route says it, and the Settings tab shows it: both are read below.
NEXT_REQUEST = "next request"


def planner_path(root) -> Path:
    return root.joinpath(*ENDPOINTS_DIR) / PLANNER_FILE


def layer_path(root) -> Path:
    """The layer the Planner's settings were rendered into before."""
    return root.joinpath(*ENDPOINTS_DIR) / PATCH_FILE


def planner_files(root) -> list:
    return sorted(path.name for path in root.joinpath(*ENDPOINTS_DIR).iterdir())


def planner_settings(**extra) -> dict:
    """Valid Planner Endpoint Settings — the form's payload for the Planner."""
    data = settings(model="planner-model")
    data.update(extra)
    return data


def test_a_planner_save_writes_its_own_profile_file_and_no_patch_layer(
        root, conn, monkeypatch):
    """The Planner's endpoint is a profile setting beside the
    profiles, and nothing renders it into a patch layer read at boot."""
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PLANNER, planner_settings(), monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert planner_path(root).is_file(), "the Planner's settings file was not written"
    saved = yaml.safe_load(planner_path(root).read_text(encoding="utf-8"))
    assert saved["model"] == "planner-model"
    assert not layer_path(root).exists(), "the patch layer is still rendered"
    assert planner_files(root) == [PLANNER_FILE], planner_files(root)


def test_a_planner_save_answers_that_it_applies_to_the_next_request(
        root, conn, monkeypatch):
    """Resolved before every request, so the answer says
    so — and no restart is asked for, because there is nothing to restart."""
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PLANNER, planner_settings(), monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    body = json.loads(response.body)
    assert body["ok"] is True
    assert body["applies"] == "planner", body
    assert NEXT_REQUEST in body["note"], body
    assert "restart_required" not in body, \
        "the Planner's endpoint takes effect on the next request"


def test_a_worker_save_answers_in_the_same_words(root, conn, monkeypatch):
    """One answer for both rows: a Worker's change has always reached the next
    request, and the Planner's now does too."""
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(), monkeypatch=monkeypatch)

    body = json.loads(response.body)
    assert body["applies"] == "next_request", body
    assert NEXT_REQUEST in body["note"], body


def test_a_planner_reset_removes_its_file_and_answers_the_next_request(
        root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PLANNER, planner_settings(),
               monkeypatch=monkeypatch).status == 200
    assert planner_path(root).is_file()

    response = reset(root, conn, PLANNER, monkeypatch=monkeypatch)

    body = json.loads(response.body)
    assert response.status == 200, response.body
    assert body["ok"] is True
    assert body["applies"] == "planner", body
    assert "restart_required" not in body, body
    assert not planner_path(root).exists()
    assert not layer_path(root).exists()
    served = listing(root, conn, monkeypatch=monkeypatch)["planner"]
    assert served["settings"] is None
    assert served["effective"]["source"] == "deployment"


def test_a_planner_save_keeps_what_the_human_typed_that_the_layer_dropped(
        root, conn, monkeypatch):
    """The Planner's temperature was once refused because the old provider schema had
    none. TPH's client has one (it reuses the Worker loop), so
    the value is kept — a field the runtime applies is no longer refused."""
    stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PLANNER, planner_settings(temperature=0.3),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert yaml.safe_load(planner_path(root).read_text(encoding="utf-8"))[
        "temperature"] == 0.3
    assert listing(root, conn, monkeypatch=monkeypatch)["planner"][
        "temperature_supported"] is True


def test_the_planner_resolves_from_its_own_file_like_a_worker_profile(
        root, conn, monkeypatch):
    """The Planner is a profile to the one resolver — the file
    is read before its next request, with no restart and no layer in between."""
    stub_probe(monkeypatch, PASSED)
    put(root, conn, PLANNER, planner_settings(model="first-planner-model"),
        monkeypatch=monkeypatch)
    resolver = endpoints.Resolver(root, root / "config" / "providers.yaml")
    assert resolver.resolve(PLANNER).model == "first-planner-model"

    put(root, conn, PLANNER, planner_settings(model="second-planner-model"),
        monkeypatch=monkeypatch)

    assert resolver.resolve(PLANNER).model == "second-planner-model", \
        "the next request must see the saved change"
    assert resolver.resolve(PLANNER).version == endpoints.load_endpoint(
        root, PLANNER, providers=providers_for(root)).version


def test_a_planner_with_no_file_falls_back_to_the_planner_deployment_pair(
        root, conn, monkeypatch):
    """The Planner resolves like a Worker, with
    ``PLANNER_*`` as the deployment default — never ``WORKER_*``."""
    served = listing(root, conn, monkeypatch=monkeypatch)["planner"]

    resolved = endpoints.Resolver(root, root / "config" / "providers.yaml")
    resolved = resolved.resolve(PLANNER)
    assert resolved.model == PLANNER_DEPLOYMENT_MODEL
    assert resolved.provider.base_url == PLANNER_DEPLOYMENT_BASE
    assert resolved.api_key_env == "PLANNER_API_KEY"
    assert served["effective"]["source"] == "deployment"
    # ... while a Worker profile still falls back to its own pair.
    worker = endpoints.Resolver(root, root / "config" / "providers.yaml")
    worker = worker.resolve(PROFILE)
    assert worker.model == DEPLOYMENT_MODEL
    assert worker.provider.base_url == DEPLOYMENT_BASE


def test_a_planner_turn_after_the_save_uses_the_new_model(root, conn, monkeypatch):
    """Save through the route, then one real TPH turn —
    ``agentctl.tph.loop.run_turn``, the loop TPH's service runs — and the model
    request the turn makes names the model just saved.

    The turn resolves its endpoint through :class:`endpoints.Resolver` over the
    tree the panel just wrote, before its request: no layer,
    no restart, nothing between the save and the next request. Its session is a
    recording store, because the Queue is not this case's subject.
    """
    from agentctl.agent.model import ModelClient as model_client_class
    from agentctl.testing.fake_model import FakeModel
    from agentctl.tph import loop as tph_loop
    from agentctl.tph import sessions as tph_sessions

    def responder(request):
        # The turn ends with `reply`, in one request: a plain answer would
        # earn a notice and a second request.
        return {"content": None, "tool_calls": [
            {"name": "reply", "arguments": {"message": "saved."}}]}

    class Recording:
        """TPH's ``conn`` for one turn: the events it appends, kept in order."""

        def __init__(self):
            self.appended = []

    recording = Recording()

    def events(connection, session, after=0):
        # The shape ``sessions.events`` answers (``agentctl/tph/sessions.py``):
        # ``seq``, ``kind`` and the parsed payload, which is all a turn reads.
        return [{"seq": index + 1, "kind": kind, "payload": payload,
                 "tokens_in": None, "tokens_out": None, "model_id": None,
                 "created_at": None}
                for index, (kind, payload) in enumerate(recording.appended)
                if index + 1 > after]

    def append(connection, session, kind, payload, **usage):
        recording.appended.append((kind, payload))
        return len(recording.appended)

    monkeypatch.setattr(tph_sessions, "events", events)
    monkeypatch.setattr(tph_sessions, "append", append)

    model = FakeModel(responder)
    model_base_url = model.start()
    # The model the turn is sent with, as the Planner's branch of
    # ``agentctl/agent.py`` records it (``_served_model``): the endpoint's own.
    asked = []
    real_chat = model_client_class.chat

    def chat(self, messages, tools, *, endpoint):
        asked.append(endpoint.model)
        return real_chat(self, messages, tools, endpoint=endpoint)

    monkeypatch.setattr(model_client_class, "chat", chat)
    try:
        monkeypatch.setenv("VLLM_API_KEY", FAKE_KEY)
        stub_probe(monkeypatch, PASSED)
        # ``FakeModel`` serves ``/v1``, so its address is the provider's base.
        saved = {"provider": "vllm", "model": "the-model-just-saved",
                 "base_url": model_base_url,
                 "api_key_env": "VLLM_API_KEY"}
        response = put(root, conn, PLANNER, saved, monkeypatch=monkeypatch)
        assert response.status == 200, response.body

        resolver = endpoints.Resolver(root, root / "config" / "providers.yaml")
        recording.appended.append(
            ("user", {"content": "hello"}))
        result = tph_loop.run_turn(
            conn=recording, session="00000000-0000-0000-0000-000000000000",
            client=model_client_class(None),
            endpoint_for=lambda: resolver.resolve(PLANNER),
            profile={"role": "planner", "tools": [], "max_steps": 2,
                     "deadline_s": 20},
            tools=[], prompt="You are the Planner.", deadline_s=20)
        assert result.stop_reason in ("answered", "error", "max_steps"), result
    finally:
        model.stop()

    assert asked == ["the-model-just-saved"], asked


def test_the_settings_view_offers_no_restart_control_for_the_planner():
    """An absence: the tab draws no Restart Planner control,
    because restarting the old harness was the reason it existed. The route
    the control filed is deleted."""
    text = VIEW.read_text(encoding="utf-8")

    assert "Restart Planner" not in text, "the Planner row still offers a restart"
    assert "/api/planner/restart" not in text, "the view still files a restart"
    assert "restartPlanner" not in text
    assert "restart_required" not in text, \
        "the view still reads an answer the routes no longer give"
    assert "after the harness restarts" not in text


# --- 11. the version a save names ----------------------------------------------
#
# Endpoint Settings carry a version — the sha256 of their canonical form
# (``agentctl/endpoints.py``) — that the read route serves and the save route
# now takes back. A save names the version its form was read at as
# ``base_version``; a base the file no longer holds is a conflict answered by
# name, and nothing is written. A save naming no version is today's save — the
# compatibility shape.

#: A base that cannot be the current file's: a version is a sha256 digest.
STALE = "0" * 64


def served_version(root, conn, *, monkeypatch, name=PROFILE):
    """The version the read route serves for one entry — the base a save names."""
    entries = listing(root, conn, monkeypatch=monkeypatch)["profiles"]
    return next(entry["effective"]["version"] for entry in entries
                if entry["name"] == name)


def test_a_save_naming_the_current_version_writes_as_before(root, conn, monkeypatch):
    seen = stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings("first-model"),
               monkeypatch=monkeypatch).status == 200
    base = served_version(root, conn, monkeypatch=monkeypatch)

    response = put(root, conn, PROFILE,
                   settings("second-model", base_version=base),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert yaml.safe_load(written(root))["model"] == "second-model"
    assert len(seen) == 2


def test_a_save_naming_a_stale_version_is_a_conflict_by_name_and_writes_nothing(
        root, conn, monkeypatch):
    seen = stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings("first-model"),
               monkeypatch=monkeypatch).status == 200
    before = written(root)

    response = put(root, conn, PROFILE,
                   settings("second-model", base_version=STALE),
                   monkeypatch=monkeypatch)

    assert response.status == 409, response.body
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["conflict"] is True
    assert body["block"] == PROFILE
    assert "conflict" in body["error"]
    assert PROFILE in body["error"]
    assert "nothing was written" in body["error"]
    assert written(root) == before, "a stale save wrote its body"
    assert len(seen) == 1, "a stale save asks the builder nothing"


def test_a_save_naming_no_version_is_answered_as_it_does_today(root, conn, monkeypatch):
    stub_probe(monkeypatch, PASSED)
    assert put(root, conn, PROFILE, settings("first-model"),
               monkeypatch=monkeypatch).status == 200

    response = put(root, conn, PROFILE, settings("second-model"),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert yaml.safe_load(written(root))["model"] == "second-model", \
        "no version named: the save is the unconditional write it always was"


def test_a_base_version_that_is_not_a_string_is_refused(root, conn, monkeypatch):
    seen = stub_probe(monkeypatch, PASSED)

    response = put(root, conn, PROFILE, settings(base_version=2026),
                   monkeypatch=monkeypatch)

    assert response.status == 400, response.body
    assert "base_version" in json.loads(response.body)["error"]
    assert written(root) is None
    assert seen == [], "a malformed base never reaches the builder"
