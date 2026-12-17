"""tests/test_replan_harness.py — the benchmark harness's re-plan, against the product.

The harness's ``replan`` command (``scripts/bench/owner.py``) calls
``POST /api/tasks/{task}/replan`` and reads ``session`` from the answer; where
the product had no such route it carried the failure to the session by hand and
logged that as overhead. Against the panel's real route, with a real TPH behind
it, the command logs exactly one decision of kind "re-plan" and no overhead.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from test_replan_message import (  # noqa: E402,F401
    _reset_sink,
    failed_task,
    make_project,
    make_session,
)
from test_replan_panel import _http, _login, panel, tph_for_panel  # noqa: E402,F401
from test_replan_tph import _finished, fake_model  # noqa: E402,F401
from test_tph_service import REPLIED, wait_until  # noqa: E402


# --- 6. the benchmark harness, against the real route ------------------------------------


def test_the_harnesss_replan_against_the_real_route_logs_one_decision(
        panel, conn, fresh_db, tmp_path):
    from scripts.bench import actions
    import test_bench_owner as bench

    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    port = panel.server_address[1]
    cookie = _login(port)

    class Panel(bench.FakePanel):
        """The fake panel for everything the harness does before, the real one
        for the Task's view and its re-plan."""

        def call(self, method, path, body=None):
            if path.startswith(f"/api/tasks/{task_id}"):
                self.calls.append((method, path, body))
                status, _c, answer = _http(
                    port, method, path, cookie=cookie,
                    body=None if body is None else json.dumps(body).encode())
                return status, answer
            return super().call(method, path, body)

    world = bench.World(tmp_path)
    world.panel = Panel()
    owner, _ordered_session = bench.ordered(world)

    line = owner.replan("zins", 1, task_id)

    assert (line["kind"], line["group"], line["via"]) == (
        "replan", "decision", "product: re-plan")
    assert line["ok"] is True and line["session"] == session
    replans = [row for row in world.log() if row["kind"] == "replan"]
    assert len(replans) == 1
    assert actions.sums(world.log())["by_kind"].get("carry-failure") is None
    wait_until(lambda: _finished(fresh_db, session, REPLIED), what="the turn")
