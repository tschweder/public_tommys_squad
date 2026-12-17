"""tests/test_authors_carry.py — the line that says who wrote what.

Every pull request of a Task with a test Stage carries one line, read from the
Scheduler's own facts — the model id each attempt row records when the attempt
starts (``attempts.model_id``): the model that wrote the tests, the model that
wrote the implementation, and, when they are the same model, the words "the
same model wrote both". The Evidence Package holds the same fact.

The line reads the attempts that passed: the test Stage's Workers, the
cross-check when it appended tests, and the implementation Stage's Workers,
including the round after the cross-check. A refused attempt's model wrote
nothing that reached the branch. A Task with no test Stage — a ``refactor``, a
``protected`` Task without tests, a docs Task — gets no line.

The first part is the rule on the Scheduler's facts and needs nothing. The
second runs the real ``carry()`` as ``tests/test_carry.py`` does, once with the
one deployment model and once with each profile's own Endpoint Settings, and
reads the pull request, the attempt rows and the sealed manifest.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, config, endpoints, evidence, reports  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _project_row,
    _release_debug_sink,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    FakeForgejo,
    _deps,
    _green,
    _project,
    _task,
    forge_root,
    model_server,
)

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

SAME = "the same model wrote both"


# --- the rule, on the Scheduler's facts ---------------------------------------


def _run(stage_type, attempt_id, model, *, stage=1, worker=1, changes=(),
         after_crosscheck=False):
    """One passing position, as ``facts.runs`` holds it."""
    return carry._Run(
        stage={"type": stage_type, "ordinal": stage, "workers": [{}, {}]},
        worker={"ordinal": worker, "id": attempt_id},
        profile={"name": f"{stage_type}-profile"}, attempt_id=attempt_id,
        start="0" * 40, model_id=model, changes=list(changes),
        after_crosscheck=after_crosscheck)


def test_the_line_names_the_test_model_and_the_implementation_model():
    authors = carry._authors([_run("test", 11, "model-a"),
                              _run("implementation", 12, "model-b", stage=2),
                              _run("report", 13, "model-c", stage=3)])

    assert authors["tests"] == [{"attempt": 11, "position": "1.1", "model": "model-a"}]
    assert authors["implementation"] == [
        {"attempt": 12, "position": "2.1", "model": "model-b"}]
    assert authors["same"] is False
    assert authors["line"] == ("Who wrote what: the tests were written by `model-a`,"
                               " the implementation by `model-b`.")
    assert SAME not in authors["line"]
    assert "model-c" not in authors["line"]      # the Reporter wrote neither


def test_the_line_says_the_same_model_wrote_both_when_it_did():
    authors = carry._authors([_run("test", 11, "model-a"),
                              _run("implementation", 12, "model-a", stage=2)])

    assert authors["same"] is True
    assert authors["line"] == ("Who wrote what: the tests were written by `model-a`,"
                               " the implementation by `model-a`; the same model"
                               " wrote both.")


def test_every_worker_of_a_stage_is_named_once_in_the_order_they_ran():
    authors = carry._authors([
        _run("test", 11, "model-a"), _run("test", 12, "model-b", worker=2),
        _run("test", 13, "model-a", worker=3),
        _run("implementation", 14, "model-c", stage=2)])

    assert [entry["model"] for entry in authors["tests"]] == [
        "model-a", "model-b", "model-a"]
    assert authors["line"] == ("Who wrote what: the tests were written by `model-a`"
                               " and `model-b`, the implementation by `model-c`.")


def test_a_model_on_both_sides_among_others_is_named_but_not_as_the_same_model():
    authors = carry._authors([
        _run("test", 11, "model-a"), _run("test", 12, "model-b", worker=2),
        _run("implementation", 13, "model-b", stage=2)])

    assert authors["same"] is False
    assert SAME not in authors["line"]
    assert authors["line"] == ("Who wrote what: the tests were written by `model-a`"
                               " and `model-b`, the implementation by `model-b`;"
                               " `model-b` wrote part of both.")


def test_the_cross_check_counts_among_the_tests_only_when_it_appended_some():
    green = [_run("test", 11, "model-a"),
             _run("implementation", 12, "model-b", stage=2)]

    found = carry._authors(green + [
        _run(carry.CROSSCHECK, 13, "model-c", stage=3,
             changes=[("M", "tests/test_add.py")]),
        _run("implementation", 14, "model-d", stage=2, after_crosscheck=True)])
    assert [entry["model"] for entry in found["tests"]] == ["model-a", "model-c"]
    assert [entry["model"] for entry in found["implementation"]] == [
        "model-b", "model-d"]

    nothing = carry._authors(green + [_run(carry.CROSSCHECK, 13, "model-c", stage=3)])
    assert [entry["model"] for entry in nothing["tests"]] == ["model-a"]


def test_a_task_with_no_test_stage_gets_no_line():
    # A refactor, a protected Task without tests: implementation and report.
    assert carry._authors([_run("implementation", 12, "model-b"),
                           _run("report", 13, "model-b", stage=2)]) is None
    # A docs Task: its one Worker writes documentation.
    assert carry._authors([_run(carry.DOCS_KIND, 14, "model-b")]) is None
    # A Task that has not reached its implementation yet.
    assert carry._authors([_run("test", 11, "model-a")]) is None


def test_an_attempt_without_a_recorded_model_says_so():
    authors = carry._authors([_run("test", 11, None),
                              _run("implementation", 12, "model-b", stage=2)])
    assert authors["line"] == ("Who wrote what: the tests were written by an"
                               " unrecorded model, the implementation by"
                               " `model-b`.")


def test_two_unrecorded_sides_are_not_called_the_same_model():
    authors = carry._authors([_run("test", 11, None),
                              _run("implementation", 12, None, stage=2)])
    line = ("Who wrote what: the tests were written by an unrecorded model, the"
            " implementation by an unrecorded model.")
    assert authors["same"] is False
    assert authors["line"] == line
    assert reports.authors_line([None], [None]) == line
    # Nor is an unrecorded model on both sides among others said to have
    # written part of both: nothing says it was one model.
    assert reports.authors_line([None, "model-a"], [None]) == (
        "Who wrote what: the tests were written by an unrecorded model and"
        " `model-a`, the implementation by an unrecorded model.")


def test_a_model_id_cannot_leave_its_code_span_or_its_line():
    # Endpoint Settings take any non-empty text as a model id. A backtick
    # would end a one-backtick code span, and a newline would end the line
    # and let what follows (`<!--`) hide the rest of the pull request body.
    odd = "a`b\n<!-- c"
    authors = carry._authors([_run("test", 11, odd),
                              _run("implementation", 12, "model-b", stage=2)])

    assert authors["line"] == ("Who wrote what: the tests were written by"
                               " ``a`b\\n<!-- c``, the implementation by"
                               " `model-b`.")
    assert "\n" not in authors["line"]
    # The manifest keeps the id exactly as the attempt row holds it.
    assert authors["tests"][0]["model"] == odd
    # An id that starts or ends with a backtick is padded inside its span,
    # and a longer run of backticks gets a longer fence.
    assert reports.authors_line(["`x`"], ["y``z"]) == (
        "Who wrote what: the tests were written by `` `x` ``, the"
        " implementation by ```y``z```.")
    # A tab, a carriage return and other unprintable characters are shown
    # escaped, never as themselves.
    assert reports.authors_line(["t\tu\rv w"], ["m"]) == (
        "Who wrote what: the tests were written by `t\\tu\\rv\\u2028w`, the"
        " implementation by `m`.")


# --- the line in the Success Report --------------------------------------------


def test_the_success_report_carries_the_line_below_the_acceptance_command():
    line = ("Who wrote what: the tests were written by `model-a`, the"
            " implementation by `model-b`.")
    body = reports.success_report({"task_id": 7, "task_title": "Add",
                                   "acceptance": "pytest",
                                   "authors": {"line": line}})
    assert f"Acceptance command: pytest\n\n{line}\n\n| Stage |" in body


def test_a_success_report_without_the_fact_is_the_form_it_always_was():
    body = reports.success_report({"task_id": 7, "task_title": "Add",
                                   "acceptance": "pytest", "authors": None})
    assert "Acceptance command: pytest\n\n| Stage |" in body
    assert "Who wrote what" not in body


# --- the real carry() ------------------------------------------------------------


def _models_of(conn, task_id, epoch) -> dict:
    """Each passing attempt's ``model_id``, by its Stage, as the queue holds it."""
    rows = conn.execute(
        "SELECT s.type, a.model_id FROM attempts a JOIN task_stages s"
        " ON s.id = a.stage_id WHERE a.task_id = %s AND a.epoch = %s"
        " AND a.outcome = 'pass' ORDER BY a.id", (task_id, epoch)).fetchall()
    return {stage: model for stage, model in rows}


@requires_docker
def test_one_model_for_every_worker_is_named_as_the_same_model_on_both_sides(
        conn, forge_root, tmp_path, image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    forge = FakeForgejo()
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    models = _models_of(conn, task_id, claim.epoch)
    assert models["test"] == models["implementation"] == "fake-model"
    line = ("Who wrote what: the tests were written by `fake-model`, the"
            f" implementation by `fake-model`; {SAME}.")
    body = forge.created[0]["body"]
    assert body.count(line) == 1

    manifest = evidence.read_manifest(evidence.package_dir(project_id, task_id,
                                                           claim.epoch))
    assert manifest["authors"]["line"] == line
    assert manifest["authors"]["same"] is True
    assert [entry["model"] for entry in manifest["authors"]["tests"]] == ["fake-model"]
    assert [entry["position"] for entry in manifest["authors"]["implementation"]] \
        == ["2.1"]


def _write_endpoint(root, profile, url, model) -> None:
    directory = Path(root) / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{profile}.yaml").write_text(yaml.safe_dump(
        {"provider": "vllm", "model": model, "base_url": url, "locality": "local"}),
        encoding="utf-8")


@requires_docker
def test_two_models_are_named_each_for_what_it_wrote(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    monkeypatch.setenv("VLLM_API_KEY", "sk-not-a-real-key")
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    root = tmp_path / "deployment"
    _write_endpoint(root, "testwriter", url, "tests-model")
    _write_endpoint(root, "implementer-small", url, "code-model")
    _write_endpoint(root, "reporter", url, "note-model")
    forge = FakeForgejo()
    deps = carry.Deps(
        engine=config.EngineSettings(), forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=url, model_id="deployment-model", api_key=None)),
        model_id="deployment-model", git_user="tomsquad-bot",
        git_token="bot-token", forge_url=str(forge_root),
        root=tmp_path / "checkouts", paused=lambda project_id: False,
        clock=time.monotonic, endpoints=endpoints.Resolver(root, CATALOG_PATH))
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert _models_of(conn, task_id, claim.epoch) == {
        "test": "tests-model", "implementation": "code-model", "report": "note-model"}
    line = ("Who wrote what: the tests were written by `tests-model`, the"
            " implementation by `code-model`.")
    body = forge.created[0]["body"]
    assert body.count(line) == 1
    assert SAME not in body
    assert "deployment-model" not in body

    manifest = evidence.read_manifest(evidence.package_dir(project_id, task_id,
                                                           claim.epoch))
    assert manifest["authors"]["line"] == line
    assert manifest["authors"]["same"] is False
    assert [entry["model"] for entry in manifest["authors"]["tests"]] == ["tests-model"]
    assert [entry["model"] for entry in manifest["authors"]["implementation"]] \
        == ["code-model"]
