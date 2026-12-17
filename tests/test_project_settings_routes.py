"""tests/test_project_settings_routes.py — the panel's settings control.

The human reads and changes a
project's settings on the panel, and decides what an agent proposed, through
five routes:

- ``GET /api/projects/<slug>/settings`` — every setting with its value, its
  default and the layer it came from, the file's revision, and the proposals
  waiting on this project;
- ``PUT /api/projects/<slug>/settings`` — a save that names the revision it
  read; a stale one is refused by name and nothing is written;
- ``GET /api/settings/proposals`` — the review list;
- ``POST /api/settings/proposals/<id>/approve`` and ``…/reject``.

The file is written by ``projects.update_project_file`` and by nothing else, so
these cases assert on the file a loader reads back rather than on an answer.
The database connection carries the **panel's own role**, so a grant this
surface needs and does not have fails here and not in a deployment.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, projects, setting_proposals  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import project_settings  # noqa: E402

FILE = ("# kept\nslug: demo\nowner: acme\nrepo: demo\ndefault_branch: main\n"
        "concurrency_limit: 1\nallow_remote_source: false\n")


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    # The gate's own container carries the deployment's owner password; a save
    # that inherited it would sync this test's directory into the live queue.
    monkeypatch.delenv(projects.OWNER_PASSWORD_ENV, raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def root(tmp_path, monkeypatch):
    directory = tmp_path / "config" / "projects"
    directory.mkdir(parents=True)
    (directory / "demo.yaml").write_text(FILE, encoding="utf-8")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    for name, stage in (("testwriter", "test"), ("implementer-small", "implementation"),
                        ("reporter", "report")):
        (profiles / f"{name}.yaml").write_text(f"name: {name}\nstage: {stage}\n",
                                               encoding="utf-8")
    monkeypatch.setattr(project_settings, "ROOT", tmp_path)
    monkeypatch.setattr(projects, "PROJECTS_DIR", directory)
    return tmp_path


@pytest.fixture
def deps(conn, fresh_db):
    conn.execute("INSERT INTO projects (slug, owner, repo, default_branch)"
                 " VALUES ('demo', 'acme', 'demo', 'main')")
    conn.commit()

    @contextmanager
    def panel_db():
        with psycopg.connect(fresh_db) as connection:
            connection.execute("SET ROLE tomsquad_panel")
            connection.commit()
            yield connection

    return routes.Deps(db=panel_db)


def call(deps, method, path, body=None, *, csrf=True):
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    path, _, raw = path.partition("?")
    query = dict(pair.split("=", 1) for pair in raw.split("&") if "=" in pair)
    request = app.Request(method=method, path=path, headers=headers, query=query,
                          body=None if body is None else json.dumps(body).encode(),
                          session="test-session")
    router = app.Router()
    routes.register_all(router, deps)
    response = router.dispatch(request)
    return response.status, json.loads(response.body.decode("utf-8"))


def _file(root) -> Path:
    return root / "config" / "projects" / "demo.yaml"


def _propose(conn, key, value, reason="because"):
    conn.execute("SELECT tomsquad_propose_setting('demo', %s, %s, %s, 'planner', 's-1')",
                 (key, psycopg.types.json.Jsonb(value), reason))
    conn.commit()
    return setting_proposals.listing(conn, "demo")[0]["id"]


# --- reading ---------------------------------------------------------------------


def test_the_read_lists_every_setting_with_its_layer_and_the_files_revision(root, deps):
    status, data = call(deps, "GET", "/api/projects/demo/settings")
    assert status == 200 and data["ok"] is True
    assert data["slug"] == "demo" and data["file"] == "config/projects/demo.yaml"
    assert data["file_missing"] is False
    assert len(data["revision"]) == 16
    rows = {row["key"]: row for row in data["settings"]}
    assert rows["allow_remote_source"]["value"] is False
    assert rows["retries.model"]["value"] == 2 and rows["retries.model"]["source"] == "default"
    assert "roles.implementer-small.max_turns" in rows, "one row per role the project can run"
    assert data["roles"] == ["implementer-small", "reporter", "testwriter"]
    assert data["groups"][0] == "project"
    assert data["proposals"] == []
    assert data["sacred_gates"] == ["paths", "frozen", "red", "green", "report"]


def test_a_project_nobody_knows_is_a_404_in_the_routes_own_words(root, deps):
    status, data = call(deps, "GET", "/api/projects/nowhere/settings")
    assert status == 404 and data["ok"] is False and "nowhere" in data["error"]


def test_a_project_whose_file_is_missing_shows_the_defaults_it_runs_under(
        root, deps, conn):
    """The Scheduler runs such a project under the defaults; the view says so."""
    conn.execute("INSERT INTO projects (slug, owner, repo, default_branch)"
                 " VALUES ('fileless', 'acme', 'fileless', 'main')")
    conn.commit()
    status, data = call(deps, "GET", "/api/projects/fileless/settings")
    assert status == 200 and data["file_missing"] is True
    assert data["file"] is None and data["revision"] is None
    assert {row["source"] for row in data["settings"]} <= {"default", "profile"}
    # ... and nothing can be saved into a file that is not there.
    status, refused = call(deps, "PUT", "/api/projects/fileless/settings",
                           {"revision": "anything", "changes": {"retries.model": 4}})
    assert status == 404 and refused["ok"] is False


# --- saving ----------------------------------------------------------------------


def test_a_save_writes_the_file_and_answers_with_the_new_state(root, deps):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    status, data = call(deps, "PUT", "/api/projects/demo/settings", {
        "revision": before["revision"],
        "changes": {"retries.model": 4, "allow_remote_source": True,
                    "roles.implementer-small.instructions": "Use pnpm."}})
    assert status == 200, data
    loaded = projects.load_project(_file(root))
    assert loaded["allow_remote_source"] is True
    assert loaded["settings"] == {"retries.model": 4,
                                  "roles.implementer-small.instructions": "Use pnpm."}
    assert _file(root).read_text(encoding="utf-8").startswith("# kept\n")
    assert data["changed"] == ["allow_remote_source", "retries.model",
                               "roles.implementer-small.instructions"]
    assert data["revision"] != before["revision"]
    rows = {row["key"]: row for row in data["settings"]}
    assert rows["retries.model"]["source"] == "project"
    assert "next Task" in data["applies"]


# --- documentation and the Architecture Model are switches ------------------------


@pytest.mark.parametrize("key, section, column", [
    ("docs.enabled", "docs", "docs_enabled"),
    ("architecture.enabled", "architecture", "architecture_enabled")])
def test_each_section_is_switched_off_and_on_again_from_the_panel(
        root, deps, conn, monkeypatch, key, section, column):
    """The switch is a file key of the settings view: the save writes the file
    through the loader and refreshes the queue's copy, which the Scheduler reads
    the two sections from at the next claim."""
    synced = []

    def sync():
        projects.sync_projects(conn, projects.load_all(_file(root).parent))
        synced.append(key)
        return ""

    monkeypatch.setattr(project_settings, "_sync_queue", sync)

    def switch(value):
        _, before = call(deps, "GET", "/api/projects/demo/settings")
        rows = {row["key"]: row for row in before["settings"]}
        assert rows[key]["kind"] == "bool"
        status, data = call(deps, "PUT", "/api/projects/demo/settings",
                            {"revision": before["revision"], "changes": {key: value}})
        assert status == 200, data
        assert data["changed"] == [key]
        assert projects.load_project(_file(root))[section]["enabled"] is value
        assert {row["key"]: row for row in data["settings"]}[key]["value"] is value
        stored = conn.execute(f"SELECT {column} FROM projects WHERE slug = 'demo'"
                              ).fetchone()[0]
        conn.commit()
        assert stored is value

    switch(True)
    switch(False)
    switch(True)
    assert synced == [key, key, key]
    assert _file(root).read_text(encoding="utf-8").startswith("# kept\n")


def test_a_switch_that_is_not_true_or_false_is_refused_by_name(root, deps):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    status, data = call(deps, "PUT", "/api/projects/demo/settings",
                        {"revision": before["revision"],
                         "changes": {"architecture.enabled": "yes"}})
    assert status == 400
    assert "architecture.enabled must be true or false" in data["error"]
    assert projects.load_project(_file(root))["architecture"]["enabled"] is False


# --- a role's model id is probed like an endpoint's ------------------------------
#
# `roles.<profile>.model` changes which model the profile's endpoint is asked
# for. The Endpoint Settings tab probes a model before it saves one; this
# setting used to be stored on trust, so a typo surfaced as a failed Task.

MODEL_KEY = "roles.implementer-small.model"


def _endpoint_file(root, name="implementer-small"):
    directory = root / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.yaml").write_text(
        "provider: some-provider\nmodel: the-profiles-model\n", encoding="utf-8")


def _probe(monkeypatch, state, detail=""):
    asked = []

    def request_probe(connection, profile, settings, actor, **kwargs):
        asked.append((profile, dict(settings)))
        return {"state": state, "detail": detail, "models": []}

    monkeypatch.setattr(project_settings.probes, "request_probe", request_probe)
    return asked


def _save_model(deps, value="another-model"):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    return call(deps, "PUT", "/api/projects/demo/settings",
                {"revision": before["revision"], "changes": {MODEL_KEY: value}})


def test_a_roles_model_is_probed_through_the_profiles_own_endpoint(root, deps,
                                                                   monkeypatch):
    _endpoint_file(root)
    asked = _probe(monkeypatch, "passed", "answered by another-model")

    status, data = _save_model(deps)

    assert status == 200, data
    assert asked == [("implementer-small",
                      {"provider": "some-provider", "model": "another-model"})]
    assert projects.load_project(_file(root))["settings"] == {
        MODEL_KEY: "another-model"}
    assert data.get("warnings") == []


def test_a_model_the_endpoint_refuses_is_not_saved(root, deps, monkeypatch):
    _endpoint_file(root)
    _probe(monkeypatch, "failed", "model: no such model another-model")
    before = _file(root).read_text(encoding="utf-8")

    status, data = _save_model(deps)

    assert status == 422
    assert MODEL_KEY in data["error"] and "no such model" in data["error"]
    assert _file(root).read_text(encoding="utf-8") == before


def test_a_builder_that_does_not_answer_is_a_warning_not_a_refusal(root, deps,
                                                                   monkeypatch):
    """The setting is a project's own file and the builder may be stopped for
    a reason: the save goes through and says the model was not checked."""
    _endpoint_file(root)
    _probe(monkeypatch, "timeout", "the builder did not answer — is it running?")

    status, data = _save_model(deps)

    assert status == 200, data
    assert projects.load_project(_file(root))["settings"] == {
        MODEL_KEY: "another-model"}
    (warning,) = data["warnings"]
    assert MODEL_KEY in warning and "not checked" in warning


def test_a_profile_on_the_deployment_default_is_saved_with_a_warning(root, deps,
                                                                     monkeypatch):
    asked = _probe(monkeypatch, "passed")

    status, data = _save_model(deps)

    assert status == 200 and asked == []
    assert "not checked" in data["warnings"][0]


def test_clearing_a_roles_model_asks_nobody(root, deps, monkeypatch):
    _endpoint_file(root)
    _probe(monkeypatch, "passed")
    _save_model(deps)
    asked = _probe(monkeypatch, "failed", "must not be asked")

    status, data = _save_model(deps, None)

    assert status == 200 and asked == []
    assert projects.load_project(_file(root))["settings"] == {}


# --- the holdout suite needs an endpoint of its own ---------------------------------
#
# Found on the test bench of the bmd comparison (2026-12-10, Tasks 87 and 88):
# `proof.holdout.mode: advisory` was saved for a deployment whose `holdout`
# profile had no Endpoint Settings. The hidden suite then never ran — its
# attempt ended as an `infra_error`, "the endpoint's locality is undeclared" —
# and the owner who had switched it on learned of it from a pull request.


def _save_holdout(deps, mode="advisory"):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    return call(deps, "PUT", "/api/projects/demo/settings",
                {"revision": before["revision"],
                 "changes": {"proof.holdout.mode": mode}})


def test_the_holdout_suite_is_not_switched_on_without_its_own_endpoint(root, deps):
    status, data = _save_holdout(deps)

    assert status == 422, data
    assert "holdout" in data["error"] and "Endpoint Settings" in data["error"]
    assert _file(root).read_text(encoding="utf-8") == FILE


def test_the_holdout_suite_is_switched_on_once_the_profile_has_an_endpoint(root, deps):
    _endpoint_file(root, "holdout")

    status, data = _save_holdout(deps)

    assert status == 200, data
    assert projects.load_project(_file(root))["settings"] == {
        "proof.holdout.mode": "advisory"}


def test_switching_the_holdout_suite_off_asks_for_nothing(root, deps):
    status, data = _save_holdout(deps, "off")

    assert status == 200, data


def test_a_stale_save_is_a_conflict_by_name_and_writes_nothing(root, deps):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    call(deps, "PUT", "/api/projects/demo/settings",
         {"revision": before["revision"], "changes": {"retries.model": 4}})
    text = _file(root).read_text(encoding="utf-8")
    status, data = call(deps, "PUT", "/api/projects/demo/settings",
                        {"revision": before["revision"], "changes": {"retries.model": 5}})
    assert status == 409 and "changed since" in data["error"]
    assert data["revision"] != before["revision"], "the answer carries the revision in force"
    assert _file(root).read_text(encoding="utf-8") == text


@pytest.mark.parametrize("body, word", [
    ({"changes": {"retries.model": 4}}, "revision"),
    ({"revision": "x", "changes": {}}, "no change"),
    ({"revision": "x", "changes": {"gates.red": False}}, "gates.red"),
    ({"revision": "x", "changes": {"slug": "other"}}, "slug"),
    ({"revision": "x"}, "changes"),
])
def test_a_refused_save_names_what_is_wrong_and_leaves_the_file(root, deps, body, word):
    if body.get("revision") == "x":
        body = {**body, "revision": call(deps, "GET", "/api/projects/demo/settings")[1]["revision"]}
    status, data = call(deps, "PUT", "/api/projects/demo/settings", body)
    assert status == 400 and word in data["error"], data
    assert _file(root).read_text(encoding="utf-8") == FILE


def test_a_save_needs_the_custom_header(root, deps):
    _, before = call(deps, "GET", "/api/projects/demo/settings")
    status, _ = call(deps, "PUT", "/api/projects/demo/settings",
                     {"revision": before["revision"], "changes": {"retries.model": 4}},
                     csrf=False)
    assert status in (400, 403)
    assert _file(root).read_text(encoding="utf-8") == FILE


# --- the proposals ------------------------------------------------------------------


def test_the_review_list_shows_a_proposal_beside_the_value_in_force(root, deps, conn):
    proposal = _propose(conn, "limits.acceptance_timeout", 1800, "The suite takes 14 minutes.")
    status, data = call(deps, "GET", "/api/settings/proposals?project=demo")
    assert status == 200
    assert [(p["id"], p["key"], p["value"], p["current"], p["state"])
            for p in data["proposals"]] == [
        (proposal, "limits.acceptance_timeout", 1800, 600, "pending")]
    assert data["proposals"][0]["reason"] == "The suite takes 14 minutes."
    _, read = call(deps, "GET", "/api/projects/demo/settings")
    assert [p["id"] for p in read["proposals"]] == [proposal]


def test_approving_writes_the_file_as_the_panels_role(root, deps, conn):
    proposal = _propose(conn, "limits.acceptance_timeout", 1800)
    status, data = call(deps, "POST", f"/api/settings/proposals/{proposal}/approve", {})
    assert status == 200, data
    assert projects.load_project(_file(root))["settings"] == {
        "limits.acceptance_timeout": 1800}
    assert setting_proposals.listing(conn, "demo", state=None)[0]["state"] == "approved"
    status, again = call(deps, "POST", f"/api/settings/proposals/{proposal}/approve", {})
    assert status == 409 and "already approved" in again["error"]


def test_rejecting_needs_a_reason_and_changes_no_file(root, deps, conn):
    proposal = _propose(conn, "sandbox.memory", "8g")
    status, data = call(deps, "POST", f"/api/settings/proposals/{proposal}/reject",
                        {"reason": " "})
    assert status == 400 and "reason" in data["error"]
    status, data = call(deps, "POST", f"/api/settings/proposals/{proposal}/reject",
                        {"reason": "The host has 8 GB."})
    assert status == 200, data
    assert _file(root).read_text(encoding="utf-8") == FILE
    row = setting_proposals.listing(conn, "demo", state=None)[0]
    assert (row["state"], row["decision_reason"]) == ("rejected", "The host has 8 GB.")


def test_an_unknown_proposal_is_a_404(root, deps):
    status, data = call(deps, "POST", "/api/settings/proposals/999/approve", {})
    assert status == 404 and data["ok"] is False
