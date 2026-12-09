"""planner_panel/routes/endpoints.py — the Settings tab's routes.

The Settings tab is the human's surface for Endpoint Settings: one place
listing every Agent Profile and the Planner with the endpoint that serves each,
a form per entry — provider, base URL, model, key variable, temperature and
reasoning level — and a form for the custom providers. The frontend already
exists (``planner_panel/public/view-endpoints.js`` and its ``api.js``
functions); this module is the server half, in exactly the shapes of
*Panel views*:

- ``GET /api/endpoints`` — every profile from ``profiles/*.yaml`` plus the
  Planner, each with its Endpoint Settings (``null`` when it has none) and the
  endpoint actually in force, the catalog and custom providers with their
  source, ``LEVELS`` and the key *names* the builder published on its heartbeat;
- ``PUT /api/endpoints/<profile>`` — validate, probe, and **only then** write
  ``profiles/endpoints/<profile>.yaml``: a failed probe is a 422 and a timed-out
  one a 503, and neither writes a byte;
- ``POST /api/endpoints/<profile>/reset`` — remove the settings file, so the
  next request uses the deployment default again;
- ``PUT /api/providers/<name>`` — one custom provider, validated against the
  committed catalog and merged into ``profiles/endpoints/providers.yaml``.

There is no restart route: the Planner's endpoint takes effect on its next
request, so there is nothing to restart.

**The Planner's endpoint is a profile setting, like a Worker's**. A save writes ``profiles/endpoints/planner.yaml`` and nothing
else: TPH — the Planner's runtime — resolves it before every request through
the one :class:`agentctl.endpoints.Resolver`, so the answer says it applies to
**the Planner's next request**, and there is no layer to render and no restart
to ask for. A reset removes only the settings file, so
the deployment's ``PLANNER_*`` pair serves the next request.
The Planner's temperature is accepted: TPH's client is the Worker client, which
has the field.

**The probe is the builder's**. The panel never holds a provider key and
never calls the builder: ``planner_panel.probes`` inserts a
queue row and waits for the verdict the builder writes back, and this module
acts on that verdict alone. Nothing is written before it says ``passed``.

**The write is atomic and inside ``profiles/endpoints/`` only** (HARD RULES).
The bytes go to a temporary file in the same directory and ``os.replace`` puts
it in place, so a crash leaves the old file or the new one and never a
half-written settings file for the resolver to read. A profile's own file,
``prompts/`` and ``config/`` are never touched, and a name that could reach a
path outside the directory is refused before a path is built.

**A save names the version its form was read at.** Each entry's read
answer already carries ``effective.version`` — the sha256 of the settings'
canonical form, computed from the file. A save may name it back as
``base_version``; a base the file no longer holds is a **conflict answered by
name** (409, carrying the block's name and the version now in force) and
nothing is written — not even the probe runs, so a stale tab asks the builder
nothing. A save that names no version is today's save exactly: the guard is
additive, and a client that does not ask for it is served what it always was.
The panel holds no second notion of a revision: the version is the file's
(``_current_version``), never invented here.

**No key value is ever accepted.** A body is refused when ``api_key_env`` is
anything but a variable's name, and the refusal names the field, never the
value: a key is only ever *named*. Every message this
module answers is redacted first, and ``endpoints.validate_endpoint`` and
``endpoints.validate_provider`` are the *same* validations the builder's
resolver runs, so the panel can neither write a file the builder would refuse
nor refuse one it would accept.

The panel holds no deployment values: ``providers.env`` and the deployment's
own base URL and model reach the builder and ``tph`` only. So a
profile with no Endpoint Settings is reported as served by the deployment —
its provider, and nothing this process cannot know — rather than invented.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import yaml

from agentctl import debuglog, endpoints, profiles
from agentctl.endpoints import EndpointError
from agentctl.profiles import ProfileError

from .. import probes
from ..app import Response

COMPONENT = "panel"

# The repository root the panel runs from: ``root/profiles/endpoints`` is what
# it writes and ``root/config/providers.yaml`` is the committed catalog it
# validates against. The deployment mounts ``./profiles`` read-write and ``./config``
# read-only.
ROOT = profiles.REPO_ROOT

# The human's action is the panel's, and its role is how it is made.
ACTOR = "panel"

# The Planner's reserved name: its settings live beside the profiles'
# and no Agent Profile may take the name.
PLANNER = "planner"

# What a save's answer says about when the change takes effect. One
# wording for both rows: the Planner's endpoint is resolved before every request
# exactly as a Worker's is, so neither needs a restart.
APPLIES_NOW = "next_request"
APPLIES_PLANNER = "planner"
NOTE_WORKER = ("saved: the builder's resolver reads it before every model"
               " request, so it applies to the next request")
NOTE_PLANNER = ("saved: TPH resolves the Planner's endpoint before every model"
                " request, so it applies to the Planner's next request")

# What a save is refused with when ``api_key_env`` is a value rather than a name.
KEY_REFUSAL = (
    "api_key_env must be the name of the variable that holds the key — a name"
    " matching ^[A-Z][A-Z0-9_]*_API_KEY$ — never the key itself")

# --- the version a save names --------------------------------------------
#
# Endpoint Settings carry a version — the sha256 of their canonical form
# (``agentctl/endpoints.py``) — that the read route serves in ``effective`` and
# the save route now takes back. A save names the version its form was read at
# as :data:`BASE`; a base the file no longer holds is the conflict, answered
# before the probe and before any write. A save that names no version is
# today's save: additive, so a caller that does not ask for the guard is served
# exactly what it always was.
BASE = "base_version"
CONFLICT = "conflict"

# The custom providers file, inside the one directory this module writes.
CUSTOM_PROVIDERS = endpoints.CUSTOM_PROVIDERS_FILE


def _root() -> Path:
    """The tree the routes work on — module attribute, so a test can root it."""
    return Path(ROOT)


def _profiles_dir() -> Path:
    return _root() / "profiles"


def _endpoints_dir() -> Path:
    return _root().joinpath(*endpoints.ENDPOINTS_DIR)


def _catalog_path() -> Path:
    return _root() / "config" / "providers.yaml"


def _settings_path(name: str) -> Path:
    return _endpoints_dir() / f"{name}.yaml"


def _custom_path() -> Path:
    return _endpoints_dir() / CUSTOM_PROVIDERS


def _one_line(error) -> str:
    message = " ".join(str(error).split())
    return message or error.__class__.__name__


def _redact(text) -> str:
    """``text`` with every configured secret value removed.

    A validation message names the field at fault and, for most fields, echoes
    its value; the value of a key variable never reaches a caller.
    """
    try:
        return debuglog._redact(str(text))
    except Exception:
        return str(text)


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, as the frontend tells it from the router's."""
    return Response.json({"ok": False, "error": _redact(message)}, status)


def _conflict(name: str, base, current) -> Response:
    """The answer when a save's base is no longer the settings file's.

    It names the block and carries the version now in force, so the view can
    fetch the block again and rebase while the human's edits stay where they
    are. Reaching it writes nothing and asks the builder nothing.
    """
    return Response.json({
        "ok": False,
        "conflict": True,
        "block": name,
        "version": current,
        "error": _redact(
            f"conflict on the Endpoint Settings for {name!r}: this save was read"
            f" at version {base} and the file is now {current or 'absent'} — it"
            f" changed while the form was open, and nothing was written"),
    }, 409)


# --- the providers --------------------------------------------------------------


def _catalog_and_custom() -> tuple[dict, dict]:
    """``(catalog, custom)`` — the committed providers and the human's own.

    A custom file that cannot be read is not a reason to blank the tab: the
    catalog alone is answered and the failure is an event. The
    panel never writes such a file — ``validate_provider`` runs first.
    """
    catalog = endpoints.load_catalog(_catalog_path())
    try:
        custom = endpoints.load_custom(_root(), catalog=catalog)
    except (EndpointError, OSError) as error:
        debuglog.emit(COMPONENT, "panel.endpoints_custom_invalid",
                      error=_one_line(error))
        custom = {}
    return catalog, custom


def _provider_rows(catalog: dict, custom: dict) -> list[dict]:
    """Every provider in the contract's shape: its name, its source, its keys."""
    rows = []
    for source, entries in (("catalog", catalog), ("custom", custom)):
        for name, provider in entries.items():
            row = {"name": name, "source": source}
            row.update({key: getattr(provider, key)
                        for key in (*endpoints.PROVIDER_KEYS,
                                    *endpoints.OPTIONAL_PROVIDER_KEYS)})
            rows.append(row)
    return rows


def _custom_entries():
    """``(the file's raw mapping, refusal)``: what a provider save merges into.

    The whole mapping is kept, so saving one provider removes none: a provider a
    settings file names may be changed but never dropped by another save.
    """
    path = _custom_path()
    if not path.is_file():
        return {}, None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        return None, _refusal(f"{CUSTOM_PROVIDERS} cannot be read: {error}", 409)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, _refusal(f"{CUSTOM_PROVIDERS} is a mapping of name to provider",
                              409)
    return data, None


# --- one profile's settings -----------------------------------------------------


def _read_settings(name: str, providers: dict):
    """``(the file's keys or None, the validated endpoint or None)``.

    The keys are what the tab's form edits. The endpoint is the same immutable
    snapshot the builder's resolver builds; a file that does not validate
    has none, and the resolver keeps the last good snapshot for it.
    """
    path = _settings_path(name)
    if not path.is_file():
        return None, None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    try:
        return data, endpoints.validate_endpoint(name, data, providers=providers)
    except EndpointError:
        return data, None


def _effective(endpoint, catalog=None) -> dict:
    """The endpoint in force, in the contract's shape, and where it comes from.

    Without settings the deployment default serves; this process holds none of
    its values (they are given to the builder and to ``tph`` only), so it
    names the source and the provider and nothing it cannot know. Beside them is
    the declared egress: ``locality`` is ``local``, ``remote`` or ``None``
    (undeclared, which the builder refuses), ``off_host`` is the same fact as a
    yes/no/unknown a surface can render, and ``locality_source`` says whether a
    remote is the committed catalog's third party or a human's declaration.
    The displayed address is the route's redacted one: a
    URL's userinfo is a credential and is never shown.
    """
    if endpoint is None:
        return {"provider": endpoints.DEPLOYMENT, "model": None,
                "base_url": None, "version": None, "source": "deployment",
                "locality": None, "off_host": None, "locality_source": None}
    locality = endpoint.locality
    address = endpoint.base_url or endpoint.provider.base_url
    return {"provider": endpoint.provider.name,
            "model": endpoint.model or None,
            "base_url": _redact(address) if address else None,
            "version": endpoint.version, "source": "settings",
            "locality": locality,
            "off_host": (True if locality == endpoints.LOCALITY_REMOTE
                         else False if locality == endpoints.LOCALITY_LOCAL
                         else None),
            "locality_source": (
                "catalog" if catalog and endpoint.provider.name in catalog
                else "declared" if locality is not None else None)}


def _current_version(name: str, providers: dict):
    """The version of the settings file in force, or None when there is none."""
    try:
        current = endpoints.load_endpoint(_root(), name, providers=providers)
    except (EndpointError, OSError):
        return None
    return None if current is None else current.version


def _atomic_write(path: Path, text: str, *, mode: int | None = None) -> None:
    """Write ``path`` atomically: a temp file beside it, then ``os.replace``.

    The temp file lives in the same directory, so the replace is within one
    filesystem and is atomic; it is removed if anything before the replace
    fails, and the old file is untouched until the replace succeeds.

    ``mode`` is applied to the temp file before it is put in place. ``mkstemp``
    creates it ``0600``, which is right for a file only this process reads — but
    the Planner's settings file is read by a service that runs as its own uid on
    a read-only mount, so that one file is written world-readable.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.",
                                         suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _yaml(data) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True,
                          default_flow_style=False)


# --- the request helpers --------------------------------------------------------


def _body(request):
    """``(data, refusal)``: the JSON object a PUT carries, or why it is refused."""
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _name_refusal(name: str):
    """A name that could not be a profile's — so it never becomes a path."""
    if not profiles.NAME_RE.match(name or ""):
        return _refusal(
            f"name {name!r} must match {profiles.NAME_RE.pattern}"
            f" — a profile's name is the stem of profiles/<name>.yaml")
    return None


def _profile_exists(name: str) -> bool:
    """A profile is its file; the Planner is reserved."""
    return name == PLANNER or (_profiles_dir() / f"{name}.yaml").is_file()


def _key_value_refusal(data: dict):
    """Refuse a body whose ``api_key_env`` is a value: a key is never accepted.

    ``validate_endpoint`` and ``validate_provider`` refuse it too, and their
    message echoes the value — so this runs first and names the field alone.
    """
    value = data.get("api_key_env")
    if isinstance(value, str) and value and not endpoints.KEY_ENV_RE.match(value):
        return _refusal(KEY_REFUSAL)
    return None


# --- GET /api/endpoints ---------------------------------------------------------


def _list_handler(deps):
    def handle(request) -> Response:
        catalog, custom = _catalog_and_custom()
        providers = {**catalog, **custom}

        listed = []
        for path in sorted(_profiles_dir().glob("*.yaml")):
            try:
                profile = profiles.load_profile(path, root=_root())
            except ProfileError:
                continue  # a malformed file is not a profile the tab lists
            data, endpoint = _read_settings(profile["name"], providers)
            listed.append({"name": profile["name"], "stage": profile["stage"],
                           "settings": data,
                           "effective": _effective(endpoint, catalog)})
        listed.sort(key=lambda entry: entry["name"])

        planner_data, planner_endpoint = _read_settings(PLANNER, providers)

        names: list[str] = []
        if deps.db is not None:
            with deps.db() as connection:
                names = probes.key_names(connection)

        debuglog.emit(COMPONENT, "panel.endpoints", profiles=len(listed),
                      providers=len(providers), key_names=len(names))
        return Response.json({
            "profiles": listed,
            "planner": {
                "settings": planner_data,
                "effective": _effective(planner_endpoint, catalog),
                # The Planner's runtime is TPH, which sends through the
                # Worker model client — so it has the field, and the tab may
                # offer it.
                "temperature_supported": True,
            },
            "providers": _provider_rows(catalog, custom),
            "levels": list(endpoints.LEVELS),
            "key_names": names,
        })

    return handle


# --- PUT /api/endpoints/<profile> -----------------------------------------------


def _save_handler(deps):
    def handle(request) -> Response:
        name = request.params["profile"]
        refusal = _name_refusal(name)
        if refusal is not None:
            return refusal
        if not _profile_exists(name):
            return _refusal(f"profile {name!r} does not exist", 404)
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        refusal = _key_value_refusal(data)
        if refusal is not None:
            return refusal
        # The version the form was read at, named back by the save. It is
        # read before `validate`, which refuses every key an Endpoint Settings
        # file may not carry, and it is never part of the file written.
        base = data.pop(BASE, None)
        if base is not None and (not isinstance(base, str) or not base):
            return _refusal(
                f"{BASE} must be the version this form was read at — the sha256"
                f" the read route served for {name!r}")

        catalog, custom = _catalog_and_custom()
        providers = {**catalog, **custom}
        try:
            endpoint = endpoints.validate_endpoint(name, data, providers=providers)
        except EndpointError as error:
            return _refusal(str(error))
        # A base the file no longer holds is the conflict, answered
        # before the probe and before any write — a stale tab asks the builder
        # nothing and cannot overwrite what arrived while it was open.
        if base is not None:
            current = _current_version(name, providers)
            if base != current:
                return _conflict(name, base, current)

        # Exactly the settings about to be saved, so what the builder probes is
        # what the resolver will read back.
        settings = {key: data[key] for key in endpoints.ENDPOINT_KEYS if key in data}
        old_version = _current_version(name, providers)

        if data.get("provider") == endpoints.DEPLOYMENT:
            # A deployment-provider declaration changes no
            # address, model or key — those are the deployment's own and are
            # exactly what the panel does not hold. There is nothing to probe,
            # so the declaration is written without one; the builder's resolver
            # merges it with WORKER_* / PLANNER_* and checks consent before the
            # next request.
            _atomic_write(_settings_path(name), _yaml(settings))
            debuglog.emit(COMPONENT, "panel.endpoint_saved", profile=name,
                          old_version=old_version, new_version=endpoint.version)
            return Response.json({
                "ok": True, "version": endpoint.version, "probe": None,
                "applies": APPLIES_PLANNER if name == PLANNER else APPLIES_NOW,
                "note": NOTE_PLANNER if name == PLANNER else NOTE_WORKER,
            })

        # The panel asks through the queue and the builder answers.
        # Nothing below this line runs until it says ``passed``.
        with deps.db() as connection:
            probe = probes.request_probe(connection, name, settings, ACTOR)

        state = probe.get("state")
        if state != "passed":
            status = 503 if state == "timeout" else 422
            return Response.json(
                {"ok": False,
                 "error": _redact(probe.get("detail") or f"the probe {state}"),
                 "probe": probe}, status)

        # The settings file is the whole save. Its reader is the one
        # resolver, asked before every request — by the builder for a Worker and
        # by TPH for the Planner — so there is no second file to keep in step
        # and nothing to restart.
        _atomic_write(_settings_path(name), _yaml(settings))
        debuglog.emit(COMPONENT, "panel.endpoint_saved", profile=name,
                      old_version=old_version, new_version=endpoint.version)
        return Response.json({
            "ok": True, "version": endpoint.version, "probe": probe,
            "applies": APPLIES_PLANNER if name == PLANNER else APPLIES_NOW,
            "note": NOTE_PLANNER if name == PLANNER else NOTE_WORKER,
        })

    return handle


# --- POST /api/endpoints/<profile>/reset ----------------------------------------


def _reset_handler(deps):
    def handle(request) -> Response:
        name = request.params["profile"]
        refusal = _name_refusal(name)
        if refusal is not None:
            return refusal
        removed = False
        try:
            _settings_path(name).unlink()
            removed = True
        except FileNotFoundError:
            pass  # a missing settings file is fine: the default already serves
        # The settings file is the whole save, so with it gone the
        # deployment's own pair serves — PLANNER_* for the Planner, WORKER_* for
        # a Worker — from the next request.
        debuglog.emit(COMPONENT, "panel.endpoint_reset", profile=name,
                      removed=removed)
        return Response.json({
            "ok": True,
            "applies": APPLIES_PLANNER if name == PLANNER else APPLIES_NOW,
            "note": (NOTE_PLANNER if name == PLANNER else NOTE_WORKER)
                    .replace("saved:", "reset:"),
        })

    return handle


# --- PUT /api/providers/<name> --------------------------------------------------

def _provider_handler(deps):
    def handle(request) -> Response:
        name = request.params["name"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        refusal = _key_value_refusal(data)
        if refusal is not None:
            return refusal

        catalog, _custom = _catalog_and_custom()
        try:
            provider = endpoints.validate_provider(name, data, catalog=catalog)
        except EndpointError as error:
            return _refusal(str(error))

        entries, refusal = _custom_entries()
        if refusal is not None:
            return refusal
        # Merged, never replaced: a provider a settings file names may be
        # changed by this route and is never removed by it.
        entries[provider.name] = {key: getattr(provider, key)
                                  for key in (*endpoints.PROVIDER_KEYS,
                                              *endpoints.OPTIONAL_PROVIDER_KEYS)}
        _atomic_write(_custom_path(), _yaml(entries))
        debuglog.emit(COMPONENT, "panel.provider_saved", provider=provider.name,
                      source="custom")
        return Response.json({"ok": True})

    return handle


def register(router, deps) -> None:
    """The Settings tab's routes. Every mutating one needs the session
    and the custom header, which the router enforces."""
    router.add("GET", "/api/endpoints", _list_handler(deps))
    router.add("PUT", "/api/endpoints/<profile>", _save_handler(deps))
    router.add("POST", "/api/endpoints/<profile>/reset", _reset_handler(deps))
    router.add("PUT", "/api/providers/<name>", _provider_handler(deps))
