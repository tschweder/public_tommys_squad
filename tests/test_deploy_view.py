"""tests/test_deploy_view.py — the Deploy view's routes.

The panel asks for a deploy and shows one; it never runs one. A deploy
restarts the panel itself, so the route that started it cannot be the process
that carries it: the route writes a request file, the runner on the host takes
it (``scripts/deploy.py serve``), and everything the view shows is read back
from the record the runner writes (``agentctl/deploys.py``). Proved here on a
temporary directory, with no runner at all:

- **A request is validated where it is made and filed, never executed.** No
  route here starts a process.
- **The protected target is refused without its name repeated,** and no option
  reaches it — by the route, before a file exists.
- **One at a time:** while a deploy runs or waits, a second one is refused.
- **What the view shows survives the panel:** it is the files, read again.
- **A log line is shown redacted,** and an id is an id before it is a path.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, deploys  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import deploy as deploy_routes  # noqa: E402

TARGETS = {
    "targets": {
        "live": {"root": "/opt/tommys_squad", "project": "tomsquad",
                 "protected": True},
        "dev": {"root": "/opt/tommys_squad/dev", "project": "tomsquad-dev",
                "ports": {"forgejo": 3100, "panel": 8190, "board-mcp": 8191},
                "may_skip": ["e2e"]},
    },
}


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def store(tmp_path, monkeypatch) -> deploys.Store:
    """The directory as the runner left it after its first publish."""
    monkeypatch.setattr(deploy_routes, "DIRECTORY", str(tmp_path / "deploys"))
    store = deploys.Store(tmp_path / "deploys")
    targets, _ci = deploys.parse_targets(TARGETS)
    store.publish(targets, at=10)
    store.publish_refs({"refreshed_at": deploys.stamp(10), "default": "main",
                        "branches": [{"name": "main", "commit": "b" * 40,
                                      "at": "", "subject": "the newest"}],
                        "commits": [], "deployed": {"dev": "a" * 40}})
    return store


def call(method, path, *, body=None, session="test-session", csrf=True):
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    router = app.Router()
    deploy_routes.register(router, routes.Deps())
    if body is None and method == "GET":
        request = app.Request(method=method, path=path, headers=headers,
                              session=session)
    else:
        request = app.Request(
            method=method, path=path, headers=headers, session=session,
            body=b"" if body is None else json.dumps(body).encode("utf-8"))
    return router.dispatch(request)


def answer(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


def a_job(store, target="dev", at=100, **changes) -> dict:
    job = deploys.new_job({"id": deploys.new_id(target, at), "target": target,
                           "ref": "main", "requested_by": "panel",
                           "requested_at": deploys.stamp(at)})
    job.update(changes)
    store.save(job)
    return job


# --- what the view reads ----------------------------------------------------------


def test_before_the_runner_published_the_view_is_told_so(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_routes, "DIRECTORY", str(tmp_path / "nothing"))

    body = answer(call("GET", "/api/deploy"))

    assert body["configured"] is False
    assert body["targets"] == [] and body["history"] == []
    assert body["running"] is None and body["refs"] is None


def test_the_state_names_the_targets_the_refs_and_what_each_target_runs(store):
    body = answer(call("GET", "/api/deploy"))

    assert body["configured"] is True
    assert [target["name"] for target in body["targets"]] == ["dev", "live"]
    dev, live = body["targets"]
    assert dev["deployed"] == "a" * 40 and live["deployed"] is None
    assert live["protected"] is True and dev["may_skip"] == ["e2e"]
    assert body["refs"]["branches"][0]["name"] == "main"
    assert "/opt/" not in json.dumps(body), "the panel was told a path on the host"


def test_the_history_says_who_when_what_and_how_it_ended(store):
    a_job(store, at=100, state="succeeded", commit="b" * 40)
    failed = a_job(store, at=200, state="rolled_back", commit="c" * 40,
                   error="the panel answered nothing",
                   rollback={"state": "done", "restored_database": True,
                             "detail": "back on aaaa"})

    body = answer(call("GET", "/api/deploy"))

    assert [entry["state"] for entry in body["history"]] == ["rolled_back",
                                                             "succeeded"]
    newest = body["history"][0]
    assert newest["id"] == failed["id"] and newest["requested_by"] == "panel"
    assert newest["target"] == "dev" and newest["commit"] == "c" * 40
    assert newest["rollback"] == "done" and newest["requested_at"]
    assert body["running"] is None


# --- asking for a deploy ------------------------------------------------------------


def test_a_request_is_filed_for_the_runner_and_nothing_is_run(store, monkeypatch):
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name,
                            lambda *a, **k: pytest.fail("the panel ran a command"))

    response = call("POST", "/api/deploy",
                    body={"target": "dev", "ref": "main", "skip_e2e": True})

    body = answer(response)
    assert response.status == 200 and body["ok"] is True
    filed = store.pending()
    assert [asked["id"] for asked in filed] == [body["id"]]
    assert filed[0]["target"] == "dev" and filed[0]["ref"] == "main"
    assert filed[0]["options"] == {"skip_ci": False, "skip_e2e": True}
    assert filed[0]["requested_by"] == "panel"
    assert store.jobs() == [], "the panel wrote a job; only the runner does"
    audited = store.audited()
    assert [entry["action"] for entry in audited] == ["requested"]
    assert audited[0]["actor"] == "panel" and audited[0]["target"] == "dev"


def test_the_protected_target_needs_its_name_repeated(store):
    for body in ({"target": "live", "ref": "main"},
                 {"target": "live", "ref": "main", "confirm": "yes"}):
        response = call("POST", "/api/deploy", body=body)
        assert response.status == 400
        assert "repeat its name" in answer(response)["error"]
    assert store.pending() == []

    response = call("POST", "/api/deploy",
                    body={"target": "live", "ref": "main", "confirm": "live"})

    assert response.status == 200
    assert store.pending()[0]["confirm"] == "live", \
        "the runner validates the request again and needs what was typed"


@pytest.mark.parametrize("body, said", [
    ({"target": "live", "ref": "main", "confirm": "live", "skip_e2e": True},
     "no step"),
    ({"target": "dev", "ref": "main", "skip_ci": True}, "does not allow"),
    ({"target": "dev", "ref": "--upload-pack=x"}, "branch name or a commit"),
    ({"target": "prod", "ref": "main"}, "no target"),
    ({"target": "dev"}, "branch name or a commit"),
    ({"target": "dev", "ref": "main", "skip_e2e": "yes"}, "true or false"),
])
def test_a_request_the_rules_refuse_is_never_filed(store, body, said):
    response = call("POST", "/api/deploy", body=body)

    assert response.status == 400
    assert answer(response)["ok"] is False and said in answer(response)["error"]
    assert store.pending() == [] and store.audited() == []


def test_a_body_that_is_no_object_is_refused(store):
    router = app.Router()
    deploy_routes.register(router, routes.Deps())
    for raw in (b"[1]", b"{", b"\xff"):
        response = router.dispatch(app.Request(
            method="POST", path="/api/deploy", body=raw, session="s",
            headers={"x-requested-with": "tomsquad"}))
        assert response.status == 400 and answer(response)["ok"] is False


def test_one_deploy_at_a_time(store):
    assert call("POST", "/api/deploy",
                body={"target": "dev", "ref": "main"}).status == 200

    waiting = call("POST", "/api/deploy", body={"target": "dev", "ref": "main"})
    assert waiting.status == 409 and "waiting" in answer(waiting)["error"]

    for asked in store.pending():
        store.discard(asked["id"])
    a_job(store, state="running")
    running = call("POST", "/api/deploy", body={"target": "dev", "ref": "main"})
    assert running.status == 409 and "is running" in answer(running)["error"]


def test_without_published_targets_nothing_can_be_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_routes, "DIRECTORY", str(tmp_path / "nothing"))

    response = call("POST", "/api/deploy", body={"target": "dev", "ref": "main"})

    assert response.status == 409
    assert "docs/DEPLOY.md" in answer(response)["error"]


def test_a_refresh_is_a_request_too_and_one_is_enough(store):
    assert call("POST", "/api/deploy/refresh").status == 200
    assert call("POST", "/api/deploy/refresh").status == 200

    kinds = [asked["kind"] for asked in store.pending()]
    assert kinds == ["refresh"], "a second refresh was queued behind the first"


def test_a_waiting_request_is_shown_with_how_long_it_waits(store):
    call("POST", "/api/deploy", body={"target": "dev", "ref": "main"})

    body = answer(call("GET", "/api/deploy"))

    assert len(body["waiting"]) == 1
    assert body["waiting"][0]["target"] == "dev"
    assert "confirm" not in body["waiting"][0]


# --- one deploy, as it happens --------------------------------------------------------


def test_a_job_is_shown_with_its_steps_and_the_end_of_its_log(store):
    job = a_job(store, state="running")
    deploys.step_of(job, "prepare").update(state="done", detail="bbbb, from aaaa")
    deploys.step_of(job, "ci").update(state="running")
    store.save(job)
    store.log_path(job["id"]).write_text(
        "".join(f"line {number}\n" for number in range(200)), encoding="utf-8")

    body = answer(call("GET", f"/api/deploy/jobs/{job['id']}"))

    assert body["job"]["state"] == "running" and body["waiting"] is False
    assert [step["state"] for step in body["job"]["steps"]][:3] == [
        "done", "running", "pending"]
    assert body["log"][-1] == "line 199" and len(body["log"]) == deploys.TAIL_LINES
    assert body["can_cancel"] is True


def test_a_job_past_its_checkout_cannot_be_cancelled(store):
    job = a_job(store, state="running")
    deploys.step_of(job, "checkout").update(state="running")
    store.save(job)

    assert answer(call("GET", f"/api/deploy/jobs/{job['id']}"))["can_cancel"] is False
    response = call("POST", f"/api/deploy/jobs/{job['id']}/cancel")
    assert response.status == 409 and not store.cancelled(job["id"])


def test_a_request_not_yet_taken_reads_as_waiting(store):
    asked = answer(call("POST", "/api/deploy", body={"target": "dev", "ref": "main"}))

    body = answer(call("GET", f"/api/deploy/jobs/{asked['id']}"))

    assert body["job"] is None and body["waiting"] is True
    assert body["request"]["target"] == "dev"


def test_a_log_line_is_shown_redacted(store):
    job = a_job(store, state="running")
    store.log_path(job["id"]).write_text(
        "POSTGRES_PASSWORD=hunter2hunter2\nbuilding\n", encoding="utf-8")

    shown = "\n".join(answer(call("GET", f"/api/deploy/jobs/{job['id']}"))["log"])

    assert "hunter2hunter2" not in shown and "building" in shown


@pytest.mark.parametrize("job_id", ["nope", "20261208-120000-dev-zzzz",
                                    "..%2F..%2Fetc", "20200101-000000-dev-0000"])
def test_an_unknown_or_malformed_id_is_a_404_with_a_body(store, job_id):
    for method, path in (("GET", f"/api/deploy/jobs/{job_id}"),
                         ("POST", f"/api/deploy/jobs/{job_id}/cancel")):
        response = call(method, path)
        assert response.status == 404 and answer(response)["ok"] is False


def test_a_cancel_is_a_file_the_runner_reads_and_is_audited(store):
    job = a_job(store, state="running")

    response = call("POST", f"/api/deploy/jobs/{job['id']}/cancel")

    assert response.status == 200 and store.cancelled(job["id"])
    assert store.audited()[-1]["action"] == "cancel"
    assert store.load(job["id"])["state"] == "running", \
        "the panel changed a job's state; only the runner does"


def test_cancelling_a_request_nobody_took_withdraws_it(store):
    asked = answer(call("POST", "/api/deploy", body={"target": "dev", "ref": "main"}))

    assert call("POST", f"/api/deploy/jobs/{asked['id']}/cancel").status == 200
    assert store.pending() == []


def test_a_finished_job_cannot_be_cancelled(store):
    job = a_job(store, state="succeeded")

    assert call("POST", f"/api/deploy/jobs/{job['id']}/cancel").status == 409


# --- the router's own rules hold here too ---------------------------------------------


@pytest.mark.parametrize("method, path", deploy_routes.PATHS)
def test_no_deploy_path_is_served_without_a_session(store, method, path):
    path = path.replace("<id>", "20261208-120000-dev-abcd")
    assert call(method, path, session=None).status == 401


def test_a_write_needs_the_panels_own_header(store):
    response = call("POST", "/api/deploy", body={"target": "dev", "ref": "main"},
                    csrf=False)
    assert response.status == 403 and store.pending() == []


def test_the_frontend_names_the_routes_and_the_view():
    public = REPO / "planner_panel" / "public"
    api = (public / "api.js").read_text(encoding="utf-8")
    index = (public / "index.html").read_text(encoding="utf-8")

    assert "'/api/deploy'" in api and "/api/deploy/refresh" in api
    assert "/api/deploy/jobs/" in api
    assert "/public/view-deploy.js" in index
    view = (public / "view-deploy.js").read_text(encoding="utf-8")
    assert "name: 'deploy'" in view and "TS.app.registerView" in view
