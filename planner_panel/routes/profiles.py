"""planner_panel/routes/profiles.py — the Profile editor's routes.

The panel edits Agent Profiles: ``GET /api/profiles``
lists them by name and Stage, ``GET /api/profiles/<name>`` answers one with its
system prompt file's text, and ``PUT /api/profiles/<name>`` writes it back as
``profiles/<name>.yaml``. There is **no DELETE**: a profile is removed by the
human editing the repository, never from a form.

A profile names **no model and no harness** — the Worker model is a
deployment value from ``.env`` — and validation is not this module's own:
``agentctl.profiles.validate`` is the one function the builder's loaders and
this editor share, so the panel can neither accept a profile the builder would
refuse nor refuse one it would accept. A refused body is a 400 naming every
problem, and nothing is written.

The write is atomic and inside ``profiles/`` only (HARD RULES): the bytes go to
a temporary file in the same directory, are flushed, and ``os.replace`` puts it
in place, so a crash leaves the old profile or the new one and never a
half-written file for the next Worker to read. The name is the file's stem and
must match ``^[a-z0-9][a-z0-9-]{0,62}$``, which is what keeps a name from
reaching any path but ``profiles/<name>.yaml``.

Nothing here reads the queue for the *editor*: a profile is a file in
the Manager Repo, and the panel reads and writes exactly that file. **Retirement is
the one exception, and it writes no file.** A retirement is a recorded human act:
``POST /api/profiles/<name>/retire {"reason"}`` and
``POST /api/profiles/<name>/unretire {"reason"}`` call the panel's own database
functions (0045) and record why; the profile and its prompt stay on disk and
readable, and no Task is moved. ``GET /api/profiles/<name>`` answers
``retired`` and the newest ``retirement`` row so the view draws the one control
the state allows — **absent, never disabled**. A missing or
blank reason is a 400, an unknown profile a 404, and a function's own refusal a
409 in its own words.

**A profile and its prompt are a pair, written only on the
human's press.** ``GET /api/profiles/<name>`` gains ``default_changed`` — the
report ``briefing.default_changed`` renders from the bytes this tree resolves —
and ``default_choices``, which says whether there is a baseline to restore and,
when there is not, the reason in the route's own words. ``PUT
/api/profiles/<name>`` gains one optional body key, ``prompt_base``: ``keep``
re-records the sha256 of the bytes the prompt file holds now, and ``restore``
rewrites the prompt from the approved text the queue stores for the profile and
re-records it. A save without the key is the ordinary editor save and writes no
prompt. Restore is offered only where an approved text is the text the profile
recorded: a shipped profile has no second copy in the tree, so it is refused by
name rather than invented.

**The save keeps the keys the editor never sees.** ``GET /api/profiles/<name>``
answers the six required fields, and the editor returns exactly those six — so a
custom profile's ``scope`` and its ``stages`` never travel back. The save
reads the file's own ``scope`` and ``stages`` *before* ``validate`` and carries
the ones a body does not name, as the prompt base is carried below; a body that
names either still wins, and ``validate`` still decides whether the profile may
carry it.

**A profile file is a revisioned block.** ``GET`` answers ``version`` —
the sha256 of the bytes the file holds, read from the file and never invented —
and a save may name it back as ``base_version``. A base the file no longer holds
is a **conflict answered by name** (409, with ``conflict``, the block's name and
the version now in force) and nothing is written, prompt restores included. A
save that names no version is the ordinary editor save exactly as it always was:
the version is additive, so a caller that does not ask for the guard
is served what it always was. The version grants nothing; it only says
which bytes a form was read at.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import psycopg
import yaml

from agentctl import briefing, debuglog, profiles
from agentctl.profiles import ProfileError

from ..app import Response

COMPONENT = "panel"

#: The database actor a retirement is recorded under. The panel has one password
#: and no per-user identity, so the record says
#: which service's surface acted — as a worker bundle's approval and refusal do.
ACTOR = "panel"

# --- the prompt's base, the report, and the human's two choices ----------
#
# A profile records the sha256 of the prompt bytes it was written against
# (``profiles.PROMPT_BASE``), and ``briefing.default_changed`` says what moved.
# The route serves that report and the human's two answers to it — **keep mine**
# re-records the bytes the prompt holds now, **restore** rewrites the prompt from
# the approved text the queue stores — and it writes only on that press.
#
# The choice is not a profile field: it travels in the PUT body beside the
# profile's six fields as :data:`CHOICE`, is read once, and is never written to
# the file (a profile carrying it would be one the loader refuses). It rides the
# editor's own PUT because the press *is* a save of the profile.

#: The two answers to the report, as the body's :data:`CHOICE` spells them.
KEEP = "keep"
RESTORE = "restore"
CHOICES = (KEEP, RESTORE)
CHOICE = "prompt_base"

# --- the version a save names --------------------------------------------
#
# A profile file is a revisioned block: the version is the sha256 of the bytes
# the file holds, served by GET and named back by a save as :data:`BASE`. A save
# whose base is no longer the file's is refused before anything (a prompt
# restore included) is written, and one that names no version is today's save.
BASE = "base_version"
CONFLICT = "conflict"

#: The profile key the report compares against, named once in ``profiles``.
PROMPT_BASE = profiles.PROMPT_BASE

#: The approved Worker bundle's text for one name: the only second copy of a
#: prompt in the tree (``agentctl/migrations/0039_worker_proposals.sql:82``,
#: NOT NULL). ``name`` is UNIQUE, and a decision that is not ``approved`` leaves
#: nothing an approval wrote.
_APPROVED_PROMPT = ("SELECT prompt_text FROM worker_proposals"
                    " WHERE name = %s AND state = 'approved'")

_NO_QUEUE = ("restore is not offered for profile {name!r}: the queue cannot be"
             " asked for the approved text, and none is invented")

#: The newest row for one profile: the state the view draws and the reason it
#: reads. ``retired`` is the bit; a newest row with ``false`` is an
#: un-retirement and reads as not retired while the history keeps both rows.
_NEWEST = ("SELECT reason, actor, retired, at FROM worker_retirements"
           " WHERE profile = %s ORDER BY id DESC LIMIT 1")

# The repository root the panel runs from: ``root/profiles`` is what it edits
# and ``root/prompts`` is what a profile's system_prompt resolves against.
# The deployment mounts both into the panel, ``./profiles`` read-write.
ROOT = profiles.REPO_ROOT


def _root() -> Path:
    """The tree the editor works on — module attribute, so a test can root it."""
    return Path(ROOT)


def _profiles_dir() -> Path:
    return _root() / "profiles"


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, as the frontend tells it from the router's (404 text)."""
    return Response.json({"ok": False, "error": message}, status)


def _conflict(name: str, base, current) -> Response:
    """The route's answer when a save's base is no longer the file's.

    It names the block and carries the version now in force, so the view can
    fetch the block again and rebase while the human's edits stay where they
    are. Nothing is written to reach this answer.
    """
    return Response.json({
        "ok": False,
        "conflict": True,
        "block": name,
        "version": current,
        "error": (f"conflict on profile {name!r}: this save was read at version"
                  f" {base} and the file is now {current or 'absent'} — it"
                  f" changed while the form was open, and nothing was written"),
    }, 409)


def _version(name: str):
    """The sha256 of the bytes a profile file holds, or None when it is gone.

    Read from the file, never invented: the route has no second notion
    of a profile's revision, and the file is the block a form edits.
    """
    try:
        return hashlib.sha256(
            (_profiles_dir() / f"{name}.yaml").read_bytes()).hexdigest()
    except OSError:
        return None


def _message(error) -> str:
    """The database's own refusal message, without psycopg's decoration."""
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    return primary or " ".join(str(error).split()) or error.__class__.__name__


def _retirement(deps, name: str):
    """The newest retirement row for ``name``, or ``None`` when it is not retired.

    ``retired`` from the newest row is the bit the view reads; an un-retirement
    row reads as not retired and the history keeps both. A queue that cannot
    answer — no role, a database that predates 0045 — is **not** a retirement:
    the file's verdict stands, exactly as ``worker_registry._retired`` treats its
    own seam.
    """
    if deps is None or deps.db is None:
        return None
    try:
        with deps.db() as connection:
            row = connection.execute(_NEWEST, (name,)).fetchone()
    except Exception:
        return None
    if row is None or not row[2]:
        return None
    at = row[3]
    return {"reason": row[0], "actor": row[1],
            "at": at.isoformat() if hasattr(at, "isoformat") else at}


def _read(name: str) -> dict:
    """The profile file's validated contents, or a ProfileError."""
    path = _profiles_dir() / f"{name}.yaml"
    if not path.is_file():
        raise ProfileError(f"profile {name!r} does not exist")
    return profiles.load_profile(path, root=_root())


def _stated(name: str) -> dict:
    """The ``scope`` and ``stages`` a profile's file states — the save's carry.

    ``_read`` answers the *validated* profile: the six fields plus the keys
    ``validate`` returns. ``scope`` is one of those, but ``stages`` is not — it
    is a second way to say ``stage`` and stays the file's own key
    (:func:`profiles.stages_of`), so the file's own mapping is the only place
    the list survives. A save that keeps what the file already names reads it
    here, before ``validate``, and answers nothing for a file that is gone,
    unreadable or not a mapping: the body then stands alone, exactly as a new
    profile's does. Neither value is trusted — ``validate`` still decides
    whether the profile may carry it.
    """
    path = _profiles_dir() / f"{name}.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict):
        return {}
    stated = {}
    if data.get("scope") is not None:
        stated["scope"] = data["scope"]
    if isinstance(data.get("stages"), list) and data["stages"]:
        stated["stages"] = data["stages"]
    return stated


def _prompt_text(profile: dict) -> str | None:
    """The system prompt file's content, or None when it cannot be read.

    ``validate`` already proved the path is a file under ``prompts/``; this
    only reads it, and a race that removed it answers None rather than a 500.
    """
    try:
        return (_root() / profile["system_prompt"]).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _prompt_bytes(profile: dict) -> bytes | None:
    """The prompt file's exact bytes, or None when it cannot be read."""
    try:
        return (_root() / profile["system_prompt"]).read_bytes()
    except (KeyError, TypeError, OSError):
        return None


def _write_prompt(relative: str, data: bytes) -> None:
    """Replace a prompt file atomically, inside ``prompts/``.

    The temp file lives in the prompt's own directory, so the replace is within
    one filesystem and is atomic; it is removed if anything before the replace
    fails, and the old bytes are untouched until the replace succeeds. Only the
    human's restore reaches this — no other route writes a prompt.
    """
    path = _root() / relative
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.",
                                         suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _approved_text(deps, name: str, base) -> tuple[str | None, str | None]:
    """``(text, refusal)``: the approved text that is this profile's baseline.

    The only second copy of a prompt in the tree is an approved Worker bundle's
    ``prompt_text`` (0039, NOT NULL). It is a *baseline* only when its bytes are
    the bytes the profile recorded: an approval writes the text its bundle
    carried, and a human's edit at approval writes a text the row does not hold
    — so the recorded hash is the one fact that says whether the row is this
    profile's baseline. A row that is not, or no row at all, is refused by name,
    in this route's own words, and nothing is invented.
    """
    base = str(base).strip().lower() if base is not None else ""
    if not base:
        return None, (f"restore is not offered for profile {name!r}: no baseline"
                      f" is recorded — the profile carries no {PROMPT_BASE}, so"
                      f" there is no baseline to restore")
    if deps is None or deps.db is None:
        return None, _NO_QUEUE.format(name=name)
    try:
        with deps.db() as connection:
            row = connection.execute(_APPROVED_PROMPT, (name,)).fetchone()
    except Exception:
        return None, _NO_QUEUE.format(name=name)
    if row is None or not row[0]:
        return None, (f"restore is not offered for profile {name!r}: no approved"
                      f" Worker proposal holds a baseline text for it — a shipped"
                      f" profile has no second copy in the tree, and none is"
                      f" invented")
    text = row[0]
    if briefing.prompt_digest(text.encode("utf-8")) != base:
        return None, (f"restore is not offered for profile {name!r}: the approved"
                      f" Worker proposal's text is not the text this profile was"
                      f" written against")
    return text, None


def _choices(deps, profile: dict) -> dict:
    """The human's two answers to the report, and the reason one is not offered.

    ``keep`` is whether there are bytes to record (the prompt file is there);
    ``restore`` is whether a baseline text exists that *is* the recorded one
    (:func:`_approved_text`). ``reason`` is the refusal's own sentence when a
    choice is not offered, and ``None`` when both are — the view draws a control
    from a fact, never from a disabled state.
    """
    if _prompt_bytes(profile) is None:
        return {"keep": False, "restore": False,
                "reason": (f"neither choice is offered for profile"
                           f" {profile['name']!r}: the prompt file is gone, so"
                           f" there are no bytes to keep and no file to rewrite")}
    text, refusal = _approved_text(deps, profile["name"], profile.get(PROMPT_BASE))
    return {"keep": True, "restore": text is not None,
            "reason": None if text is not None else refusal}


def _list_handler(deps):
    def handle(request) -> Response:
        directory = _profiles_dir()
        found = []
        for path in sorted(directory.glob("*.yaml")):
            try:
                profile = profiles.load_profile(path, root=_root())
            except ProfileError:
                continue  # a malformed file is not a profile the editor lists
            found.append({"name": profile["name"], "stage": profile["stage"]})
        found.sort(key=lambda item: item["name"])
        debuglog.emit(COMPONENT, "panel.profiles", profiles=len(found))
        return Response.json({"profiles": found})

    return handle


def _view_handler(deps):
    def handle(request) -> Response:
        name = request.params["name"]
        try:
            profile = _read(name)
        except ProfileError as error:
            return _refusal(str(error), 404)
        retirement = _retirement(deps, name)
        return Response.json({
            "profile": {key: profile[key] for key in profiles.REQUIRED},
            "prompt_text": _prompt_text(profile),
            # The bytes this form was read at, so its save can name the
            # base back and a stale one is refused rather than written.
            "version": _version(name),
            # The bit the view draws its one control from, and the row
            # it shows beside it (absent, never disabled).
            "retired": retirement is not None,
            "retirement": retirement,
            # What moved under the profile's recorded base, and the
            # human's two answers — served as facts, so the view draws a control
            # from what is offered and never from a disabled state.
            "default_changed": briefing.default_changed(profile, root=_root()),
            "default_choices": _choices(deps, profile),
        })

    return handle


def _body(request):
    """``(data, refusal)``: the JSON object a PUT carries, or why it is refused."""
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _write(name: str, profile: dict) -> None:
    """Write ``profiles/<name>.yaml`` atomically — temp file, then os.replace.

    The temp file lives in ``profiles/`` itself, so the replace is within one
    filesystem and is atomic; it is removed if anything before the replace
    fails, and the old file is untouched until the replace succeeds.
    """
    directory = _profiles_dir()
    directory.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(profile, sort_keys=False, allow_unicode=True,
                          default_flow_style=False)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.",
                                         suffix=".yaml.tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / f"{name}.yaml")
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _save_handler(deps):
    def handle(request) -> Response:
        name = request.params["name"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        if data.get("name") != name:
            return _refusal(
                f"the body's name {data.get('name')!r} is not the path's {name!r}")
        if not profiles.NAME_RE.match(name or ""):
            return _refusal(
                f"name {name!r} must match {profiles.NAME_RE.pattern}"
                f" — a profile's name is the stem of profiles/<name>.yaml")
        # The version the form was read at, named back by the save. It is
        # not a profile field (a file carrying it is one the loader refuses), so
        # it is read here, before `validate`, exactly as the prompt-base choice is.
        base = data.pop(BASE, None)
        if base is not None and (not isinstance(base, str) or not base):
            return _refusal(
                f"{BASE} must be the version this form was read at — the sha256"
                f" GET /api/profiles/{name} served")
        # The human's answer to the report is not a profile field. It is
        # read here, before `validate` can see it, and it is never written to
        # the file — a profile carrying it is one the loader refuses.
        choice = data.pop(CHOICE, None)
        if choice is not None and choice not in CHOICES:
            return _refusal(
                f"{CHOICE} {choice!r} must be {KEEP!r} or {RESTORE!r} — the two"
                f" choices the default_changed report offers")
        # The keys the file states and the editor never sends. `GET`
        # serves the six required fields alone and `view-profiles.js` returns
        # exactly what it was given, so a custom profile's save arrives with no
        # `scope` at all and `validate` would refuse it by name. The file is read *before*
        # `validate` — the same carry the prompt base gets below — so the
        # validator sees the scope the file has. Only a key the body does not
        # name is filled in, and `validate` still decides whether it is one the
        # profile may carry; a body that names either key wins (the human's).
        for key, value in _stated(name).items():
            if data.get(key) is None:
                data[key] = value
        try:
            profile = profiles.validate(data, root=_root())
        except ProfileError as error:
            return _refusal(str(error))
        # A base the file no longer holds is the conflict, answered
        # before anything is written — a prompt restore included. A save that
        # names no version is the ordinary editor save, exactly as before.
        if base is not None:
            current = _version(name)
            if base != current:
                return _conflict(name, base, current)
        # The file as it is now: an ordinary save keeps a record the human did
        # not touch, and a restore is of the baseline *this* file recorded —
        # never of a base the request happened to carry.
        try:
            existing = _read(name)
        except ProfileError:
            existing = None  # a new profile, or one the loader already refuses
        if PROMPT_BASE not in profile and existing is not None:
            if (profile["system_prompt"] == existing.get("system_prompt")
                    and existing.get(PROMPT_BASE)):
                profile[PROMPT_BASE] = existing[PROMPT_BASE]
        written_prompt = None
        previous_prompt = None
        if choice == KEEP:
            raw = _prompt_bytes(profile)
            if raw is None:
                return _refusal(
                    f"keep is not offered for profile {name!r}: the prompt file"
                    f" cannot be read, so there are no bytes to record", 409)
            profile[PROMPT_BASE] = briefing.prompt_digest(raw)
        elif choice == RESTORE:
            if profile["system_prompt"] != (existing or {}).get("system_prompt"):
                return _refusal(
                    f"restore is not offered for profile {name!r}: this save names"
                    f" {profile['system_prompt']!r} and the profile records a"
                    f" baseline for {(existing or {}).get('system_prompt')!r}", 409)
            text, why = _approved_text(deps, name,
                                       (existing or {}).get(PROMPT_BASE))
            if text is None:
                return _refusal(why, 409)
            previous_prompt = _prompt_bytes(profile)
            raw = text.encode("utf-8")
            _write_prompt(profile["system_prompt"], raw)
            written_prompt = profile["system_prompt"]
            profile[PROMPT_BASE] = briefing.prompt_digest(raw)
        # The validated fields, never the request body: an unknown key that
        # validate somehow let through could not reach the file. `scope`
        # is written back when the validator returned one — a custom profile
        # names its project, and a file saved without it is a file the loader
        # refuses on the next read. `stages` is written back from the
        # list the validator accepted: it is the second way a profile states its
        # Stage types, the editor neither shows nor sends it, and `validate` has
        # already proved the list and that `stage` is its first. The prompt base is
        # written back the same way, and only when the file records one.
        written = {key: profile[key] for key in profiles.REQUIRED}
        if profile.get("scope") is not None:
            written["scope"] = profile["scope"]
        if data.get("stages") is not None:
            written["stages"] = profiles.stages_of(data)
        if profile.get(PROMPT_BASE):
            written[PROMPT_BASE] = profile[PROMPT_BASE]
        try:
            _write(name, written)
        except BaseException:
            if written_prompt is not None:
                # One pair, one write: a profile that failed to save leaves the
                # prompt it was written for, as a worker bundle's approval does.
                try:
                    if previous_prompt is None:
                        (_root() / written_prompt).unlink(missing_ok=True)
                    else:
                        _write_prompt(written_prompt, previous_prompt)
                except OSError:
                    pass  # the failure already being raised is the one to report
            raise
        if choice is None:
            debuglog.emit(COMPONENT, "panel.profile_saved", name=name,
                          stage=profile["stage"])
            return Response.json({"ok": True})
        debuglog.emit(COMPONENT,
                      "panel.profile_default_kept" if choice == KEEP
                      else "panel.profile_default_restored",
                      name=name, stage=profile["stage"], choice=choice,
                      prompt_base=profile.get(PROMPT_BASE),
                      prompt=written_prompt)
        return Response.json({
            "ok": True,
            "choice": choice,
            "prompt_base_sha256": profile.get(PROMPT_BASE),
            # The path written, or None for keep: keep re-records the base of
            # the bytes the file already holds and rewrites no prompt.
            "prompt": written_prompt,
            "default_changed": briefing.default_changed(profile, root=_root()),
        })

    return handle


def _retirement_handler(deps, *, retire: bool):
    """Retire or un-retire one profile, through the panel's own function.

    The function is 0045's and it is the panel's role's alone: a builder
    or Planner connection is refused by the database, not by this module. What
    this handler does is the route's own part — a 400 for a body without a
    reason, a 404 for a profile the folder does not hold, and a 409 carrying the
    function's own sentence for a fact only the queue knows (already retired, not
    retired). It writes no file and deletes none.
    """
    def handle(request) -> Response:
        name = request.params["name"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return _refusal("a reason is required")
        reason = reason.strip()
        try:
            _read(name)
        except ProfileError as error:
            return _refusal(str(error), 404)

        function = ("tomsquad_retire_worker" if retire
                    else "tomsquad_unretire_worker")
        with deps.db() as connection:
            try:
                connection.execute(f"SELECT {function}(%s, %s, %s)",
                                   (name, reason, ACTOR))
                connection.commit()
                error_text = None
                response = Response.json({"ok": True, "profile": name,
                                          "retired": retire, "reason": reason})
            except psycopg.Error as failure:
                connection.rollback()
                error_text = _message(failure)
                response = _refusal(error_text, 409)
        debuglog.emit(COMPONENT,
                      "panel.profile_retired" if retire
                      else "panel.profile_unretired",
                      name=name, retired=retire, error=error_text)
        return response

    return handle


def register(router, deps) -> None:
    """The Profiles tab's five routes. Nothing here registers a DELETE."""
    router.add("GET", "/api/profiles", _list_handler(deps))
    router.add("GET", "/api/profiles/<name>", _view_handler(deps))
    router.add("PUT", "/api/profiles/<name>", _save_handler(deps))
    # Retirement is a record and a refusal, never a deleted file.
    router.add("POST", "/api/profiles/<name>/retire",
               _retirement_handler(deps, retire=True))
    router.add("POST", "/api/profiles/<name>/unretire",
               _retirement_handler(deps, retire=False))
