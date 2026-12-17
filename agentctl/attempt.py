"""agentctl/attempt.py — the one Attempt seam.

Live execution (``agentctl/carry.py``) and Replay (``agentctl/replay.py``) need
exactly the same mechanics for one Worker position: export the starting commit,
render the Task Briefing, seal the Worker in a Sandbox, run the agent loop,
collect what came back, import it as hostile data and apply the caller's gate
policy. Written twice they drift, and theirs had already drifted — the replay
path omitted the candidate's pinned Skills while live execution injected them
— so the mechanics live here once.

The interface is small, and it is data in, facts out:

- :class:`AttemptRequest` — the starting revision, the profile, the resolved
  configuration, the Worker position, the briefing inputs, the Skills, the
  frozen and protected paths, the repository map, the cancellation, the
  deadline, the gate policy, the image, the labels and the correlation key. It
  is **frozen**: a caller builds it and nothing may change it under a running
  attempt.
- :func:`run_attempt` — the mechanics, in the order above, and
  :class:`AttemptResult`, the Scheduler's own measured facts.
- :class:`AttemptHooks` — the caller's side of the seam: the Checkout it exports
  from and imports into, the model client, the per-request endpoint,
  the briefing renderer, the facts it adds to the tree before the Worker
  sees it and the output it reads back, and the deadline watchdog. The
  module knows nothing about the queue: ``hooks`` is how a caller
  lends what only it has and observes what came back.

It claims nothing, transitions nothing, pushes nothing and opens no pull
request: a queue write, a push or a pull-request call is the caller's, made from
a fact this module measured. It defines no engine of its
own — ``carry()``/``run_stage()``/``execute_task()`` stay in
``agentctl/carry.py`` and ``run_worker()`` stays in ``agentctl/agent/loop.py``
(``scripts/check_no_second_engine.py``).

Two of the request's fields are behaviour repaired earlier, and both
are read here at the boundary rather than trusted to the caller's memory:

- ``cancellation`` is the Task Execution's lost-lease signal, read at the
  **dispatch** of the Worker and at the **gate** that would judge it. An
  execution that lost its lease asks no model and is never judged; what raising
  it means — abandoning the Task, refusing a replay — stays the caller's.
- ``skills`` is the exact approved Skill text the caller resolved, and
  it reaches the Worker through the one ``worker_briefing`` seam. The module
  never reads the skills volume and never substitutes today's active version.
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import briefing, debuglog, gates
from .agent.loop import run_worker
from .sandbox import Sandbox, SandboxError

COMPONENT = "scheduler.attempt"

#: The verdict of an attempt the caller's gate policy accepted.
PASS = "pass"

#: The loop's own word for a Worker that finished (``agentctl/agent/loop.py``).
DONE = "done"
#: The loop's word for a Worker stopped past its deadline.
DEADLINE = "deadline"

#: The two boundaries this module reads the request's cancellation at:
#: the dispatch of the Worker, and the gate that would judge it. The
#: pause boundary belongs to the caller, which is the only thing that knows
#: whether the human paused the project.
DISPATCH, GATE = "dispatch", "gate"

#: One Worker attempt's own container. The name is cosmetic — a
#: sweep reads the labels — but it is the name every Worker Sandbox carries,
#: and the workflow suite recognises it by that prefix.
SANDBOX_PREFIX = "tsq-worker-"

#: The prefix of the attempt's own temporary export.
WORK_PREFIX = "tsq-attempt-"


@dataclass(frozen=True)
class AttemptRequest:
    """One Worker attempt, as its caller states it.

    Every field is data the caller already holds: ``start_sha`` is the revision
    every attempt of this position starts from; ``profile`` is the
    Agent Profile and ``endpoint`` the Endpoint Settings resolved for it when the
    attempt starts; ``worker`` and ``stage_type`` are the
    position; ``briefing_inputs`` carries the Task facts the briefing renders
    from — ``task``, ``plan``, ``stage``, ``worker``, and the optional
    ``failure``, ``failure_stat`` and ``architecture``; ``gate_policy`` is the
    caller's own way of judging the attempt; ``image``, ``labels`` and
    ``correlation`` are what the Sandbox is created with and what its events
    carry.

    It is frozen, and it stays frozen: a hook may observe an attempt, and no
    caller may change the request under one that is already running.
    """

    start_sha: str
    profile: dict
    endpoint: object | None
    worker: dict
    stage_type: str
    briefing_inputs: Mapping
    skills: tuple = ()
    frozen: tuple = ()
    protected: tuple = ()
    repomap: str | None = None
    cancellation: Callable | None = None
    deadline_s: float = 300.0
    gate_policy: Callable | None = None
    image: str = ""
    labels: Mapping = field(default_factory=dict)
    correlation: Mapping = field(default_factory=dict)
    # The project's own Sandbox limits, or None for the contract's
    # defaults. They size the container; ``create_argv`` writes the same seal.
    limits: object | None = None


@dataclass(frozen=True)
class AttemptHooks:
    """The caller's own side of the seam — what it lends, and what it reads back.

    ``checkout`` is the caller's own Checkout: the tree a
    commit is exported from and a Worker's output imported into. ``client`` is
    the model client serving this profile's endpoint; ``endpoint_for`` is the
    per-request re-resolution, or ``None``.

    ``prepare`` sees the exported tree before the Worker does — the report
    Stage's own ``.tomsquad/facts.md`` is written there — and ``output``
    sees the Worker's exported tree before it is imported, which is where its
    note is read. ``brief`` renders the briefing for a caller whose
    Worker is not a code Worker (the docs briefing); without it the
    request's own inputs are rendered by :func:`render_briefing`. ``watchdog``
    is the deadline watchdog, armed for exactly the Sandbox's life.
    """

    checkout: object
    client: object
    endpoint_for: Callable | None = None
    # ``{model: prompt tokens}`` — the thresholds the deployment's prices name,
    # so the loop counts the requests over one apart (``cost.tiers``).
    tiers: dict | None = None
    prepare: Callable | None = None
    brief: Callable | None = None
    output: Callable | None = None
    watchdog: object | None = None


@dataclass(frozen=True)
class AttemptView:
    """The Scheduler's own facts about an attempt, as the gate policy sees them.

    The policy is the caller's, so it is handed the facts and not a module: the
    Checkout it judges in, the revision the Worker started from, the position,
    the Scheduler's own change list, the image and labels a gate Sandbox is
    created with, the correlation key, and the loop's own stop reason.
    """

    checkout: object
    start_sha: str
    stage_type: str
    worker: dict
    changed_paths: tuple
    image: str
    labels: Mapping
    correlation: Mapping
    stop_reason: str


@dataclass(frozen=True)
class AttemptGate:
    """What a caller's gate policy decided, as data.

    ``verdict`` is the gate's own word — :data:`PASS` when the policy accepted
    the attempt, otherwise the gate that refused it, which is the same word the
    gate's ``StageFailure`` carries (``paths``, ``frozen``, ``parse``, ``red``,
    ``green``, ``report``, ``protected``, ``docs``). ``detail`` is why, and it
    is what the attempt's ``attempt.finish`` event records.
    ``exit_code`` and ``junit`` are the Acceptance Command's own result, or
    ``None`` when no Acceptance Command ran for this attempt.
    """

    verdict: str = PASS
    detail: str = ""
    exit_code: int | None = None
    junit: object | None = None


@dataclass(frozen=True)
class AttemptResult:
    """The Scheduler's measured facts about one attempt.

    ``turns``, ``tokens_in``, ``tokens_out``, ``usage`` and ``models`` are the
    loop's own counts; ``stop_reason`` is why it stopped;
    ``exit_code`` and ``junit`` are the Acceptance Command's result;
    ``changed_paths`` is the Scheduler's own change list, computed in its own
    checkout against the commit the Worker started from (never anything a model
    said about its own work); and ``verdict`` is the gate policy's
    word. ``missing_programs`` are the programs the Worker's commands asked
    its Sandbox for and did not find, as the Sandbox's shell named them. What
    any of it *means* — a retry, a state, a draft, a suggestion — is the
    caller's decision and never this module's.
    """

    turns: int
    tokens_in: int
    tokens_out: int
    stop_reason: str
    usage: dict
    models: tuple
    exit_code: int | None
    junit: object | None
    changed_paths: tuple
    verdict: str
    # What a stalled Worker repeated — the loop's stall kind — and "" for every
    # other stop. The stop reason beside it stays ``stalled``.
    stall_kind: str = ""
    missing_programs: tuple = ()


class AttemptCancelled(Exception):
    """The caller's cancellation tripped at one of the seam's boundaries."""


def stop_gate(stop_reason: str) -> str:
    """The gate a Worker's own stop is recorded under.

    A stall is a model failure the loop detected itself, and its
    gate is named ``stalled`` so the suggestion detector sees it; every other
    stop that is not ``done`` — ``max_turns``, ``deadline`` — is the model
    budget running out. The gate is a label only: every stop here is a model
    failure, whatever it is called.
    """
    return "stalled" if stop_reason == "stalled" else "budget"


def stop_detail(stop_reason: str, stall_kind: str = "") -> str:
    """The detail a Worker's own stop is recorded with, beside its gate.

    The stop reason itself — so every reader of ``stalled``, ``max_turns`` and
    ``deadline`` reads what it always read before a space — and a stall's kind
    after it in brackets: ``stalled (re-read)``, so an attempt's reason reads
    ``stalled: stalled (re-read)``.
    """
    if stop_reason == "stalled" and stall_kind:
        return f"{stop_reason} ({stall_kind})"
    return stop_reason


def lost_lease_cancellation(signal, task, epoch) -> Callable[[str], None]:
    """A lost-lease registry as the request's ``cancellation``.

    ``signal`` is the registry the heartbeat thread sets — an object answering
    ``lost(task, epoch)``, as ``carry.LostLease`` does. The live path passes its
    own callable instead, because it also emits ``scheduler.lease_lost`` and
    abandons the Task; this is the adapter a caller with no lease of its own
    uses, so that both paths are cancelled by the same rule rather than by two.
    """
    def check(boundary: str) -> None:
        if signal is not None and signal.lost(task, epoch):
            raise AttemptCancelled(f"lost lease at the {boundary} boundary")
    return check


def briefing_form(endpoint_for) -> bool:
    """Whether this attempt's Worker is briefed in the compact form.

    The endpoint the loop's first request will use says so
    (``briefing: compact``). An endpoint that cannot be resolved — no settings,
    or one the loop will refuse on its first turn — is briefed in full: the
    refusal is the loop's to raise, where it is recorded.
    """
    if endpoint_for is None:
        return False
    try:
        endpoint = endpoint_for()
    except Exception:
        return False
    return getattr(endpoint, "briefing", None) == "compact"


def render_briefing(request: AttemptRequest, *, compact: bool = False) -> str:
    """The Task Briefing, rendered from the request's own inputs.

    The four Task facts are positional, exactly as ``worker_briefing`` takes
    them, and every other ingredient is one of the request's own fields — so a
    caller states each one once and the module renders the briefing both
    callers brief their Workers with. A caller whose Worker is not a code
    Worker (the docs Worker) passes ``hooks.brief`` instead, and this
    renderer is then never called.
    """
    inputs = dict(request.briefing_inputs)
    return briefing.worker_briefing(
        inputs["task"], inputs["plan"], inputs["stage"], inputs["worker"],
        frozen=sorted(request.frozen or ()),
        protected=tuple(request.protected or ()),
        failure=inputs.get("failure"),
        failure_stat=inputs.get("failure_stat"),
        skills=tuple(request.skills or ()),
        repomap=request.repomap or "",
        architecture=inputs.get("architecture"),
        guidance=inputs.get("guidance"),
        messages=inputs.get("messages"),
        checks=inputs.get("checks"),
        compact=compact,
        red_proof=inputs.get("red_proof"),
        after_crosscheck=bool(inputs.get("after_crosscheck")),
        record=inputs.get("record"),
        # Whether a test this Task retires is held to the proof run, and what
        # the proof run said when it refused the execution before this one.
        proof_run=bool(inputs.get("proof_run")),
        previous_execution=inputs.get("previous_execution"),
        earlier=inputs.get("earlier"),
        # The surviving mutants a Mutation Worker writes tests against; None
        # for every other Worker.
        survivors=inputs.get("survivors"),
        # The briefing names the values this attempt runs under, from
        # the one profile the request already carries — the same resolution
        # ``queue.start_attempt`` pins on the row it writes.
        profile=request.profile)


def run_attempt(request: AttemptRequest, *, hooks: AttemptHooks) -> AttemptResult:
    """Run one Worker attempt; return the Scheduler's measured facts.

    The order is the whole point of the module and is not the caller's to
    restate: the tree is exported from the starting commit, the caller's facts
    are written into it, the briefing is rendered, the Sandbox is created and
    armed, the loop runs, what the Worker left is copied out, the caller reads
    it, and only then is it imported as hostile data and judged.
    A Worker that stopped before it finished is imported nowhere: it
    comes back as facts, with the gate the loop's own stop reason names.

    The Sandbox is destroyed and the watchdog disarmed on every path, including
    the one where the caller's cancellation or the loop itself raised.
    """
    if hooks is None or getattr(hooks, "checkout", None) is None:
        raise ValueError("an attempt needs the caller's own Checkout")
    checkout = hooks.checkout
    correlation = dict(request.correlation)
    # The dispatch boundary. An execution that has lost its lease starts
    # no Worker, so it asks no model and leaves no Sandbox behind.
    _cancel(request, DISPATCH)
    with tempfile.TemporaryDirectory(prefix=WORK_PREFIX) as work:
        tree_in = Path(work) / "in"
        tree_out = Path(work) / "out"
        checkout.export_tree(tree_in, request.start_sha)
        if hooks.prepare is not None:
            hooks.prepare(tree_in)
        text = (hooks.brief(request) if hooks.brief is not None
                else render_briefing(
                    request, compact=briefing_form(hooks.endpoint_for)))
        # The briefing as this attempt received it, whole: the one text a
        # Worker is given, so an Evidence Package holds it under its own name.
        debuglog.emit_blob(COMPONENT, "attempt.briefing", "briefing", text,
                           **correlation)
        debuglog.emit(COMPONENT, "attempt.start", **correlation,
                      stage=request.stage_type,
                      worker=request.worker.get("ordinal"),
                      profile=request.profile.get("name"),
                      start=request.start_sha)
        sandbox = Sandbox.create(request.image,
                                 name=f"{SANDBOX_PREFIX}{uuid.uuid4().hex[:10]}",
                                 labels=dict(request.labels),
                                 **({} if request.limits is None
                                    else {"limits": request.limits}))
        _arm(hooks, request, correlation)
        missing: tuple = ()
        try:
            sandbox.copy_in(tree_in)
            worker = run_worker(sandbox=sandbox, briefing=text,
                                profile=request.profile, client=hooks.client,
                                correlation=correlation,
                                deadline_s=request.deadline_s,
                                endpoint_for=hooks.endpoint_for,
                                tiers=hooks.tiers)
            try:
                sandbox.copy_out(tree_out)
            except SandboxError:
                # A Worker stopped past its deadline may have lost its Sandbox to
                # the watchdog. Its tree is imported nowhere, so the stop is the
                # loop's and not the infrastructure's; a finished Worker's is not.
                if worker.stop_reason != DEADLINE:
                    raise
                tree_out.mkdir(parents=True, exist_ok=True)
        finally:
            _disarm(hooks, correlation)
            try:
                # What the Sandbox's shell said it did not find, read before
                # the Sandbox is gone: a fact of the Sandbox, never of the model.
                missing = _missing_programs(sandbox)
            finally:
                sandbox.destroy()
        # The Worker's own output, read while the tree still exists: its note is
        # the one piece of free text a model contributes.
        if hooks.output is not None:
            hooks.output(tree_out)
        if worker.stop_reason != DONE:
            result = _result(worker, changed=(), gate=AttemptGate(
                verdict=stop_gate(worker.stop_reason),
                detail=stop_detail(worker.stop_reason, _stall_kind(worker))),
                missing=missing)
            _finished(request, correlation, result)
            return result
        checkout.import_tree(tree_out)
        changed = tuple(checkout.changes(request.start_sha))

    # The gate boundary — a Worker already running when the lease was
    # lost stops here, before any gate judges what it produced.
    _cancel(request, GATE)
    view = AttemptView(checkout=checkout, start_sha=request.start_sha,
                       stage_type=request.stage_type, worker=request.worker,
                       changed_paths=changed, image=request.image,
                       labels=dict(request.labels), correlation=correlation,
                       stop_reason=worker.stop_reason)
    gate = _apply(request, view)
    result = _result(worker, changed=changed, gate=gate, missing=missing)
    _finished(request, correlation, result)
    return result


def _missing_programs(sandbox) -> tuple:
    """The Sandbox's record of the programs it did not have, or none.

    A record is an instrument, so reading it never changes the attempt: a
    Sandbox that holds no list, or one that cannot be read, records nothing.
    """
    try:
        return tuple(str(name) for name in
                     (getattr(sandbox, "missing_programs", None) or ()))
    except Exception:  # noqa: BLE001 — an instrument never raises into its caller
        return ()


def _result(worker, *, changed, gate: AttemptGate, missing=()) -> AttemptResult:
    """The Scheduler's measured facts, read off the loop and the gate policy."""
    return AttemptResult(
        turns=worker.turns, tokens_in=worker.tokens_in,
        tokens_out=worker.tokens_out, stop_reason=worker.stop_reason,
        usage=dict(worker.usage or {}), models=tuple(worker.models or ()),
        exit_code=gate.exit_code, junit=gate.junit, changed_paths=changed,
        verdict=gate.verdict, stall_kind=_stall_kind(worker),
        missing_programs=tuple(missing))


def _stall_kind(worker) -> str:
    """The loop's stall kind, or "" for a stop that is no stall."""
    return getattr(worker, "stall_kind", "") or ""


def _finished(request, correlation, result: AttemptResult) -> None:
    """Record what the attempt measured, for the sink and for nobody's verdict.

    ``attempt.finish`` carries the correlation key of the Task Execution and the
    facts a person reads when asking why a Worker did what it did.
    Nothing here decides anything: it is emitted after the facts are settled.
    """
    debuglog.emit(COMPONENT, "attempt.finish", **correlation,
                  stage=request.stage_type,
                  worker=request.worker.get("ordinal"),
                  turns=result.turns, tokens_in=result.tokens_in,
                  tokens_out=result.tokens_out, stop_reason=result.stop_reason,
                  stall_kind=result.stall_kind or None,
                  verdict=result.verdict, changed=len(result.changed_paths))


def _apply(request: AttemptRequest, view: AttemptView) -> AttemptGate:
    """The caller's gate policy, applied to the Scheduler's own facts.

    The policy answers with an :class:`AttemptGate`; a policy that lets one of
    the codebase's own gates raise — ``check_paths``, ``check_frozen``,
    ``verdict_green`` and their siblings all raise ``StageFailure`` — is folded
    into the same shape rather than escaping as an exception, because a refused
    attempt is a fact about the attempt and not a crash. What the refusal *costs*
    — a retry, a budget, a state, a draft — is the caller's, and the caller has
    already recorded it.
    """
    if request.gate_policy is None:
        return AttemptGate()
    try:
        gate = request.gate_policy(view)
    except gates.StageFailure as failure:
        return AttemptGate(verdict=str(failure.facts.get("gate") or "gate"),
                           detail=str(failure.facts.get("detail") or failure))
    return gate if gate is not None else AttemptGate()


def _cancel(request: AttemptRequest, boundary: str) -> None:
    """Read the request's cancellation at one of the seam's boundaries."""
    if request.cancellation is not None:
        request.cancellation(boundary)


def _arm(hooks: AttemptHooks, request: AttemptRequest, correlation) -> None:
    """Arm the deadline watchdog for exactly this Sandbox's life."""
    if hooks.watchdog is None:
        return
    hooks.watchdog.arm(task=correlation["task"], epoch=correlation["epoch"],
                       timeout=request.deadline_s)


def _disarm(hooks: AttemptHooks, correlation) -> None:
    """The attempt ended on its own: there is nothing left to destroy."""
    if hooks.watchdog is None:
        return
    hooks.watchdog.disarm(task=correlation["task"], epoch=correlation["epoch"])
