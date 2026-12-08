"""tests/test_evidence_view.py — the panel's read of a Task's Evidence Packages.

The panel is a reader of the packages, never their writer: three routes, all
``GET``, list a Task's packages, answer one manifest and hand one whole package
over as an archive — the thing a human takes to another machine to run
``verify`` on. They need a session like every other route, they name a package
by its Task and epoch and never by a path, and a Task with no package answers
an empty list rather than an error.
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import evidence, verify  # noqa: E402
from _support import _reset_sink  # noqa: E402,F401
from test_task_view import (  # noqa: E402,F401
    _get,
    _login,
    _request,
    make_project,
    make_task,
    panel,
)


def _port(panel) -> int:
    return panel.server_address[1]


def _sealed(project_id, task_id, epoch, outcome="green"):
    recorder = evidence.begin(project=project_id, task=task_id, epoch=epoch)
    recorder.entry("scheduler.gate", {"gate": "red", "passed": True})
    recorder.file("junit/attempt-1.xml", b"<testsuite/>")
    return recorder.seal({"outcome": outcome,
                          "package": {"task": task_id, "epoch": epoch}})


def test_a_task_s_packages_are_listed_oldest_execution_first(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    first = _sealed(project_id, task_id, 1, "refused")
    second = _sealed(project_id, task_id, 2)
    cookie = _login(_port(panel))

    status, body = _get(_port(panel), f"/api/evidence/{task_id}", cookie)

    assert status == 200
    assert [(item["epoch"], item["outcome"], item["root"], item["sealed"])
            for item in body["packages"]] == [
        (1, "refused", first.root, True), (2, "green", second.root, True)]
    assert body["verify"].startswith("scripts/verify.sh")


def test_the_task_view_lists_them_too(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    seal = _sealed(project_id, task_id, 1)
    cookie = _login(_port(panel))

    _, body = _get(_port(panel), f"/api/tasks/{task_id}", cookie)

    assert [item["root"] for item in body["evidence"]] == [seal.root]


def test_a_task_without_a_package_answers_an_empty_list(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    cookie = _login(_port(panel))

    assert _get(_port(panel), f"/api/evidence/{task_id}", cookie)[1]["packages"] == []
    assert _get(_port(panel), f"/api/tasks/{task_id}", cookie)[1]["evidence"] == []
    assert _get(_port(panel), "/api/evidence/987654", cookie)[0] == 404


def test_one_manifest_is_answered_as_it_was_sealed(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    seal = _sealed(project_id, task_id, 3)
    cookie = _login(_port(panel))

    status, body = _get(_port(panel), f"/api/evidence/{task_id}/3/manifest", cookie)

    assert status == 200
    assert body == evidence.read_manifest(seal.directory)
    assert _get(_port(panel), f"/api/evidence/{task_id}/4/manifest", cookie)[0] == 404


def test_the_archive_is_the_whole_package_and_verifies_elsewhere(panel, conn,
                                                                 tmp_path):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    seal = _sealed(project_id, task_id, 1)
    cookie = _login(_port(panel))

    status, body = _request(_port(panel), "GET",
                            f"/api/evidence/{task_id}/1/package.tar.gz",
                            headers={"Cookie": cookie})

    assert status == 200
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        archive.extractall(tmp_path, filter="data")
    (taken,) = list(tmp_path.iterdir())
    assert taken.name == seal.directory.name
    points = verify.chain_points(taken, root=seal.root)
    assert not [point for point in points if point.verdict == verify.REFUTED]


def test_every_route_needs_a_session(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    _sealed(project_id, task_id, 1)

    for path in (f"/api/evidence/{task_id}", f"/api/evidence/{task_id}/1/manifest",
                 f"/api/evidence/{task_id}/1/package.tar.gz"):
        assert _request(_port(panel), "GET", path)[0] == 401, path
