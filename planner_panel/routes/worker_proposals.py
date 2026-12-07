"""planner_panel/routes/worker_proposals.py — the review surface for worker bundles.

A worker bundle is a multi-part decision, and the panel is where the human reads
it as one thing and decides. This module answers
the Worker proposals view in exactly the shape the *Panel views* contract gives:

- ``GET /api/worker-proposals`` — the pending bundles first and the decided ones
  after, each with its provenance (who filed it, in which Planner session, when)
  and the decision it got. **No bundle body**: a list of decisions carries no
  prompt and no skill text, because the view asks one bundle's detail before it
  shows any text a model wrote;
- ``GET /api/worker-proposals/<id>`` — the bundle and **every part with its
  outcome**: ``writes now`` for the profile and the prompt, ``waits for your
  approval`` for each skill it carries, ``shown only`` for the endpoint
  preference — and a unified diff against the nearest existing profile of the
  same Stage type, so "how is this different from what we have?" is answered
  before the human decides;
- ``POST …/approve`` — ``worker_proposals.approve``, the module's one
  writer. Its optional ``prompt_text`` is the human's own edit, which is the
  same reading the Skills tab's "edit, then approve" has: the text that is
  written is the text the human approved (the Skills tab's rule, applied here);
- ``POST …/reject {"reason"}`` — ``tomsquad_reject_worker``, which
  refuses a blank reason in the database's own words and records the human's
  sentence on the row. A refusal's reason is what the next reader needs;
- ``POST …/deprecate {"reason"}`` and ``POST …/undeprecate {"reason"}`` — the
  two recorded human acts, each its own function over its own insert-only row
  (0046). Deprecation is the softer act: the plans that exist keep running and a
  new plan may not name the profile; it is reversible, and un-deprecating writes
  its own row with its own reason. It is **not** a profile's retirement, which has
  its own function and its own row and is reported beside it.

The read carries what a person deciding on a bundle needs: the
proposal's own ``scope`` and Stage types (in the list and the detail), the
name's deprecation and retirement **history** with each row's reason, actor and
time, the one control the state allows — ``deprecate``, ``undeprecate`` or
``null`` — and the **refusals** a decided row can still carry: a name that
shadows a built-in, and a prompt that is credential-shaped, each in the owning
function's own words. A control the state does not allow is absent, not
disabled: the route answers which one is allowed, and the view
renders exactly that.

**The panel writes no file itself**. This module opens no file
for writing, calls no write primitive and names no path under a profile or
prompt directory; it calls ``approve``, which is the one writer, and it
*reads* the profile directory only to compute the diff. What
a part's outcome says is exactly what will happen on approval: two files and a
set of pending skill proposals.

**Provenance, and where it comes from.** A bundle's row records who filed it and
when (0039's ``created_by`` and ``created_at``) and nothing about the session:
the filing tool does not store one, and 0039 has no column for it. The Planner's
own loop *does* record every call it runs — ``planner_events`` holds a
``tool_call`` whose payload is the tool's name and arguments — so the session a
bundle was filed in is read from that recorded call, and the endpoint preference
the bundle carried is read from the same place (0039 deliberately has no column
for it either). A bundle filed through the board's MCP door records no
session (its ``ToolContext`` has none), so its provenance answers a null
session and the view says so rather than inventing one. Two filings of one name
are paired by their order: the n-th row with a name belongs to the n-th recorded
call with that name. That is a read of the queue's own record and a projection,
never a second store.

A route's own error is ``{"ok": false, "error": <text>}`` with a 4xx status: a
refusal from the database function is a 409 in the function's own words, a
missing or blank reason is a 400, and an unknown bundle is a 404. Every decision
is emitted for the debug view; nothing here calls a model, reads
Forgejo or writes outside the approval's two files.
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path

import psycopg
import yaml

from agentctl import debuglog, profiles
from agentctl.profiles import ProfileError
from agentctl.worker_proposals import (ApprovalError, BundleError, approve,
                                       validate)

from ..app import Response
from . import profiles as profile_editor

COMPONENT = "panel"

#: The human's decisions are the panel's, and its role is how they are made.
#: The approval records the same actor.
ACTOR = "panel"

#: The three outcomes a bundle's parts can have. They are sentences a
#: person reads in the view, so they are written once here and never re-worded
#: by a second file.
WRITES_NOW = "writes now"
WAITS_FOR_APPROVAL = "waits for your approval"
SHOWN_ONLY = "shown only"

#: One bundle's columns, in the order every reader below unpacks them.
_COLUMNS = (
    "id, name, scope, stage, stages, prompt_text, allowed_tools, max_turns,"
    " timeout, skills, state, created_by, created_at, approval, decided_by,"
    " decided_at, reason"
)

#: The list: the pending bundles first, then the decided ones. A pending bundle
#: is a decision the human still owes, so it is never below a decided one.
_LIST = (f"SELECT {_COLUMNS} FROM worker_proposals"
         " ORDER BY (state = 'pending') DESC, id")

_ONE = f"SELECT {_COLUMNS} FROM worker_proposals WHERE id = %s"

#: The name's two histories. Each is its own table and its own act —
#: 0046's deprecation and 0045's retirement — read in id order so the
#: newest row is the state and every earlier row is the history.
_DEPRECATIONS = ("SELECT deprecated, reason, actor, at FROM worker_deprecations"
                 " WHERE profile = %s ORDER BY id")
_RETIREMENTS = ("SELECT retired, reason, actor, at FROM worker_retirements"
                " WHERE profile = %s ORDER BY id")

#: The Planner's own recorded call for a bundle: its session, that session's
#: title, and the endpoint preference the call carried. ``planner_events`` is
#: where ``agentctl/tph/loop.py`` appends one ``tool_call`` per call, with the
#: tool's name and its arguments; 0039 has no column for either fact. ``rank``
#: pairs an n-th filing of one name with the n-th recorded call of that name,
#: so a name filed twice (refused, then proposed again) keeps its own session.
_CALL = (
    "WITH calls AS ("
    " SELECT id, session, payload->'arguments' AS arguments,"
    " row_number() OVER (PARTITION BY payload->'arguments'->>'name'"
    " ORDER BY id) AS rank"
    " FROM planner_events"
    " WHERE kind = 'tool_call' AND payload->>'name' = 'propose_worker')"
    " SELECT c.session, s.title, c.arguments->>'endpoint_preference'"
    " FROM calls c LEFT JOIN planner_sessions s ON s.id = c.session"
    " WHERE c.arguments->>'name' = %s AND c.rank = %s"
)

_RANK = "SELECT count(*) FROM worker_proposals WHERE name = %s AND id <= %s"


# --- small helpers --------------------------------------------------------------


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, as the frontend tells it from the router's."""
    return Response.json({"ok": False, "error": message}, status)


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None."""
    return None if value is None else value.isoformat()


def _one_line(error) -> str:
    message = " ".join(str(error).split())
    return message or error.__class__.__name__


def _message(error) -> str:
    """The database's own refusal message, without psycopg's decoration."""
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    return primary or _one_line(error)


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


def _root() -> Path:
    """The tree the approval writes: the profile editor's own root.

    Read as the module attribute at call time, so a test — or the browser pass —
    roots one tree for the editor, the Profiles tab and this route together.
    """
    return Path(profile_editor.ROOT)


def _row(row) -> dict:
    """One row, as this module's own bundle dict (the columns' order above)."""
    return {
        "id": row[0],
        "name": row[1],
        "scope": row[2],
        "stage": row[3],
        "stages": list(row[4] or []),
        "prompt_text": row[5],
        "allowed_tools": list(row[6] or []),
        "max_turns": row[7],
        "timeout": row[8],
        "skills": list(row[9] or []),
        "state": row[10],
        "created_by": row[11],
        "created_at": row[12],
        "approval": row[13],
        "decided_by": row[14],
        "decided_at": row[15],
        "reason": row[16],
    }


def _decision(bundle: dict) -> dict | None:
    """The decision a bundle got, or None while it is still pending."""
    if bundle["state"] == "pending":
        return None
    return {"state": bundle["state"], "decided_by": bundle["decided_by"],
            "decided_at": _ts(bundle["decided_at"]), "reason": bundle["reason"]}


def _acts(connection, statement: str, name: str, bit: str) -> list[dict]:
    """One table's rows for a profile, oldest first, as the view reads them.

    A queue that cannot answer — a database that predates 0045 or 0046, no
    connection — answers no rows rather than failing the read: a state that
    could not be read is not a state, and the file's verdict stands (the rule
    ``profiles._retirement`` applies to its own read). The rows are insert-only,
    so their order is the history and their last one is the state.
    """
    try:
        found = connection.execute(statement, (name,)).fetchall()
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        return []
    return [{bit: bool(row[0]), "reason": row[1], "actor": row[2],
             "at": _ts(row[3])} for row in found]


def _history(connection, bundle: dict) -> dict:
    """The name's deprecation and retirement history, and the one control allowed.

    Deprecation (0046) and retirement (0045) are **two acts, not one**: each has
    its own table, its own function and its own rows, so this reads both and
    reports both, and neither can stand in for the other. The newest row of each
    is its state.

    The ``control`` is the route's own answer — the one control
    the state allows, or ``None`` where it allows none. The view renders exactly
    it and computes no rule of its own: a bundle that decided nothing has no
    profile to deprecate yet, and a retired name offers neither act (retirement
    is the permanent one; deprecating it would explain nothing). Absence, not a
    greyed control.

    The two acts are what a person reads *beside the proposal's own scope and
    Stage types*, which is why this is a read of the name the row carries.
    """
    deprecations = _acts(connection, _DEPRECATIONS, bundle["name"], "deprecated")
    retirements = _acts(connection, _RETIREMENTS, bundle["name"], "retired")
    deprecated = bool(deprecations and deprecations[-1]["deprecated"])
    retired = bool(retirements and retirements[-1]["retired"])

    control = None
    if bundle["state"] == "approved" and not retired:
        control = "undeprecate" if deprecated else "deprecate"
    return {"deprecated": deprecated, "retired": retired,
            "deprecations": deprecations, "retirements": retirements,
            "control": control}


def _refusals(bundle: dict, preference) -> list[str]:
    """The named refusals a filed bundle can still carry on the surface.

    The filing door checks every rule when a bundle arrives; a row can still be
    in a database that predates one of them, and a person deciding on it must
    read *why* it cannot be approved — by name, in the owning function's own
    words. The check asks the same validator the door and the approval ask, with
    the name-collision rules set aside: a decided bundle's name **is** a profile,
    so "already taken" is not a refusal on this surface. That is what keeps this
    a read of the rule rather than a second copy of it.
    """
    try:
        validate(_bundle_for_approval(bundle, preference),
                 existing_names=set(), root=_root())
    except BundleError as error:
        # One sentence per fact: the validator and the profile validator it
        # calls can name a shadowed built-in twice, and a person reads one line.
        return list(dict.fromkeys(error.problems))
    return []


def _recorded_call(connection, bundle: dict) -> dict:
    """What the Planner's own recorded call says about this bundle.

    ``session`` and ``session_title`` are the session it was filed in — null
    when the door that filed it records none — and ``preference`` is the
    endpoint preference it asked for and no column stores.
    """
    rank = connection.execute(_RANK, (bundle["name"], bundle["id"])).fetchone()[0]
    row = connection.execute(_CALL, (bundle["name"], rank)).fetchone()
    if row is None:
        return {"session": None, "session_title": None, "preference": None}
    session, title, preference = row
    return {"session": None if session is None else str(session),
            "session_title": title, "preference": preference}


def _listed(connection, bundle: dict) -> dict:
    """One row of the list: its scope and Stages, its decision, and no body.

    The proposal's own ``scope`` and Stage types are here as well as in
    the detail — a person scanning the list reads what a bundle is for before
    opening it — and the named refusals beside the state, so a bundle that cannot
    be approved says why where its decision would have been.
    """
    call = _recorded_call(connection, bundle)
    return {
        "id": bundle["id"],
        "name": bundle["name"],
        "scope": bundle["scope"],
        "stage": bundle["stage"],
        "stages": bundle["stages"],
        "state": bundle["state"],
        "skills": len(bundle["skills"]),
        "provenance": _provenance_from(bundle, call),
        "decision": _decision(bundle),
        "refusals": _refusals(bundle, call["preference"]),
    }


def _fields_of(profile: dict) -> dict:
    """A profile's own seven fields, in the order a bundle carries them.

    ``system_prompt`` is deliberately not one of them: it is the profile's name
    turned into a path, for the profile being diffed and for the bundle alike,
    so a diff of it would say the same thing eight times. The prompt's *text*
    is the bundle's own part, shown beside the diff rather than inside it.
    """
    fields = {
        "name": profile["name"],
        "scope": profile.get("scope"),
        "stage": profile["stage"],
        "stages": list(profiles.stages_of(profile)),
        "allowed_tools": list(profile["allowed_tools"]),
        "max_turns": profile["max_turns"],
        "timeout": profile["timeout"],
    }
    return {key: value for key, value in fields.items() if value is not None}


def _prospective(bundle: dict) -> dict:
    """The profile fields an approval would write, as a bundle decides them."""
    return {
        "name": bundle["name"],
        "scope": bundle["scope"],
        "stage": bundle["stage"],
        "stages": list(bundle["stages"]),
        "allowed_tools": list(bundle["allowed_tools"]),
        "max_turns": bundle["max_turns"],
        "timeout": bundle["timeout"],
    }


def _nearest(bundle: dict) -> dict | None:
    """The existing profile this bundle is closest to, among its Stage type's.

    "Nearest" is a fact about a person reading: the same project first, then the
    fewest tool differences, then the closest turn and timeout bounds, then the
    name — so the diff a human reads is against the profile they would have
    thought of. A malformed file is not a profile the loader accepts, so it is
    skipped rather than diffed against.
    """
    directory = _root() / "profiles"
    candidates = []
    for path in sorted(directory.glob("*.yaml")):
        try:
            found = profiles.load_profile(path, root=_root())
        except ProfileError:
            continue
        if found["stage"] != bundle["stage"]:
            continue
        score = (
            0 if found.get("scope") == bundle["scope"] else 1,
            len(set(found["allowed_tools"]) ^ set(bundle["allowed_tools"])),
            abs(found["max_turns"] - bundle["max_turns"]),
            abs(found["timeout"] - bundle["timeout"]),
            found["name"],
        )
        candidates.append((score, found))
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])[1]


def _diff(nearest: dict | None, bundle: dict) -> str | None:
    """A unified diff from the nearest profile's fields to the bundle's.

    ``None`` when this Stage type has no profile yet — "a new kind of Worker" is
    the honest answer, and an empty diff would read as "identical to nothing".
    Two identical field sets still answer their two header lines, as the skill
    proposal diff does, so the view never has to guess which of the two it has.
    """
    if nearest is None:
        return None
    before = yaml.safe_dump(_fields_of(nearest), sort_keys=False,
                            allow_unicode=True, default_flow_style=False)
    after = yaml.safe_dump(_prospective(bundle), sort_keys=False,
                           allow_unicode=True, default_flow_style=False)
    lines = list(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile=nearest["name"], tofile=bundle["name"], lineterm=""))
    if not lines:
        lines = [f"--- {nearest['name']}", f"+++ {bundle['name']}"]
    return "\n".join(lines)


def _nearest_label(nearest: dict | None) -> dict | None:
    """The profile the diff is against, as the view names it, or None."""
    if nearest is None:
        return None
    return {"name": nearest["name"], "stage": nearest["stage"],
            "scope": nearest.get("scope")}


def _parts(bundle: dict, preference) -> list[dict]:
    """Every part of the bundle, with the outcome the approval gives it.

    The words are fixed: the profile and the prompt **write now**,
    each carried skill **waits for your approval** (it is filed as an ordinary
    pending skill proposal and loads only when the human approves that), and the
    endpoint preference is **shown only**, because an endpoint is a deployment
    value and no endpoint is written.
    """
    parts = [
        {"part": "profile", "outcome": WRITES_NOW,
         "fields": _prospective(bundle)},
        {"part": "prompt", "outcome": WRITES_NOW, "text": bundle["prompt_text"]},
    ]
    for document in bundle["skills"]:
        parts.append({
            "part": "skill",
            "outcome": WAITS_FOR_APPROVAL,
            "name": document.get("name"),
            "stages": list(document.get("stages") or []),
            "text": document.get("text"),
        })
    parts.append({"part": "endpoint", "outcome": SHOWN_ONLY,
                  "preference": preference})
    return parts


def _bundle_for_approval(bundle: dict, preference, *, prompt_text=None) -> dict:
    """The bundle dict ``approve`` re-validates, from the stored row.

    The skill documents travel as the row holds them — the normalised shape
    ``worker_proposals.validate`` returned when the bundle was filed — and the
    endpoint preference is the one the recorded call carried, so the approval's
    record says what the human was shown without storing it anywhere.
    """
    return {
        "name": bundle["name"],
        "scope": bundle["scope"],
        "stage": bundle["stage"],
        "stages": list(bundle["stages"]),
        "prompt_text": bundle["prompt_text"] if prompt_text is None else prompt_text,
        "allowed_tools": list(bundle["allowed_tools"]),
        "max_turns": bundle["max_turns"],
        "timeout": bundle["timeout"],
        "skills": list(bundle["skills"]),
        "endpoint_preference": preference,
    }


def _decided(action: str, *, response, bundle=None, error=None, **fields) -> None:
    """One human decision, for the debug view."""
    debuglog.emit(COMPONENT, "panel.worker_decision", action=action,
                  ok=response.status == 200, bundle=bundle, error=error,
                  **fields)


# --- the reads ------------------------------------------------------------------


def _list_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            bundles = [_listed(connection, _row(row))
                       for row in connection.execute(_LIST).fetchall()]
        debuglog.emit(COMPONENT, "panel.worker_bundles", bundles=len(bundles),
                      pending=sum(1 for item in bundles
                                  if item["state"] == "pending"))
        return Response.json({"bundles": bundles})

    return handle


def _view_handler(deps):
    def handle(request) -> Response:
        bundle_id = request.params["id"]
        with deps.db() as connection:
            row = connection.execute(_ONE, (bundle_id,)).fetchone()
            if row is None:
                return _refusal(f"worker bundle {bundle_id} not found", 404)
            bundle = _row(row)
            call = _recorded_call(connection, bundle)
            history = _history(connection, bundle)
            nearest = _nearest(bundle)
        answer = {
            "bundle": {
                "id": bundle["id"],
                "name": bundle["name"],
                "scope": bundle["scope"],
                "stage": bundle["stage"],
                "stages": bundle["stages"],
                "prompt_text": bundle["prompt_text"],
                "allowed_tools": bundle["allowed_tools"],
                "max_turns": bundle["max_turns"],
                "timeout": bundle["timeout"],
                "skills": bundle["skills"],
                "state": bundle["state"],
                "provenance": _provenance_from(bundle, call),
                "decision": _decision(bundle),
                "approval": bundle["approval"],
            },
            "parts": _parts(bundle, call["preference"]),
            "nearest": _nearest_label(nearest),
            "diff": _diff(nearest, bundle),
            # What already holds this name, and why approval may be
            # refused — by name, in the rule's own words.
            "history": history,
            "refusals": _refusals(bundle, call["preference"]),
        }
        debuglog.emit(COMPONENT, "panel.worker_bundle", bundle=bundle_id,
                      state=bundle["state"], parts=len(answer["parts"]),
                      has_diff=answer["diff"] is not None,
                      deprecated=history["deprecated"],
                      retired=history["retired"],
                      control=history["control"],
                      refusals=len(answer["refusals"]))
        return Response.json(answer)

    return handle


def _provenance_from(bundle: dict, call: dict) -> dict:
    """The provenance block, from the row and the recorded call."""
    return {"filed_by": bundle["created_by"],
            "filed_at": _ts(bundle["created_at"]),
            "session": call["session"],
            "session_title": call["session_title"]}


# --- the human's decisions ------------------------------------------------------


def _approve_handler(deps):
    """Approve a bundle through the one writer, with the human's edit if any."""
    def handle(request) -> Response:
        bundle_id = request.params["id"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        edited = data.get("prompt_text")
        if edited is not None and not isinstance(edited, str):
            return _refusal("`prompt_text` must be the prompt text you approve")
        if isinstance(edited, str) and not edited.strip():
            return _refusal("an edited prompt must be text")
        with deps.db() as connection:
            row = connection.execute(_ONE, (bundle_id,)).fetchone()
            if row is None:
                return _refusal(f"worker bundle {bundle_id} not found", 404)
            bundle = _row(row)
            call = _recorded_call(connection, bundle)
            try:
                written = approve(
                    _bundle_for_approval(bundle, call["preference"],
                                         prompt_text=edited),
                    conn=connection, root=_root(), actor=ACTOR)
                response, error = Response.json({
                    "ok": True,
                    "profile": written["profile"],
                    "prompt": written["prompt"],
                    "skills": written["skills"],
                    "endpoint": written["endpoint"],
                }), None
            except (BundleError, ApprovalError) as refusal_error:
                connection.rollback()
                error = _one_line(refusal_error)
                response = _refusal(error, 409)
            except psycopg.Error as failure:
                connection.rollback()
                error = _message(failure)
                response = _refusal(error, 409)
        _decided("approve", response=response, bundle=bundle_id,
                 name=bundle["name"], edited=edited is not None, error=error)
        return response

    return handle


def _reject_handler(deps):
    """Refuse a bundle with a reason, through its own function."""
    def handle(request) -> Response:
        bundle_id = request.params["id"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return _refusal("a reason is required")
        with deps.db() as connection:
            row = connection.execute(_ONE, (bundle_id,)).fetchone()
            if row is None:
                return _refusal(f"worker bundle {bundle_id} not found", 404)
            bundle = _row(row)
            try:
                connection.execute("SELECT tomsquad_reject_worker(%s, %s, %s)",
                                   (bundle_id, reason.strip(), ACTOR))
                connection.commit()
                response, error = Response.json({"ok": True}), None
            except psycopg.Error as failure:
                connection.rollback()
                error = _message(failure)
                response = _refusal(error, 409)
        _decided("reject", response=response, bundle=bundle_id,
                 name=bundle["name"], error=error)
        return response

    return handle


def _deprecation_handler(deps, *, deprecate: bool):
    """Deprecate or un-deprecate the profile an approved bundle wrote.

    Deprecation is the softer human act: the plans that exist keep working and a
    new one may not name the profile. It is **not** retirement, which is the
    permanent act with its own function and its own row; this handler refuses a
    retired name rather than writing a second record beside it, because a
    retired name offers neither control.

    What this handler does is the route's own part, and the function's is the
    database's: a 400 for a body without a reason, a 404 for an unknown bundle, a
    409 for a bundle that decided nothing (a profile exists only after approval)
    and for the function's own sentence (already deprecated, not deprecated).
    It writes no file and deletes none, and it never moves a Task.
    """
    def handle(request) -> Response:
        bundle_id = request.params["id"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return _refusal("a reason is required")
        reason = reason.strip()
        with deps.db() as connection:
            row = connection.execute(_ONE, (bundle_id,)).fetchone()
            if row is None:
                return _refusal(f"worker bundle {bundle_id} not found", 404)
            bundle = _row(row)
            if bundle["state"] != "approved":
                return _refusal(
                    f"worker bundle {bundle_id} is {bundle['state']}, not"
                    f" approved — only an approved bundle has a profile to"
                    f" deprecate", 409)
            history = _history(connection, bundle)
            if history["retired"]:
                return _refusal(
                    f"worker profile {bundle['name']!r} is retired — retirement"
                    f" and deprecation are two acts, and a retired name offers"
                    f" neither control", 409)

            function = ("tomsquad_deprecate_worker" if deprecate
                        else "tomsquad_undeprecate_worker")
            try:
                connection.execute(f"SELECT {function}(%s, %s, %s)",
                                   (bundle["name"], reason, ACTOR))
                connection.commit()
                error = None
                response = Response.json({
                    "ok": True, "profile": bundle["name"],
                    "deprecated": deprecate, "reason": reason})
            except psycopg.Error as failure:
                connection.rollback()
                error = _message(failure)
                response = _refusal(error, 409)
        _decided("deprecate" if deprecate else "undeprecate", response=response,
                 bundle=bundle_id, name=bundle["name"], error=error)
        return response

    return handle


def register(router, deps) -> None:
    """The Worker proposals view's six routes."""
    router.add("GET", "/api/worker-proposals", _list_handler(deps))
    router.add("GET", "/api/worker-proposals/<int:id>", _view_handler(deps))
    router.add("POST", "/api/worker-proposals/<int:id>/approve",
               _approve_handler(deps))
    router.add("POST", "/api/worker-proposals/<int:id>/reject",
               _reject_handler(deps))
    # Deprecation is the softer act — its own function and its own row,
    # beside retirement and never folded into it.
    router.add("POST", "/api/worker-proposals/<int:id>/deprecate",
               _deprecation_handler(deps, deprecate=True))
    router.add("POST", "/api/worker-proposals/<int:id>/undeprecate",
               _deprecation_handler(deps, deprecate=False))
