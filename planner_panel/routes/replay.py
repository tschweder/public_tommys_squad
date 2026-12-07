"""planner_panel/routes/replay.py — the replay runs and the promotion gate.

A configuration change is measured before it is kept, and the
measurement is only worth keeping if the human can see it and act on it. The
Replay tab's two routes — the frontend has no replay view yet, so these are the
routes named here and nothing renders them:

- ``GET /api/replay`` — the sets, the candidates, the recent runs and each
  case's verdicts as text, with the **active baseline** and the thresholds in
  force. It reads PostgreSQL and nothing else.
- ``POST /api/replay/promote {"sha256"}`` — the human's promotion. The panel
  aggregates the candidate's paired runs against the active baseline with
  ``replay.run_set`` and, **only when they meet the deployment's thresholds**
  (``REPLAY_MIN_SAMPLES``, ``REPLAY_MIN_MEAN_DELTA``, ``REPLAY_MIN_WIN_RATE``),
  calls ``tomsquad_promote_baseline`` through the panel's
  own role and answers ``{"ok": true}``. A candidate that does not meet them,
  that is not a stored candidate, or that is already the baseline is refused
  with 409 and the numbers.

**Nothing here runs a replay, calls a model, opens a Sandbox or touches
Forgejo.** A replay spends compute and a Sandbox, so the role that measures is
the builder (``0011_replay_promotion.sql``); the panel owns the human's act:
it reads the record, applies the thresholds and executes the one SQL function
only its role may execute. And **nothing here promotes on
its own** — the promotion happens in the request that asks for it, on the
human's word, or not at all.
"""

from __future__ import annotations

import json

import psycopg

from agentctl import debuglog, replay

from ..app import Response

COMPONENT = "panel"

# The actor every promotion through this route records (a human
# action through the panel's role).
ACTOR = "panel"

# How many runs GET returns; the record is append-only and grows forever, and
# a view wants the recent ones.
RECENT_RUNS = 50

_SETS = (
    "SELECT s.id, s.name, s.case_ids FROM replay_sets s ORDER BY s.id"
)
_CANDIDATES = (
    "SELECT c.sha256, c.created_at FROM replay_candidates c ORDER BY c.created_at, c.sha256"
)
_BASELINE = (
    "SELECT b.sha256, b.actor, b.promoted_at FROM replay_baseline b WHERE b.id = 1"
)
_RUNS = (
    "SELECT r.id, r.candidate, r.case_id, c.task_id, r.verdict, r.attempts,"
    " r.tokens_in, r.tokens_out, r.recorded_at"
    " FROM replay_runs r JOIN replay_cases c ON c.id = r.case_id"
    " ORDER BY r.id DESC LIMIT %s"
)
_CASES = (
    "SELECT c.id, c.task_id, t.title, c.base_sha, c.created_at FROM replay_cases c"
    " JOIN tasks t ON t.id = c.task_id ORDER BY c.id"
)
_VERDICTS = (
    "SELECT r.case_id, r.candidate, r.verdict, r.recorded_at FROM replay_runs r"
    " ORDER BY r.case_id, r.id"
)


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, as the frontend tells it from the router's."""
    return Response.json({"ok": False, "error": message}, status)


def _ts(value):
    return None if value is None else value.isoformat()


def _body(request):
    """``(data, refusal)``: the JSON object a POST carries, or why it is refused."""
    if not request.body:
        return {}, None
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _sha256(raw):
    """The candidate a promotion names, or why the body is refused.

    A candidate is addressed by the sha256 of its canonical form, which is 64
    lower-case hexadecimal characters (``canonical_sha256``); anything
    else is refused here, before the function is called.
    """
    if not isinstance(raw, str):
        return None, _refusal("`sha256` must be a candidate's sha256")
    sha = raw.strip().lower()
    if len(sha) != 64 or any(character not in "0123456789abcdef" for character in sha):
        return None, _refusal("`sha256` must be a candidate's sha256")
    return sha, None


def _message(error) -> str:
    """The database's own refusal message, without psycopg's decoration."""
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    if primary:
        return primary
    return " ".join(str(error).split()) or error.__class__.__name__


# --- GET /api/replay ------------------------------------------------------------


def _runs_view(conn) -> list:
    return [
        {"id": row[0], "candidate": row[1], "case": row[2], "task": row[3],
         "verdict": row[4], "attempts": row[5], "tokens_in": row[6],
         "tokens_out": row[7], "recorded_at": _ts(row[8])}
        for row in conn.execute(_RUNS, (RECENT_RUNS,)).fetchall()
    ]


def _cases_view(conn) -> list:
    verdicts: dict = {}
    for case_id, candidate, verdict, recorded_at in conn.execute(_VERDICTS).fetchall():
        verdicts.setdefault(case_id, []).append(
            {"candidate": candidate, "verdict": verdict,
             "recorded_at": _ts(recorded_at)})
    return [
        {"case": row[0], "task": row[1], "title": row[2], "base_sha": row[3],
         "recorded_at": _ts(row[4]), "verdicts": verdicts.get(row[0], [])}
        for row in conn.execute(_CASES).fetchall()
    ]


def _view_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            sets = [{"id": row[0], "name": row[1], "cases": list(row[2] or [])}
                    for row in connection.execute(_SETS).fetchall()]
            baseline_row = connection.execute(_BASELINE).fetchone()
            baseline = None if baseline_row is None else {
                "sha256": baseline_row[0], "actor": baseline_row[1],
                "updated_at": _ts(baseline_row[2])}
            baseline_sha = None if baseline is None else baseline["sha256"]
            candidates = [
                {"sha256": row[0], "created_at": _ts(row[1]),
                 "baseline": row[0] == baseline_sha}
                for row in connection.execute(_CANDIDATES).fetchall()
            ]
            runs = _runs_view(connection)
            cases = _cases_view(connection)
            limits = replay.thresholds()

        debuglog.emit(COMPONENT, "panel.replay", sets=len(sets),
                      candidates=len(candidates), runs=len(runs),
                      cases=len(cases),
                      baseline=baseline_sha is not None)
        return Response.json({"sets": sets, "candidates": candidates,
                              "baseline": baseline, "runs": runs,
                              "cases": cases, "thresholds": limits})
    return handle


# --- POST /api/replay/promote ---------------------------------------------------


def _refusals(summary) -> str:
    """Why a candidate may not be promoted: the thresholds it did not meet."""
    return ("the candidate does not meet the replay thresholds: "
            + "; ".join(summary["reasons"]))


def _promote_handler(deps):
    def handle(request) -> Response:
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        sha, refusal = _sha256(data.get("sha256"))
        if refusal is not None:
            return refusal

        with deps.db() as connection:
            candidate = connection.execute(
                "SELECT 1 FROM replay_candidates WHERE sha256 = %s", (sha,)
            ).fetchone()
            if candidate is None:
                return _refusal(f"no candidate {sha}", 409)
            baseline = connection.execute(_BASELINE).fetchone()
            if baseline is not None and baseline[0] == sha:
                return _refusal(f"{sha} is already the active baseline", 409)

            # The aggregation is the runner's, the thresholds are the
            # deployment's, and the decision is the human's: this route applies
            # nothing of its own.
            summary = replay.run_set(connection, sha, None)
            if not summary["meets"]:
                debuglog.emit(COMPONENT, "panel.replay_refused", candidate=sha,
                               samples=summary["samples"],
                               mean_delta=summary["mean_delta"],
                               win_rate=summary["win_rate"],
                               reasons=summary["reasons"])
                return _refusal(_refusals(summary), 409)

            try:
                promoted = connection.execute(
                    "SELECT tomsquad_promote_baseline(%s, %s)", (sha, ACTOR)
                ).fetchone()[0]
                connection.commit()
            except psycopg.Error as failure:
                connection.rollback()
                return _refusal(_message(failure), 409)

        debuglog.emit(COMPONENT, "panel.replay_promoted", candidate=sha,
                      actor=ACTOR, samples=summary["samples"],
                      mean_delta=summary["mean_delta"],
                      win_rate=summary["win_rate"], promoted=promoted)
        return Response.json({"ok": True})
    return handle


def register(router, deps) -> None:
    """The Replay tab's two routes: the record, and the human's promotion."""
    router.add("GET", "/api/replay", _view_handler(deps))
    router.add("POST", "/api/replay/promote", _promote_handler(deps))
