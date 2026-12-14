"""tests/test_filing_endpoints.py — a Worker the builder can only refuse is
refused when the Task is filed, not when it is built.

Two Workers stand outside a Task's ordinary positions and have no Endpoint
Settings until the owner sets them: the cross-check (``crosscheck: true``, or
the project's ``stages.crosscheck``) and the holdout Worker (the project's
``proof.holdout.mode``). In the bmd comparison of 2026-12-13 the crosscheck
profile had no Endpoint Settings until they were written by hand.

What happened before this file (``test_today_...`` reproduces it with the real
``carry``): the Task was filed, approved, released and built; once the
implementation was green the cross-check's first request was refused by the
builder — ``config: the endpoint's locality is undeclared: profile
crosscheck`` — and the pull request said "not finished". The holdout Worker
ends the same way, as a holdout problem. Nothing told the Planner or the owner
at filing.

Now ``create_task``, ``preview_task``, ``create_plan`` and
``update_parked_task`` refuse such a Task with one sentence that names the
profile and what to do. The check is :func:`agentctl.endpoints.unusable`, and
the first part of this file holds it to the builder's own answer
(``carry._endpoint_for`` over a real :class:`endpoints.Resolver`) on the same
files, so the two cannot drift apart.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (board_mcp, carry, debuglog, endpoints, evidence,  # noqa: E402
                      planner_tools, projects, stages)
from agentctl.agent.model import EndpointRefused  # noqa: E402
from _support import image, requires_docker  # noqa: E402,F401
from test_carry import forge_root  # noqa: E402,F401
import test_crosscheck  # noqa: E402
import test_holdout  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"
SLUG = "filing"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    """An empty deployment: no Endpoint Settings, no project file.

    ``write(profile, data)`` writes one profile's Endpoint Settings and
    ``project(**fields)`` the project file, both where the builder, the
    Planner's server and the board server read them.
    """
    root = tmp_path / "deploy"
    (root / "profiles" / "endpoints").mkdir(parents=True)
    project_dir = tmp_path / "projects"
    project_dir.mkdir()
    monkeypatch.setattr(projects, "PROJECTS_DIR", project_dir)
    monkeypatch.setattr(planner_tools, "ENDPOINTS_ROOT", root)
    monkeypatch.setattr(planner_tools, "CATALOG_PATH", CATALOG_PATH)
    # The deployment's Worker pair, which the default endpoint and the
    # `deployment` provider resolve to. Never a real address or key.
    monkeypatch.setenv("WORKER_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "fake-model")
    # The key's value is redacted from every request body, so it must be a
    # string no briefing contains.
    monkeypatch.setenv("WORKER_API_KEY", "zq9")

    def write(profile, data):
        path = root / "profiles" / "endpoints" / f"{profile}.yaml"
        path.write_text(data if isinstance(data, str) else yaml.safe_dump(data),
                        encoding="utf-8")

    def project(slug=SLUG, **fields):
        data = {"slug": slug, "owner": "acme", "repo": slug,
                "default_branch": "main", "concurrency_limit": 1,
                "worker_image": None, "protected_paths": [], **fields}
        (project_dir / f"{slug}.yaml").write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    return type("Deployment", (), {"root": root, "write": staticmethod(write),
                                   "project": staticmethod(project)})()


LOCAL = {"provider": "deployment", "locality": "local"}
REMOTE = {"provider": "deepseek", "model": "a-model"}


# --- the check is the builder's own answer --------------------------------------


def _builder_refuses(root, profile, slug) -> bool:
    """Whether the builder refuses this profile's first request in ``slug``."""
    deps = type("Deps", (), {"endpoints": endpoints.Resolver(root, CATALOG_PATH)})()
    project = type("ProjectRow", (), {"slug": slug})()
    try:
        carry._endpoint_for(deps, {"name": profile}, project)()
    except EndpointRefused:
        return True
    return False


@pytest.mark.parametrize("settings, consent, refused", [
    (None, False, True),            # the case of the run: no settings at all
    (LOCAL, False, False),
    (REMOTE, False, True),
    (REMOTE, True, False),
    ("provider: [not, a, name]\n", False, True),   # a file that does not load
    ({"provider": "deployment"}, False, True),     # no locality declared
], ids=["none", "local", "remote-without-consent", "remote-with-consent",
        "broken", "undeclared"])
def test_the_filing_check_answers_what_the_builder_would(
        deployment, settings, consent, refused):
    if settings is not None:
        deployment.write("crosscheck", settings)
    deployment.project(**({"allow_remote_source": True} if consent else {}))

    reason = endpoints.unusable(deployment.root, CATALOG_PATH, "crosscheck",
                                slug=SLUG, remote_allowed=projects.allows_remote_source)

    assert _builder_refuses(deployment.root, "crosscheck", SLUG) is refused
    assert (reason is not None) is refused, reason
    if refused:
        assert "crosscheck" in reason


def test_the_check_reads_no_key_and_no_deployment_variable(deployment, monkeypatch):
    """The Planner's and the board server's processes hold neither."""
    deployment.write("crosscheck", LOCAL)
    for name in ("WORKER_BASE_URL", "WORKER_MODEL_ID", "WORKER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert endpoints.unusable(deployment.root, CATALOG_PATH, "crosscheck", slug=SLUG,
                              remote_allowed=projects.allows_remote_source) is None


# --- filing refuses, in one sentence --------------------------------------------


def _intent(**overrides) -> dict:
    intent = {"project": SLUG, "title": "Read the amount", "goal": "Read the amount",
              "acceptance_criteria": ["the amount is read"],
              "test_paths": ["tests/test_thing.py"], "impl_paths": ["src/thing.py"],
              "acceptance": ACCEPTANCE}
    intent.update(overrides)
    return intent


def _planner(conn):
    def factory():
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        return conn
    return factory


def _call(conn, tool, **args) -> tuple[bool, str]:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}}, _planner(conn))
    result = response["result"]
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()
    return result["isError"], result["content"][0]["text"]


def _project_row(conn, slug=SLUG) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'acme', %s)"
        " RETURNING id", (slug, slug)).fetchone()[0]
    conn.commit()
    return project_id


def _tasks(conn, project_id) -> int:
    return conn.execute("SELECT count(*) FROM tasks WHERE project_id = %s",
                        (project_id,)).fetchone()[0]


def test_a_cross_check_without_endpoint_settings_is_refused_at_filing(conn, deployment):
    deployment.project()
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent(crosscheck=True))

    assert failed, text
    assert text.count(". ") == 0 and text.endswith("."), "one sentence: " + text
    assert "cross-check" in text and "profile crosscheck has no Endpoint Settings" in text
    assert "crosscheck: false" in text
    assert _tasks(conn, project_id) == 0, "nothing is filed"

    # The preview says the same before anything is filed.
    failed, preview = _call(conn, "preview_task", **_intent(crosscheck=True))
    assert "profile crosscheck has no Endpoint Settings" in preview, preview


def test_a_cross_check_with_a_usable_endpoint_is_filed(conn, deployment):
    deployment.project()
    deployment.write("crosscheck", LOCAL)
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent(crosscheck=True))

    assert not failed, text
    assert _tasks(conn, project_id) == 1


def test_the_projects_default_cross_check_is_checked_too(conn, deployment):
    deployment.project(settings={"stages": {"crosscheck": True}})
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent())
    assert failed and "profile crosscheck" in text, text

    failed, text = _call(conn, "create_task", **_intent(crosscheck=False))
    assert not failed, text
    assert _tasks(conn, project_id) == 1


def test_a_task_without_a_cross_check_never_asks(conn, deployment):
    deployment.project()
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent())

    assert not failed, text
    assert _tasks(conn, project_id) == 1


def test_a_remote_cross_check_needs_the_projects_consent(conn, deployment):
    deployment.project()
    deployment.write("crosscheck", REMOTE)
    _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent(crosscheck=True))

    assert failed and "has not allowed a remote source" in text, text


def test_turning_the_cross_check_on_in_an_update_is_refused_the_same_way(
        conn, deployment):
    deployment.project()
    project_id = _project_row(conn)
    failed, text = _call(conn, "create_task", **_intent())
    assert not failed, text
    task = conn.execute("SELECT id FROM tasks WHERE project_id = %s",
                        (project_id,)).fetchone()[0]

    failed, text = _call(conn, "update_parked_task", task=task, crosscheck=True)

    assert failed and "profile crosscheck has no Endpoint Settings" in text, text
    plan = [row[0] for row in conn.execute(
        "SELECT w.profile FROM task_stages s JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s", (task,)).fetchall()]
    assert stages.CROSSCHECK_PROFILE not in plan


def test_a_holdout_project_without_a_holdout_endpoint_refuses_the_task(conn, deployment):
    deployment.project(settings={"proof": {"holdout": {"mode": "advisory"}}})
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent())

    assert failed, text
    assert text.count(". ") == 0 and text.endswith("."), "one sentence: " + text
    assert "proof.holdout.mode advisory" in text
    assert "profile holdout has no Endpoint Settings" in text
    assert "set proof.holdout.mode to off" in text
    assert _tasks(conn, project_id) == 0

    deployment.write("holdout", LOCAL)
    failed, text = _call(conn, "create_task", **_intent())
    assert not failed, text


def test_both_missing_are_both_said(conn, deployment):
    deployment.project(settings={"proof": {"holdout": {"mode": "advisory"}}})
    _project_row(conn)

    failed, text = _call(conn, "create_task", **_intent(crosscheck=True))

    assert failed
    assert "profile crosscheck" in text and "profile holdout" in text


def test_a_plan_is_refused_whole(conn, deployment):
    deployment.project()
    project_id = _project_row(conn)

    failed, text = _call(conn, "create_plan", project=SLUG, tasks=[
        {**{k: v for k, v in _intent().items() if k != "project"}, "ref": "a"},
        {**{k: v for k, v in _intent(title="Write it", test_paths=["tests/test_b.py"],
                                     impl_paths=["src/b.py"],
                                     acceptance=ACCEPTANCE.replace("test_thing",
                                                                   "test_b"),
                                     crosscheck=True).items()
            if k != "project"}, "ref": "b"},
    ])

    assert failed and "profile crosscheck" in text, text
    assert _tasks(conn, project_id) == 0


# --- what happened before: the real builder, the Task already filed ---------------


@requires_docker
def test_today_a_filed_cross_check_without_endpoint_ends_as_not_finished(
        conn, forge_root, tmp_path, image, deployment, monkeypatch):
    """The run's case, reproduced with the real ``carry``: every other Worker has
    a local endpoint, the crosscheck profile has none. The Task is built to the
    end, the cross-check's first request is refused by the builder, and the pull
    request says the cross-check did not finish — after the whole build. This
    is still the answer for a Task filed before its endpoint was removed; the
    filing check above keeps a new one from getting here."""
    _with_resolver(test_crosscheck, deployment, monkeypatch)
    world = test_crosscheck._run(conn, forge_root, tmp_path, test_crosscheck._script())

    assert world.outcome == "reviewing", [
        (row["stage"], row["outcome"], row["reason"]) for row in world.attempts]
    refused = [row for row in world.attempts if row["outcome"] != "pass"]
    assert refused and "locality is undeclared" in (refused[0]["reason"] or ""), refused
    assert "profile crosscheck" in refused[0]["reason"]
    body = world.forge.created[0]["body"]
    assert "- not finished: config: the endpoint's locality is undeclared" in body
    assert world.asked["crosscheck"] == 0, "no request reached the model"


def _with_resolver(module, deployment, monkeypatch):
    """Point ``module``'s Scheduler deps at a real resolver over the deployment."""
    for profile in ("testwriter", "implementer-small", "reporter"):
        deployment.write(profile, LOCAL)
    resolver = endpoints.Resolver(deployment.root, CATALOG_PATH)
    original = module._deps

    def with_resolver(forge_root, tmp_path, url, forge=None, **kwargs):
        monkeypatch.setenv("WORKER_BASE_URL", url)
        return dataclasses.replace(original(forge_root, tmp_path, url, forge, **kwargs),
                                   endpoints=resolver)

    monkeypatch.setattr(module, "_deps", with_resolver)


@requires_docker
def test_today_a_holdout_without_endpoint_is_a_problem_after_the_build(
        conn, forge_root, tmp_path, image, deployment, monkeypatch):
    """The same for ``proof.holdout.mode``: the Task is built, the holdout
    Worker's request is refused, and the pull request carries the refusal."""
    _with_resolver(test_holdout, deployment, monkeypatch)

    outcome, package, forge, seen, _, _ = test_holdout._run(
        conn, forge_root, tmp_path, monkeypatch)

    assert outcome == "reviewing"
    held = evidence.read_manifest(package)["tests"]["holdout"]
    assert "locality is undeclared" in held["problem"], held
    assert "holdout" not in seen, "no request reached the model"

