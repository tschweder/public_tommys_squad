"""agentctl/worker_registry.py — the Agent Profile registry, projected.

A profile's authority is its file under ``profiles/``; a profile born from a
bundle is one the human approved, and the approval is a row in the queue.
This module reads the two and answers **one record per Worker
profile** — its name, the Stage types it declares, its scope, its prompt's
sha256, its tool set, its status and its origin. It is a **projection**:
it is generated from the files and the queue on every read, it
writes nothing and holds no state, and ``tests/test_worker_registry.py`` proves
it matches what the plan validator accepts, in both directions.

**It decides nothing.** The plan validator is ``stages._validate_plan_profile``
and it is called, never restated: the record's ``stage``
types and its "is this a profile at all" answer are that function's, and a name
that claims two files is refused by name rather than resolved to whichever came
first. Retirement is read through :func:`retired_names`, the one seam
filled from 0045's rows, and deprecation through :func:`deprecated_names`, the
seam over 0046's; each is its own table, its own act and its own history, and
nothing here invents a state, a table or a transition.

``profiles/planner.yaml`` has no record: TPH is not a Worker position and runs
no Stage, so it names none of the fields a record carries.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from . import debuglog, profiles, stages

COMPONENT = "worker.registry"

#: The directory, under the tree a caller hands in, that holds the profiles.
PROFILES_DIR = "profiles"

#: The two states a record may report (a closed pair).
STATUSES = ("active", "retired")

#: Where a profile came from: the approved bundle that wrote it, or a human's hand.
ORIGINS = ("hand-written", "bundle")

#: The Planner's own profile file, which is not a Worker profile.
PLANNER_PROFILE = "planner"


class RegistryError(RuntimeError):
    """A tree the projection refuses to order: one name, two files."""


def retired_names(conn) -> dict[str, str]:
    """The profile names a human retired, with the reason each one carries.

    **The one seam for a retirement**. A retirement is a recorded human
    act: 0045's ``worker_retirements`` holds one insert-only row per act, and the
    newest row for a profile is the state this answers. A row whose ``retired``
    is false is an un-retirement — it restores the name without erasing the row
    that retired it, so the history reads as a sequence — and that name is not
    in the answer.

    The mapping is ``{name: reason}``, the shape ``stages.refused_names`` asks it
    for. A caller treats a name in it as retired and puts the reason on the
    refusal that keeps it off a new plan. It never hides the file: the folder
    stays readable and the record says ``retired``.

    A queue that cannot answer — no connection, a database that predates 0045, a
    role without the SELECT — is **not** a retirement: the file's verdict stands
    rather than a projection failing into a refusal (the same rule
    :func:`_retired` applies to this call).
    """
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT DISTINCT ON (profile) profile, reason, retired"
            " FROM worker_retirements ORDER BY profile, id DESC").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {}
    return {str(profile): str(reason)
            for profile, reason, retired in rows if retired}


def deprecated_names(conn) -> dict[str, str]:
    """The profile names a human deprecated, with the reason each one carries.

    **The one seam for a deprecation**, beside :func:`retired_names`'s
    and deliberately not folded into it: deprecation is the softer act — the
    plans that exist keep working and the new ones may not name it — while
    retirement is the permanent one. Each has its own table (`0046`), its
    own function and its own rows, so a name can be both, and this answer never
    speaks for the other.

    0046's ``worker_deprecations`` holds one insert-only row per act, and the
    newest row for a profile is the state this answers. A row whose
    ``deprecated`` is false is an un-deprecation — it restores the name without
    erasing the row that deprecated it, so the history reads as a sequence — and
    that name is not in the answer.

    The mapping is ``{name: reason}``, the shape ``stages.refused_names`` asks it
    for. A caller treats a name in it as refused for a new plan and puts the
    reason on the refusal. It never hides the file: the folder stays readable and
    the plans already filed keep running.

    A queue that cannot answer — no connection, a database that predates 0046, a
    role without the SELECT — is **not** a deprecation: the file's verdict stands
    rather than a projection failing into a refusal (the rule
    :func:`retired_names` applies to its own call).
    """
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT DISTINCT ON (profile) profile, reason, deprecated"
            " FROM worker_deprecations ORDER BY profile, id DESC").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {}
    return {str(profile): str(reason)
            for profile, reason, deprecated in rows if deprecated}


def _retired(conn) -> dict[str, str]:
    """``retired_names`` as a mapping, tolerating a callable, a mapping or a failure.

    A seam that cannot answer is **not** a retirement: a profile could not be
    shown to be retired, so the file's verdict stands (the same rule
    ``stages._states`` applies to its own seam).
    """
    try:
        found = retired_names(conn) if callable(retired_names) else retired_names
    except Exception:
        return {}
    if not found:
        return {}
    try:
        return {str(name): str(reason) for name, reason in dict(found).items()}
    except (TypeError, ValueError):
        return {}


def _table_exists(conn, table: str) -> bool:
    """Whether this connection can see ``public.<table>`` at all."""
    try:
        row = conn.execute("SELECT to_regclass(%s) IS NOT NULL",
                           (f"public.{table}",)).fetchone()
    except Exception:
        return False
    return bool(row and row[0])


def _bundles(conn) -> dict[str, dict]:
    """Every approved bundle, by the profile name its approval wrote.

    A bundle that is not approved wrote no profile, so it is not an origin. A
    deployment whose database predates the bundles has no such table: it answers no
    bundles rather than failing, because a projection that cannot read the queue
    still projects the files.
    """
    if conn is None or not _table_exists(conn, "worker_proposals"):
        return {}
    try:
        rows = conn.execute(
            "SELECT id, name, decided_by, decided_at FROM worker_proposals"
            " WHERE state = 'approved'").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {}
    found: dict[str, dict] = {}
    for identifier, name, decided_by, decided_at in rows:
        found[str(name)] = {
            "id": int(identifier),
            "name": str(name),
            "decided_by": decided_by,
            "decided_at": (decided_at.isoformat()
                           if hasattr(decided_at, "isoformat") else decided_at),
        }
    return found


def _declared_name(data, stem: str) -> str:
    """The name a file says it is, or its stem when it says nothing."""
    value = data.get("name") if isinstance(data, dict) else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return stem


def _scope_of(data):
    """A profile's scope, as its file states it (``None`` for a built-in)."""
    value = data.get("scope") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _prompt_of(data):
    value = data.get("system_prompt") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _sha256(path: Path):
    """The sha256 of a file's bytes, or ``None`` when it cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _accepted(name: str, declared: list[str], directory: Path, scope) -> bool:
    """Whether the plan validator accepts this profile for every Stage it declares.

    The rule is ``stages._validate_plan_profile``'s: this asks it once per
    declared Stage type, for the project the profile is scoped to, and reads its
    answer. A docs-only profile passes here — a docs Task's Stages are built by
    its own function — even though ``profile_names`` offers only the three
    Stage types a Task plan has.
    """
    project = (scope[len(profiles.SCOPE_PREFIX):]
               if scope and scope.startswith(profiles.SCOPE_PREFIX) else None)
    for stage_type in declared:
        try:
            stages._validate_plan_profile(name, stage_type, "", str(directory),
                                          project, None, str(directory))
        except stages.StagesError:
            return False
    return True


def registry(root=".", *, conn=None) -> list[dict]:
    """One record per Worker profile under ``root``/profiles, in name order.

    ``root`` is the tree whose ``profiles/`` are read — the repository root in
    production, a temporary copy under test — and ``conn`` is the queue the
    approved bundles are read from; ``None`` means "no queue", and every record
    then reads ``hand-written``.

    Nothing is written and nothing is cached: two reads of one tree give the same
    records, and a file added between them is in the second read and nowhere else.
    A file the validator refuses is not a profile and gets no record; it is
    reported instead (``worker.registry.refused``), so the projection cannot
    claim a profile the Planner will not load.
    """
    tree = Path(root)
    directory = tree / PROFILES_DIR
    retired = _retired(conn)
    bundles = _bundles(conn)

    records: list[dict] = []
    refused: list[tuple[Path, str]] = []
    claimed: dict[str, Path] = {}

    for path in sorted(directory.glob("*.yaml")):
        if path.stem == PLANNER_PROFILE:
            continue  # the Planner's own profile: not a Worker position
        name = path.stem
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            refused.append((path, f"profile {name!r} is not readable YAML: {error}"))
            continue
        declared = profiles.stages_of(data)
        if not declared:
            refused.append((path, f"profile {name!r} declares no `stage`"))
            continue

        scope = _scope_of(data)
        if name in retired:
            status = "retired"
        elif not _accepted(name, declared, directory, scope):
            refused.append((path, f"profile {name!r} is not one this plan may name"))
            continue
        else:
            status = "active"

        declared_name = _declared_name(data, name)
        if declared_name in claimed:
            other = claimed[declared_name]
            raise RegistryError(
                f"profile name {declared_name!r} claims two files —"
                f" {other.name} and {path.name} — a name resolves to exactly one"
                f" profile, and the ambiguity is refused rather than ordered")
        claimed[declared_name] = path

        prompt = _prompt_of(data)
        bundle = bundles.get(name)
        records.append({
            "name": name,
            "stage": declared[0],
            "stages": list(declared),
            "scope": scope,
            "prompt": prompt,
            "prompt_sha256": _sha256(tree / prompt) if prompt else None,
            "tools": [str(tool) for tool in (data.get("allowed_tools") or [])
                      if isinstance(tool, str)],
            "status": status,
            "origin": "bundle" if bundle else "hand-written",
            "bundle": bundle,
            "appeared": bundle["decided_at"] if bundle else None,
        })

    for path, problem in refused:
        debuglog.emit(COMPONENT, "worker.registry.refused", name=path.stem,
                      file=path.name, reason=problem)
    debuglog.emit(COMPONENT, "worker.registry.projected",
                  profiles=len(records),
                  active=sum(1 for record in records
                             if record["status"] == "active"),
                  retired=sum(1 for record in records
                              if record["status"] == "retired"),
                  bundle_born=sum(1 for record in records
                                  if record["origin"] == "bundle"),
                  refused=len(refused))
    return records
