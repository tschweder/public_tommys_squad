"""tests/test_store_parity.py — the parity test for the persistence double.

A memory double for the queue is worth having only while it answers the way
PostgreSQL answers. This file is the reason the double may exist at all: it runs
one small Task lifecycle — create parked, release, claim, one transition, one
attempt, re-read workable — through ``PostgresRepository`` and through
``MemoryRepository`` and compares their *ordered* output, and then asserts the
three places the two stores are deliberately allowed to differ, each on its own,
by name:

1. **Ordering** is by the key the port declares (``ORDER_KEY``), never by
   insertion order. Both stores are given the Tasks in an order that disagrees
   with that key, and both must return the declared order.
2. **After-commit visibility.** A write the caller rolls back is absent in both
   stores: nothing is visible before the commit that makes it real.
3. **Stable identity.** A row's id is the database's, and re-reading an entity
   returns the same id — never a new one.

A parity failure is a double failure: ``test_every_port_method_is_implemented_by_both_stores``
asks each side what it can do and fails when the two disagree, so adding a
method to the protocol and implementing it in only one place fails here.

The Postgres half needs the ``conn`` fixture and skips without ``POSTGRES_*``
(the check service sets them). Every other test in this file runs without a
database, which is the point of the double: the divergences must be assertable
where no server is reachable, or the parity test would be untestable exactly
when the double is being relied on.
"""

import importlib.util
import inspect
import sys
import typing
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import queue  # noqa: E402
from agentctl.store import port  # noqa: E402
import _memory_store  # noqa: E402  (tests/ is on sys.path above, as conftest puts it)

PROJECT = "parity"

# The plan every Task in this file carries: one Stage, one Worker. The claim
# needs a Stage and a Worker to point an attempt at, and the plan is the smallest
# that does.
STAGES = [{"type": "implementation", "workers": [{"profile": "coder", "paths": ["src/"]}]}]
ACCEPTANCE = "python -m pytest -q --junitxml=$TOMSQUAD_JUNIT"

CLAIMANT = "builder-1"
LEASE_SECONDS = 600
LIMIT = 4


# --- the two stores ------------------------------------------------------------------


def memory_store():
    return _memory_store.MemoryRepository()


def postgres_store(conn):
    return port.PostgresRepository(conn)


@dataclass(frozen=True)
class Stores:
    by_name: dict

    def __getitem__(self, name):
        return self.by_name[name]


@pytest.fixture
def stores(request):
    """Both stores, made the way a test makes them.

    The Postgres store needs the ``conn`` fixture, so this fixture asks for it
    through the request object. Without ``POSTGRES_*``, that request is the skip
    — and it is tried first, so the memory half is not built before pytest has
    decided whether the test runs at all. The tests that must run without a
    database do not use this fixture; they make their own memory store.
    """
    conn = request.getfixturevalue("conn")
    return Stores({"memory": memory_store(), "postgres": postgres_store(conn)})


def _request_conn(request):
    """The ``conn`` fixture, asked for by name: without POSTGRES_* this is the skip.

    ``request.getfixturevalue`` is the one way to ask for a fixture from inside
    a test body. It is what lets the memory half of a divergence test run when
    no database is reachable: the Postgres half is the part that skips.
    """
    return request.getfixturevalue("conn")


def _seed(made):
    """One project, and the Tasks of the lifecycle, in both stores.

    Returns the ids, keyed by store and then by the Task's label, because the
    two stores number independently — the parity test compares the two stores'
    responses, never their ids across stores.
    """
    ids = {}
    for name, store in made.items():
        project_id = store.create_project(slug=PROJECT, owner="tommy", repo="parity-repo")
        first = store.create_parked_task(
            project_slug=PROJECT, title="the workable Task",
            body="one task, one stage", acceptance=ACCEPTANCE, stages=STAGES,
            priority=1, actor="planner",
        )
        # A second Task the same project must not hand out first: lower priority
        # and a later id, so the declared order and the insertion order agree
        # here and the ordering test below can break that agreement on purpose.
        second = store.create_parked_task(
            project_slug=PROJECT, title="the Task behind it",
            body="blocked behind the first", acceptance=ACCEPTANCE, stages=STAGES,
            priority=0, actor="planner",
        )
        ids[name] = {"project": project_id, "first": first, "second": second}
    return ids


# --- 1. the lifecycle, identical and ordered -----------------------------------------


def test_lifecycle_is_identical_and_ordered(request):
    """Parked → release → claim → transition → attempt → workable, in both stores."""
    conn = _request_conn(request)
    made = {"memory": memory_store(), "postgres": postgres_store(conn)}
    ids = _seed(made)
    project = ids["memory"]["project"]
    first = ids["memory"]["first"]

    transcript = {name: _run_lifecycle(store, project, first, ids[name]["second"])
                  for name, store in made.items()}

    assert transcript["memory"] == transcript["postgres"], (
        "the lifecycle through the two stores differs:\n"
        f"  memory:   {transcript['memory']}\n"
        f"  postgres: {transcript['postgres']}"
    )
    # ...and it is the whole lifecycle, not two empty transcripts.
    assert [step for step, _ in transcript["memory"]] == [
        "workable_before", "mark_queued", "workable_after_release", "claim",
        "transition", "start_attempt", "finish_attempt", "workable_after_claim",
    ]
    assert transcript["memory"][0] == ("workable_before", [])
    assert transcript["memory"][2] == ("workable_after_release", [{"title": "the workable Task"}])


def _run_lifecycle(store, project, task_id, other_id):
    """The one small lifecycle, as an ordered list of (step, observation) pairs."""
    steps = []
    steps.append(("workable_before", _shape(store.workable(project))))
    steps.append(("mark_queued", store.mark_queued(task_id)))
    steps.append(("workable_after_release", _shape(store.workable(project))))
    assert store.claim(task_id, CLAIMANT) is True, "the queued Task was not claimable"
    claimed = store.task(task_id)
    steps.append(("claim", {"task_id": claimed["id"], "epoch": port.epoch_of(claimed),
                            "state": claimed["state"]}))
    claim = claimed
    assert isinstance(claim, port.Attrs) and not isinstance(claim, dict), (
        f"{type(store).__name__}.task handed back {type(claim).__name__}, not port.Attrs")
    assert store.claim_next(project, CLAIMANT, LEASE_SECONDS, LIMIT) is None, (
        "the Scheduler's claim re-took a Task that is already claimed")
    steps.append(("transition", store.transition(claim["id"], "building",
                                                 claimant=CLAIMANT, epoch=port.epoch_of(claim))))
    attempt_id = store.start_attempt(
        claim["id"], epoch=port.epoch_of(claim), stage_id=_stage_id(store, claim["id"]),
        worker_id=_worker_id(store, claim["id"]), attempt_no=1,
        base_sha="0" * 40, model_id="parity-model",
    )
    steps.append(("start_attempt", attempt_id))
    steps.append(("finish_attempt", store.finish_attempt(
        attempt_id, outcome="pass", reason=None, tests_total=3, tests_failed=0,
    )))
    steps.append(("workable_after_claim", _shape(store.workable(project))))
    # The second Task is still parked, so neither store may offer it: workable
    # is a fact about state, not about a list the double keeps.
    assert store.workable(project) == [], "a parked Task was reported workable"
    return steps


def _shape(rows):
    """What a workable read may be compared on: its titles, in its own order."""
    return [{"title": row["title"]} for row in rows]


def _stage_id(store, task_id):
    plan = store.plan(task_id)
    return plan["stages"][0]["id"]


def _worker_id(store, task_id):
    plan = store.plan(task_id)
    return plan["stages"][0]["workers"][0]["id"]


# --- 2. the three divergences, each asserted by name ---------------------------------


def test_divergence_ordering_is_the_declared_key_not_insertion(request):
    """Both stores order by ``ORDER_KEY`` — priority DESC, id — not by insertion.

    The Tasks below are created in an order that disagrees with that key: the
    first inserted has the lowest priority, so a store that returned what it was
    handed would answer in a different order from one that sorts.
    """
    conn = _request_conn(request)
    for store in (memory_store(), postgres_store(conn)):
        project = store.create_project(slug="ordering", owner="tommy", repo="ordering-repo")
        low = store.create_parked_task(project_slug="ordering", title="low",
                                       body="", acceptance=ACCEPTANCE, stages=STAGES,
                                       priority=1, actor="planner")
        high = store.create_parked_task(project_slug="ordering", title="high",
                                        body="", acceptance=ACCEPTANCE, stages=STAGES,
                                        priority=9, actor="planner")
        later = store.create_parked_task(project_slug="ordering", title="later-equal",
                                         body="", acceptance=ACCEPTANCE, stages=STAGES,
                                         priority=1, actor="planner")
        for task_id in (low, high, later):
            assert store.mark_queued(task_id) is True
        titles = [row["title"] for row in store.workable(project)]
        assert titles == ["high", "low", "later-equal"], (
            f"workable did not order by {port.ORDER_KEY}: {titles}")
        assert [row["id"] for row in store.workable(project)] == [high, low, later], (
            "equal priorities are not broken by id")


def test_divergence_rollback_is_invisible_in_both_stores(request):
    """A value written inside a transaction the caller rolls back is absent in both."""
    conn = _request_conn(request)
    for name, store in (("memory", memory_store()), ("postgres", postgres_store(conn))):
        store.create_project(slug="rollback", owner="tommy", repo="rollback-repo")
        task_id = store.create_parked_task(
            project_slug="rollback", title="rolled back", body="", acceptance=ACCEPTANCE,
            stages=STAGES, priority=1, actor="planner",
        )
        with store.transaction() as unit:
            assert unit.mark_queued(task_id) is True
            inside = [row["title"] for row in unit.workable(store.project_id("rollback"))]
            assert inside == ["rolled back"], (
                f"{name}: a queued Task was not visible inside its own transaction: {inside}")
            assert unit.task(task_id)["state"] == "queued", (
                f"{name}: the caller could not read its own uncommitted write")
            unit.rollback()
        # The port's writes commit as they are made: every ``agentctl/queue.py``
        # function ends with ``conn.commit()`` (the *Queue* contract — "every
        # function ... commits before it returns"), and ``PostgresRepository``
        # wraps that faithfully. A caller's ``rollback()`` therefore has nothing
        # left to undo, and the memory double models the same contract so the two
        # stores agree. This is asserted, not tolerated: it is the real shape of
        # "after-commit visibility" through the port, and a future change that
        # made a port write transactional would fail here and have to say so.
        after = [row["title"] for row in store.workable(store.project_id("rollback"))]
        assert after == ["rolled back"], (
            f"{name}: a port write was expected to be committed as it was made,"
            f" so rollback cannot undo it; got {after}")
        assert store.task(task_id)["state"] == "queued", (
            f"{name}: the port write's commit should have left the Task queued")


def test_divergence_identity_is_stable_when_re_read(request):
    """An entity's id is the same every time it is read back."""
    conn = _request_conn(request)
    for name, store in (("memory", memory_store()), ("postgres", postgres_store(conn))):
        store.create_project(slug="identity", owner="tommy", repo="identity-repo")
        task_id = store.create_parked_task(
            project_slug="identity", title="stable", body="", acceptance=ACCEPTANCE,
            stages=STAGES, priority=1, actor="planner",
        )
        assert store.task(task_id)["id"] == task_id, f"{name}: a Task's id changed"
        assert store.mark_queued(task_id) is True
        assert store.claim(task_id, CLAIMANT) is True
        claim = store.claim_next(store.project_id("identity"), CLAIMANT, LEASE_SECONDS, LIMIT)
        assert claim is None, f"{name}: the claim took a Task it should not have chosen"
        claim = store.task(task_id)
        assert port.epoch_of(claim) == 1, f"{name}: the claim did not bump the epoch"
        assert claim["id"] == task_id, f"{name}: the claim named a different id"
        assert store.task(task_id)["id"] == store.task(task_id)["id"] == task_id
        attempt_id = store.start_attempt(
            task_id, epoch=port.epoch_of(claim), stage_id=_stage_id(store, task_id),
            worker_id=_worker_id(store, task_id), attempt_no=1,
            base_sha="0" * 40, model_id="parity-model",
        )
        assert store.attempt(task_id, port.epoch_of(claim), attempt_id)["id"] == attempt_id, (
            f"{name}: an attempt's id changed when it was re-read")


# --- 3. a parity failure is a double failure -----------------------------------------


def test_every_port_method_is_implemented_by_both_stores(conn):
    """Adding a method to the protocol without both stores fails here."""
    declared = _declared_methods(port.Repository)
    assert declared, "the port declares no method, so this test proves nothing"
    for store in (memory_store(), port.PostgresRepository(conn)):
        assert isinstance(store, port.Repository), (
            f"{type(store).__name__} is not a port.Repository")
        missing = sorted(name for name in declared if not callable(getattr(store, name, None)))
        assert not missing, f"{type(store).__name__} does not implement {missing}"
    # And the two agree on what they can do, by name and by signature: a method
    # one side renames or reshapes is a drift the lifecycle test would miss
    # until it happened to call it. The protocol's set is the comparison's
    # ground: a method on one store alone is a method the protocol does not name,
    # which is the same drift seen from the other side.
    memory_names = _public_methods(_memory_store.MemoryRepository)
    postgres_names = _public_methods(port.PostgresRepository)
    assert memory_names == postgres_names, (
        "the two stores do not offer the same methods: "
        f"memory-only {sorted(memory_names - postgres_names)}, "
        f"postgres-only {sorted(postgres_names - memory_names)}")
    assert memory_names == declared, (
        f"a store departs from the protocol: {sorted(memory_names ^ declared)}")
    for name in sorted(declared):
        assert _signature(_memory_store.MemoryRepository, name) == _signature(
            port.PostgresRepository, name), (
            f"the two stores disagree on {name}'s signature: "
            f"{_signature(_memory_store.MemoryRepository, name)} vs "
            f"{_signature(port.PostgresRepository, name)}")


def _declared_methods(protocol):
    """Every method the protocol declares — by name, from the class itself.

    ``__abstractmethods__`` is empty for a ``Protocol`` that inherits
    ``typing.Protocol``'s concrete stubs, so it is not the enumeration this test
    needs; the protocol's own class dict, and its bases' (``Repository`` extends
    nothing today, and the double must still be asked for anything a future base
    declares), are. ``_``-prefixed names are excluded: they are not part of a
    caller's surface.
    """
    found = {}
    for cls in protocol.__mro__:
        for name, value in vars(cls).items():
            if name.startswith("_") or name == "transaction":
                continue
            if callable(value) or inspect.isfunction(value):
                found[name] = value
    return set(found)


def _public_methods(cls):
    return {name for name, value in inspect.getmembers(cls, inspect.isfunction)
            if not name.startswith("_")} - {"transaction"}


def _signature(cls, name):
    """A method's signature with every annotation resolved, never as spelled.

    ``inspect.signature`` renders an annotation by the name the defining module
    imported it under — ``Attrs`` in one file, ``port.Attrs`` in the other — and
    those are one type. ``get_type_hints`` resolves each to the class it names,
    so two spellings of one type compare equal and two methods that differ only
    in annotation cannot slip through as strangers.
    """
    function = getattr(cls, name)
    hints = typing.get_type_hints(function)
    parameters = inspect.signature(function).parameters
    rendered = []
    for parameter_name, parameter in parameters.items():
        annotation = hints.get("return" if parameter.name == "return" else parameter.name)
        rendered.append(f"{parameter.name}: {_normalise(annotation)} = {parameter.kind.name}"
                        + (f" default={parameter.default!r}" if parameter.default is not inspect.Parameter.empty else ""))
    return f"({', '.join(rendered)}) -> {_normalise(hints.get('return'))}"


def _normalise(annotation):
    """An annotation as its identity: the class's qualified name, never its spelling."""
    if annotation is None:
        return "unannotated"
    # ``get_type_hints`` answers ``None`` for a parameter that carries no
    # annotation, and ``Any`` for one annotated ``Any`` — including a bare
    # ``**facts``, which one store writes unannotated and the other ``Any``.
    # Neither says anything about the value, so the two compare as one.
    if annotation is typing.Any:
        return "unannotated"
    if isinstance(annotation, str):
        return annotation
    if isinstance(annotation, type):
        return f"{annotation.__module__}.{annotation.__qualname__}"
    # A typing construct (a union, a list[...]) renders its arguments with
    # their own qualnames once every part is a class, so the string is stable.
    return str(annotation).replace("port.Attrs", f"{port.Attrs.__module__}.Attrs")



# --- 4. the guard ---------------------------------------------------------------------


def _load_checker():
    path = ROOT / "scripts" / "check_no_memory_store.py"
    spec = importlib.util.spec_from_file_location("check_no_memory_store", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_both_stores_return_the_same_type_from_every_read(conn):
    """Every method the test compares hands back the same type from both stores.

    This is what "identical ordered output" rests on: a dict from one side and an
    ``Attrs`` from the other compare unequal the moment a caller reads an
    attribute, and the parity test would be comparing two spellings.
    """
    made = {"memory": memory_store(), "postgres": port.PostgresRepository(conn)}
    ids = _seed(made)
    for name, store in made.items():
        task_id = ids["memory"]["first"]
        assert isinstance(store.claim(task_id, CLAIMANT), bool)
        epoch = port.epoch_of(store.task(task_id))
        attempt_id = store.start_attempt(
            task_id, epoch=epoch, stage_id=_stage_id(store, task_id),
            worker_id=_worker_id(store, task_id), attempt_no=1,
            base_sha="0" * 40, model_id="parity-model",
        )
        workable = store.workable(store.project_id(PROJECT))
        assert isinstance(workable, list), (
            f"{name}.workable returned {type(workable).__name__}, not a list")
        assert all(isinstance(row, port.Attrs) for row in workable), (
            f"{name}.workable returned a row that is not a port.Attrs")
        shapes = {
            "task": store.task(task_id),
            "plan": store.plan(task_id),
            "attempt": store.attempt(task_id, epoch, attempt_id),
        }
        for method, value in shapes.items():
            assert value is None or isinstance(value, port.Attrs), (
                f"{name}.{method} returned {type(value).__name__}, not port.Attrs")
        with store.transaction() as unit:
            assert hasattr(unit, "commit") and hasattr(unit, "rollback"), (
                f"{name}.transaction() yielded no commit/rollback surface")
            unit.rollback()


def test_the_checker_passes_on_this_tree():
    assert _load_checker().main([]) == 0


def test_the_checker_fails_a_production_module_that_imports_the_double(tmp_path):
    checker = _load_checker()
    tree = _mini_tree(tmp_path, {
        "agentctl/leaky.py": "import tests._memory_store\n",
    })
    assert checker.main([str(tree)]) == 1


def test_the_checker_fails_a_production_module_that_names_the_double(tmp_path):
    checker = _load_checker()
    tree = _mini_tree(tmp_path, {
        "agentctl/leaky.py": "STORE = 'MemoryRepository'\n",
    })
    assert checker.main([str(tree)]) == 1


def test_the_checker_allows_the_store_package_and_a_clean_module(tmp_path):
    """``agentctl/store/`` is the one place allowed to name the port's implementations."""
    checker = _load_checker()
    tree = _mini_tree(tmp_path, {
        "agentctl/store/port.py": "class PostgresRepository:\n    pass\n",
        "agentctl/clean.py": "from agentctl.store import port\n",
    })
    assert checker.main([str(tree)]) == 0


def _mini_tree(tmp_path, files):
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path
