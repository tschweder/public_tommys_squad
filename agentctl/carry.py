"""agentctl/carry.py — the Scheduler on the queue.

``carry()`` takes one claimed Task through its Stages and ends it in exactly one
pull request. Every Worker of every Stage, in list order, is a
*position*: the agent loop runs in the builder, its tool calls execute in a
sealed Sandbox, its output is imported into the Scheduler's own
checkout, judged by the gates, and committed only when it passes. The change a
gate judges is the one the Scheduler computes in its own checkout against the
commit the Worker started from — never anything a model says about its own work.

The Task's state lives in the queue, and every build-state write is fenced with
the claimant and the claim epoch. A write the fence refuses, or a push
the remote refuses, means this builder lost the Task: it abandons it at once,
touching nothing more — no pull request, no transition.

Each position is a bounded series of attempts that all start from the
same commit: a failed attempt's changes stay on its attempt row as evidence and
never reach the branch, the next attempt reads the previous Failure Report, and
model failures and infrastructure failures spend separate, finite budgets.
Tasks run in parallel, and ``paused`` is the
control plane's own.

A frozen test file is immovable. The frozen set is the queue's
``frozen_files`` rows for (task, epoch), insert-only, and it is read
fresh from the queue at every use — never from memory, a file or a pull request
body. ``check_frozen`` runs at every implementation gate, at the report gate,
before every push and before the pull request is opened or edited, each time on
a clean export of the commit about to be judged, pushed or proposed; a mismatch
is a ``StageFailure`` with gate ``frozen``, so the commit is discarded and the
position follows the retry and failure path.

Once a Task has ended in its one pull request, the suggestion detector is
asked what the Task repeated; the detector spends no tokens, reads no model
text to decide anything, and cannot change the Task's outcome.

The documentation of a project that opted in is kept current inside the Task
that changes it. Before the first position the Scheduler reads the units of the
Task's start tree and adds every unit path and the changelog-fragment directory
to the protected paths of every Worker of the plan, so no Worker of the plan can
write one; after each Worker a file it added under the docs directory that reads
as a unit fails the same gate. Once the implementation is green, a Task whose
change moved the stamp of a unit, or that names a new unit in its body, runs the
**docs Worker** — one Worker outside the plan on the ``docwriter`` profile,
before the report Stage — whose path gate admits exactly those unit files; the
Scheduler stamps what it wrote and writes the front matter itself. Its failure
never fails the Task. On the success path, after the report Stage and before
the Task's one pull request, the Scheduler writes the Task's changelog
fragment, recomputes the stamp of every unit whose covered paths the Task
changed and marks the ones that moved stale — the ones the docs Worker did not
bring up to date — commits both as itself, and lists them in the pull request
body. The failure path writes neither, and a project without ``docs`` is byte
for byte unchanged.

In a project with an Architecture Model, a Task whose change added a file no
element of the model covers, or an import the model has no relationship for,
runs the **Model Worker** first — one Worker outside the plan on the
``modelwriter`` profile, after the Mutation Worker and before the docs Worker.
Its path gate admits the model's file and nothing else, and its gate, with no
model, wants the text to pass the pre-screen and parse, the change to only add
to the model it started from, and every file the Task added to be covered. Its
failure never fails the Task: the model stays as it was, and the pull request
says so at its top; when it passes, the pull request shows the model's diff.

The queue's own record of the units (``doc_units``, which the panel reads a
project's documentation from) is written by none of this: it follows the
default branch, and the builder reads it from each new head of that branch
(``outline_refresh.record_docs``). A pull request closed unmerged, and a failed
Task, change no row; between a Task's end and its merge the record says what
the default branch says.

The **docs Task** is the Task someone asks for when a stale unit must be
rewritten for another reason than a Task's own change. Its Stages are ``docs``
and ``report``, it has no test
Stage and no Acceptance Command, and each of its ``docwriter`` Workers owns
exactly one unit file. Its only gate is the path gate — the change must stay
inside that one unit, so a docs Task can never change code — and
after the gate the Scheduler writes the unit's front matter itself: the globs
the Task declared or the unit already had, a stamp recomputed on the committed
tree, ``status: fresh``, discarding any front matter the Worker wrote. It writes
no changelog fragment, and nothing in this module creates one of these Tasks:
only two SQL functions do, and only the human releases it.

Every Worker gets a map of the commit it starts from. It is
rendered here, from the Scheduler's own export of that commit — the same export
the Worker's tree is copied from, taken before `.tomsquad/facts.md` is written
into it — with the Worker's own paths first, and it is passed to the briefing as
text below the rules. It is computed without a model, it names no untracked file
because an export holds a commit's tracked files only, and it changes nothing
else: not a path, a tool, a gate, the Sandbox or the Acceptance Command.

The advisory **Findings** of every implementation attempt whose
gate accepted it are recorded. The scan is a fixed, deterministic rule set over
the Scheduler's own change list and its own exports of the attempt's two
commits — the commit it started from and the one it produced — never over
anything a model said about its work. It runs *after* the implementation gate,
so the Findings describe the diff that reaches the branch and the pull request
body, and a change a gate refused is never described by one. They are stored in
the attempt's `evidence`, emitted as `gates.findings`, and listed in both
reports under *Findings — advisory (they change no verdict)*. Nothing in it can
change a verdict, a retry, a Task's state or a draft status: it emits, it
records, and it returns.

There is an **independent reviewer**. A code Task's report Stage
may hold, before the Reporter, one Worker whose profile is ``reviewer``. It is
an ordinary report-Stage position — same briefing, same Sandbox, same loop —
with two fixed differences. It runs **once**: a review is one
report-Stage attempt, so a reviewer is never retried and spends no budget. And
it may leave **nothing**: its diff must be empty — an addition counts, because
the report gate otherwise lets the Stage add files — so a non-empty diff is a
model failure of that Worker's own attempt and nothing else. Either way the
Task's verdict, state, retry budget and draft status are untouched, the
Reporter after it runs exactly as it would have, and the only thing the
reviewer contributes is its note. That note is kept apart from the Reporter's
(``_Run.review_note``, never ``_Run.note``), emitted as ``gates.review`` with
its byte count, and rendered under *Independent review — untrusted model text*
below the Findings and above the Reporter's note. A reviewer that failed
leaves no note, and that section says so — ``Independent review: failed
(<reason>)``, the Scheduler's line, never the reviewer's words. Nothing here
inserts a reviewer: its presence is the plan's.

That note is scanned: ``_read_note`` runs ``textscan.scan``
over it, so the note's invisible characters never reach the pull request, and a
flagged note adds one ``Reviewer note flags:`` line to the reviewer section —
a report to the human that changes no verdict, no retry and no state.
The flags ride the ``gates.review`` event with the note's byte count.

A Failure Report is scanned before the queue stores it. The report is
model-authored text — the refused Worker's own note and acceptance output — and
the next attempt's briefing reads it back, so a hidden payload could ride into a
prompt. The stored text is the scanned one, with the zero-width and bidi control
characters gone and every visible byte unchanged, its flags are the attempt's
``evidence`` and one ``skills.text_flagged`` event, and the Task's outcome,
state, retry budget and draft status are the ones the gate that refused the
attempt already settled. The diff stat of the refused change, which a compact
retry's briefing reads beside the report, names paths the Worker chose and is
scanned the same way; its flags are a second ``skills.text_flagged`` event. A
flag is shown to the human; it decides nothing.

A failed Task may carry the hint "possible Specification problem"
(``agentctl/spec_hint.py``). The gate that reads a pattern records what an
attempt showed, the attempt's ``evidence`` keeps it when that gate refused the
attempt, and when the Task ends failed the failed attempts of the position whose
budget ran out are read back from the queue and added up, with no model. The
hint is stored on the Task, fenced by the claim, written into the Failure
Report's own section, and told to the Workers of the Task's next execution. It
changes no verdict, retry, budget, state or class.

A refused endpoint is configuration, never a model failure.
The client's ``EndpointRefused`` — an unset key variable, a 401, 403 or 404, a
400 naming the model or a parameter, an exceeded context window — is caught
beside ``InfraError``, so it spends the infrastructure budget and never the model
one, the attempt records the gate ``config`` with a reason naming the profile and
the refusal, and ``scheduler.endpoint_refused`` carries the profile and the
reason. A Task whose every attempt is refused ends in its one draft pull request
with that reason, exactly as any other infrastructure exhaustion does.

Every Worker gets its profile's own endpoint, resolved again before every
request. ``Deps.endpoints`` is the builder's ``endpoints.Resolver``;
the loop is handed an ``endpoint_for`` that re-reads it per turn, and the attempt
records the model id resolved when it *starts*, never the deployment's
``model_id``. ``Deps.model`` stays the one client — only the endpoint it is given
changes. A Scheduler built with ``endpoints=None`` (a test that does not care)
keeps the deployment default everywhere.

The **Architecture Snapshot** of each claimed Task's starting
commit is recorded. A project that opted in through its project file names one
Structurizr DSL workspace, and from the Scheduler's own export of that commit —
before the first Stage — the workspace is pre-screened and parsed through
``agentctl.architecture``, and one insert-only row is recorded: the commit, the
DSL's sha256, a status (``valid``, ``invalid``, ``refused``, ``absent`` or
``unavailable``), the normalised graph and the errors. A snapshot decides
nothing about the Task: no claim, gate, retry, state or draft status reads it, a
failure is one ``scheduler.snapshot_error`` event rather than an exception, and
a project without the section is byte for byte unchanged. Only a valid snapshot
is read once more, after the implementation, to decide whether the Model Worker
runs (below).

Every Worker gets the model as briefing text and never as a tool.
Before a position's briefing is rendered, the record just
stored is read from the facts: only a **valid** snapshot of this execution
supplies an excerpt — ``architecture.excerpt`` over the graph, matched against
the Worker's own paths — and every other status passes ``None``, so the briefing
is byte for byte the one it always was. The excerpt follows the repository map,
it is capped and scanned, and it changes nothing else: not a path, a tool, a
frozen set, a gate, the Sandbox or the Acceptance Command.

The two advisory architecture Findings join an accepted implementation
attempt's own: ``architecture-invalid`` when this
execution's snapshot is not valid, and ``architecture-unmapped`` for each file
the attempt added that no element of the snapshot's graph covers. They are read
from the same record and the same change list as every other Finding, they are
listed in the pull request body, and they change nothing: not a verdict, a
retry, the state or the draft flag.

The execution that lost its lease is stopped. ``queue.heartbeat``
already answers ``False`` for a renewal this claimant and epoch may not make, and
the builder's heartbeat thread records that answer on the execution's own signal
(:class:`LostLease`, keyed by the Task and the claim epoch). The Scheduler reads
it at its next **dispatch**, **gate** or **pause** boundary — the three places
below — and abandons the Task there: no further model request, no push and no
pull-request write, and the Sandboxes carrying this execution's own labels are
the ones the builder destroys. A human's pause is never a lost lease: it is
observed at the same boundary and waits, exactly as it always did.

Every Worker attempt runs through ``agentctl/attempt.py``.
The mechanics of one attempt — export the starting commit, render the
Task Briefing, seal the Worker, run the loop, collect what it left, import it as
hostile data and apply the gates — are the ones Replay needs too, so they live
in that one module and this file states only what is *its own*: what the request
is built from, which gates it applies (``_gate_policy``), and what a refused or
finished attempt costs — a retry, a budget, a state, a draft, a push and the
Task's one pull request. The lost-lease signal travels as the request's
``cancellation``, so the dispatch and gate boundaries are read where the attempt
actually crosses them, and the pause boundary stays here, where the human's
control of the project is known.

A test the test Stage retired is held to the **proof run**. After every
implementation gate that passed, and so again in the round after a cross-check,
the green commit is exported, the base commit's version of the test files is
put over it, and the Acceptance Command is run in a fresh Sandbox — the
Scheduler's own run, with no model. A retired test that fails there, unchanged,
is contradicted by the change; one that still passes was retired without need,
and the gate ``proof-run`` refuses the Task with its name. That refusal is
final for the execution — the test files are frozen, and no implementation can
mend them — so the position ends at once, and the requeue that follows is the
human's. The test Workers of the next execution read what the gate said.

Every Task Execution leaves an **Evidence Package** (``agentctl/evidence.py``),
whatever its end. ``carry()`` opens it before anything else, so every event this
execution emits is an entry of its chain, and what the package must hold beyond
the events is recorded where the Scheduler has it in hand: the specification and
the configuration at the claim, the image's id — which every Sandbox of the
execution is then created from, never the tag — each attempt's profile and
endpoint, each acceptance run's JUnit report as the command wrote it, and a
refused attempt's whole diff. The package is sealed immediately before the pull
request is opened, so the body can name its root; an execution that is
abandoned or raises is sealed on the way out with what it has. A package that
cannot be written stops no Task: the pull request then says there is none, and
why.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Callable

from psycopg.types.json import Jsonb

from . import (agent_messages, architecture, attempt, briefing, codegraph, cost,
               codegraph_store, criteria,
               control, debuglog, decision_store, decisions, endpoints, evidence,
               findings, gates, interface,
               junit, matrix,
               pdocs, projects, proofs, queue, redstub,
               repomap, reports, settings, skill_detector, skills, spec_hint,
               stages, starter, textscan)
from . import regression
from . import spec as specs
from .agent.model import EndpointRefused, InfraError, ModelError
from .profiles import select_by_name
from .sandbox import (Limits, SandboxError, UnsafeOutput, create_argv,
                      image_for, image_identity, pinned_image)
from .workspace import Checkout, CheckoutError, PushRejected

COMPONENT = "scheduler"

FACTS_LIMIT = 64 * 1024   # `.tomsquad/facts.md` is capped, like any briefing
NOTE_LIMIT = 2000         # the Worker's note, its first characters only
OUTPUT_LIMIT = 8 * 1024   # the acceptance output kept as attempt evidence
SHAPE_TAIL = 6            # the last messages a refused request's shape names
_PARSED_SUFFIXES = (".py", ".js", ".mjs", ".cjs")

# The outcome words carry() returns, and the lifecycle states they name.
REVIEWING, FAILED, ABANDONED = "reviewing", "failed", "abandoned"
# The end of an execution the human stopped at a Worker boundary.
CANCELLED = "cancelled"

# The Task kind and the Stage type a docs Task runs.
DOCS_KIND = "docs"

#: The cross-check's position, as the Scheduler runs it. In the plan it is a
#: Worker of the report Stage, named by its profile (``stages.CROSSCHECK_PROFILE``)
#: — the plan keeps its three Stage types. When that Worker runs it is handed
#: the test Stage's paths and this Stage type, so its briefing, its gate and
#: its push are its own and not the report Stage's.
CROSSCHECK = "crosscheck"

#: The Mutation Worker's position, as the Scheduler runs it. It is no Worker
#: of the plan: after the mutation measurement left survivors, the Scheduler
#: runs one attempt on the profile of the Task's first test writer, with the
#: test Stage's paths and this Stage type, so its briefing, its gate and its
#: push are its own. Its attempt row names no Stage and no Worker.
STRENGTHEN = "strengthen"


class LostLease:
    """The lost-lease signals of a builder's Task Executions.

    A refused lease renewal is not only a write the fence rejected: it is the
    *Task Execution* losing the Task it is working on, and an execution that has
    lost it must stop. ``queue.heartbeat`` reports that — ``True`` when the
    renewal landed, ``False`` when the claimant, the epoch or the state no
    longer match — and the builder's heartbeat thread records the ``False`` here.

    One signal per execution, keyed by the Task and its claim epoch
    (:class:`agentctl.queue.Claim`), never one switch for the process: a lease
    lost by one execution says nothing about another Task, or about the same
    Task under a later epoch — those are different Task Executions, with their
    own Sandboxes and their own slots. The Scheduler reads the signal at its next
    dispatch, gate or pause boundary; a human's pause is never a lost lease.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lost: set[tuple[int, int]] = set()

    def lose(self, task, epoch) -> bool:
        """Record the refusal; ``True`` when this is the execution's first."""
        key = (int(task), int(epoch))
        with self._lock:
            first = key not in self._lost
            self._lost.add(key)
        return first

    def lost(self, task, epoch) -> bool:
        """Whether this Task Execution has lost its lease."""
        with self._lock:
            return (int(task), int(epoch)) in self._lost

    def clear(self, task, epoch) -> None:
        """The execution ended: its signal is no longer anyone's to read."""
        with self._lock:
            self._lost.discard((int(task), int(epoch)))


@dataclass(frozen=True)
class Deps:
    """What one project's loop runs against.

    ``engine`` holds the lease and budget knobs, ``forge`` the bot's
    pull-request client, ``model`` and ``model_id`` the Workers' endpoint,
    ``git_user`` and ``git_token`` the bot's Git identity, ``forge_url`` the
    internal Forgejo URL a ``clone_url`` is built from, ``root`` the checkout
    root, ``paused`` the human's control of this project, and ``clock`` a
    monotonic clock.

    There are two optional seams, and neither changes what a caller must pass:
    ``waker`` is the control channel's doorbell, used by the project loop to
    wake the moment the row changes (a loop without one simply polls), and
    ``in_flight`` is the loop's own record of where a Worker is, called when an
    attempt starts so ``builder_status`` names the Stage, the Worker and the
    attempt — never the position the slot was taken with.

    A third, also optional: ``watchdog`` is the builder's deadline
    watchdog. The attempt that creates a Sandbox arms it with this
    profile's own timeout and disarms it when the attempt ends, so a Sandbox
    outlives its deadline only if the loop is blocked — and then the watchdog,
    outside the loop, is what destroys it.

    A fourth: ``endpoints`` is the builder's ``endpoints.Resolver``,
    or None in a test that does not care. With one, every request of
    every Worker is built from the profile's own Endpoint Settings, resolved
    again before each request, and the attempt records the model id resolved
    when it started — never the deployment's. ``model`` stays the client.

    A fifth, also optional: ``lost_lease`` is the registry of the Task
    Executions' lost-lease signals. The project loop supplies one, its
    heartbeat thread sets the signal of the execution whose renewal was refused,
    and the three boundary checks read it; a Scheduler built without one — a test
    that does not care about leases — behaves exactly as it did before.
    """

    engine: object
    forge: object
    model: object
    model_id: str
    git_user: str
    git_token: str
    forge_url: str
    root: Path
    paused: Callable[[int], bool]
    clock: Callable[[], float]
    waker: object | None = None
    in_flight: Callable | None = None
    watchdog: object | None = None
    endpoints: object | None = None
    lost_lease: LostLease | None = None


# --- the Scheduler's own bookkeeping ------------------------------------------


@dataclass
class _Run:
    """One position's facts, as the Scheduler gathered them itself.

    ``attempt_no`` and ``counts`` are the position's own series — a position is
    a loop of attempts that all start from ``start``. ``previous`` is
    the Failure Report handed to *this* attempt when it follows a model failure,
    and ``budget`` names the budget that ran out when one did.
    """

    stage: dict
    worker: dict
    profile: dict
    attempt_id: int
    start: str
    attempt_no: int = 1
    previous: str | None = None
    # The diff stat of what that previous attempt changed, computed in the
    # Scheduler's own checkout before its commit was discarded: the compact
    # briefing's report names it. None when there is no previous report.
    previous_stat: str | None = None
    counts: dict = field(default_factory=dict)   # kind -> attempts spent so far
    budget: str = ""
    changes: list = field(default_factory=list)
    exit_code: int | None = None
    tests: tuple | None = None          # (total, failures, errors, skipped)
    output: str = ""
    note: str = ""
    head_sha: str | None = None
    gate: str = ""
    detail: str = ""
    # The facts the refusing gate recorded, kept whole so a report can
    # name what the gate saw — the size gate's limit, its count and the ten
    # paths it recorded. Empty for every error that is not a StageFailure.
    gate_facts: dict = field(default_factory=dict)
    # The Task's tests that ended a refused green run with the very text they
    # failed with in their red run (matrix.failing_alike): the Failure Report
    # says each may be wrong. Empty for every other refusal.
    failing_alike: list = field(default_factory=list)
    # What the model endpoint answered when a request of this attempt ended
    # in an error status — ``status``, ``body`` and the request's ``shape`` —
    # or empty. The endpoint's words and the Scheduler's own counts, never a
    # message's content.
    endpoint: dict = field(default_factory=dict)
    infra: bool = False
    # A refusal that another attempt cannot change — the suite was red before
    # the Task began — so the position ends without spending its retries.
    final: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    turns: int = 0
    # What each model that served this attempt spent, ``{model id:
    # [tokens_in, tokens_out]}`` — the totals above stay the totals.
    usage: dict = field(default_factory=dict)
    duration: str = "—"
    skills: tuple = ()          # the versions this attempt's briefing carried
    unit: str = ""              # the one unit a docs Worker rewrites
    covers: tuple = ()          # the globs its front matter will carry
    findings: tuple = ()        # the advisory Findings of this attempt
    scanned: bool = False       # whether the Findings scan ran at all
    retired: dict | None = None  # the existing tests a test attempt retired
    # What the proof run of an implementation attempt found: how each retired
    # test ended, unchanged, on this attempt's commit. None where none was made.
    proof_run: dict | None = None
    review_note: str = ""       # the reviewer's note, never the Reporter's
    review_flags: tuple = ()    # the flags the scan raised on that note
    failure_text: str = ""      # the scanned report the queue stores
    diff_stat: str = ""         # `git diff --stat` of a refused attempt's change
    # What this Worker left in the exchange directory for the message
    # gate — its note for the Workers after it, and its request for the human's
    # attention — each already cut to its cap and scanned, with the scan's flags.
    message: str = ""
    message_flags: tuple = ()
    attention: str = ""
    attention_flags: tuple = ()
    # The programs this attempt's commands asked the Sandbox for and did not
    # find, as its shell named them — what the suggestion detector counts.
    missing_programs: tuple = ()
    # The implementation round that follows a cross-check: the same Stage and
    # Worker as the first, one more time.
    after_crosscheck: bool = False
    # The whole suite against the base commit, as this attempt's evidence
    # keeps it (``regression.attempt_fact``); None where it was not run.
    regression: dict | None = None
    # What this attempt showed for the hint "possible Specification problem"
    # at the gate that reads it (``spec_hint``); kept with the attempt only
    # when that gate refused it. It decides nothing.
    hint_fact: dict | None = None
    # The model id this attempt's row records (``attempts.model_id``): the
    # one its endpoint resolved to when it started, the same value written.
    model_id: str | None = None
    # What the Mutation Worker's attempt showed: the score before it, and —
    # once its gate passed — the tests it appended, the mutants they kill and
    # the ones left. None for every other attempt.
    strengthen: dict | None = None
    # What the docs Worker's gate stamped: the stale units it brought up to
    # date and the new units it wrote. None for every other attempt.
    refresh: dict | None = None
    # What the Model Worker's gate found: the text and the graph of the model
    # it left, and what that graph adds. None for every other attempt.
    model: dict | None = None

    @property
    def position(self) -> str:
        return (f"{self.stage['ordinal']}.{self.worker['ordinal']}"
                + ("+" if self.after_crosscheck else ""))


@dataclass
class _Facts:
    """Everything the two reports are rendered from — the Scheduler's facts."""

    task: dict
    project: object
    plan: dict
    correlation: dict
    connection: object
    database: str
    base: str
    runs: list = field(default_factory=list)
    # The project's documentation opt-in, the paths a Worker may not
    # touch because of it, and the same paths on their own — the briefing and
    # the implementation gate take the merged list, the other gates only the
    # documentation ones, so a project without docs is unchanged everywhere.
    docs: dict = field(default_factory=lambda: {"enabled": False,
                                                "directory": projects.DEFAULT_DOCS_DIR})
    protected: tuple = ()
    docs_protected: tuple = ()
    # The Architecture Snapshot of this Task execution's starting commit,
    # as recorded at claim — the one thing the briefing's Architecture Excerpt is
    # rendered from, so a Worker reads this execution's own model and never
    # another's.
    snapshot: dict | None = None
    # What this execution runs without because its project's starter pull
    # request is not merged: ``{"docs": bool, "architecture": bool}``, as
    # ``starter.at_claim`` read the starting commit. A section it waits for is
    # off for the whole execution.
    starter: dict = field(default_factory=lambda: {"docs": False,
                                                   "architecture": False})
    # The Code-Graph Snapshot of the same commit, as the claim recorded
    # it — the row's id and never its bytes (they are 4,310,549 bytes for this
    # repository's own export, and only `codegraph_store.document` reads them).
    # It is a fact the briefing and the panel show; nothing here reads it to
    # decide a claim, a gate, a retry, a state or a draft.
    codegraph: dict | None = None
    # The Decision Record of the same commit, as the claim read it from its
    # own export — `decisions.read`'s answer, or None for a project that keeps
    # none. Every Worker's briefing carries its text, the Evidence Package holds
    # it, and one advisory Finding reads it; nothing decides by it.
    decisions: dict | None = None
    # This project's settings as the claim resolved them from the project
    # file. Resolved once, so every attempt of this execution
    # runs under the same values whatever is saved while it runs; a Scheduler
    # built without a project file runs under the catalog's defaults.
    settings: settings.Resolved = field(default_factory=settings.resolve)
    # The tokens every attempt of this execution has spent so far, the
    # one number ``limits.task_tokens`` is read against.
    tokens: int = 0
    # The Workers' notes the message gate passed on in this execution, in
    # the order they were left, and the human's own notes on this Task. Both are
    # text a later briefing quotes and nothing else reads.
    messages: list = field(default_factory=list)
    human_notes: list = field(default_factory=list)
    # This execution's Evidence Package and what its manifest is written
    # from. A caller that built its own facts has none, and records nothing.
    proof: object | None = None
    # The red/green matrix's runs, as `junit.details`: `base` once per
    # execution, `red` and `stubbed` from the test attempt that passed, and
    # `rows` once the Task is green.
    matrix: dict = field(default_factory=dict)
    # The Protected Paths the owner's approval of this Task names: what a
    # `protected` Task's implementation Workers may change although they are
    # protected. Empty for every other Task.
    permitted: tuple = ()
    # Why the independent reviewer failed, in one line — the attempt's own
    # reason — or empty when it passed or the plan holds none. The pull
    # request says the review failed, and why, where it would say `(none)`.
    review_failure: str = ""
    # What the docs Worker of a code Task was given and what became of it:
    # the stale units, the new ones, which it refreshed or wrote, which it left
    # and why, and the files the Task added that no unit covers. None where no
    # such Worker was considered (a project without documentation, a docs Task).
    docs_worker: dict | None = None
    # What the Model Worker of a code Task was given and what became of it: the
    # files the Task added that no element covers, the imports the model has no
    # relationship for, whether the model was updated and why not, and the two
    # graphs. None where no such Worker was considered.
    model_worker: dict | None = None


@dataclass
class _Proof:
    """What the manifest of this execution's Evidence Package is written from.

    ``recorder`` is the open package (or the reason there is none); the rest is
    gathered where the Scheduler holds it — the specification and the image at
    the claim, every attempt as it ends, every JUnit report as its gate reads
    it — so the manifest names nothing the Scheduler did not see itself.
    """

    recorder: object
    facts: object | None = None
    checkout: object | None = None
    spec: dict = field(default_factory=dict)
    image: dict = field(default_factory=dict)
    attempts: list = field(default_factory=list)
    reports: dict = field(default_factory=dict)    # attempt id -> its JUnit report
    seal: object | None = None
    closed: bool = False       # sealed, or found to have no package to seal
    # The human's stop that ended this execution, when one did: the request,
    # who filed it, and before which Worker it was read.
    stop: dict | None = None


#: The recorder of a caller that never opened a package.
_NO_PACKAGE = evidence.Unavailable("no package was opened for this execution")


def _recorder(facts):
    """This execution's recorder; one that records nothing when it has none."""
    proof = getattr(facts, "proof", None)
    return proof.recorder if proof is not None else _NO_PACKAGE


class _Abandoned(Exception):
    """This builder lost the Task: a fence refused a write, or a push did."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Stopped(Exception):
    """The human asked to stop this Task Execution, and a Worker boundary read it.

    ``request`` is the granted stop request (``queue.pending_stop``), ``before``
    names what would have run next — a Worker position, the holdout Worker or
    the pull request — and ``attempt`` is the row of the attempt that never ran,
    or None when no Worker was about to start.
    """

    def __init__(self, request: dict, before: str, attempt: int | None = None):
        super().__init__(f"stopped by {request.get('requested_by')} before {before}")
        self.request = request
        self.before = before
        self.attempt = attempt


class _Refused(Exception):
    """A gate refused the work, the output was unsafe, the model failed, or the
    infrastructure did: the Task ends in a draft pull request."""

    def __init__(self, run: _Run):
        super().__init__(f"{run.gate}: {run.detail}")
        self.run = run


# --- carry --------------------------------------------------------------------


def carry(conn, claim, project, deps) -> str:
    """Carry one claimed Task to its end; ``reviewing``, ``failed`` or ``abandoned``.

    The execution's Evidence Package is opened first and sealed on every path:
    by ``_succeed`` or ``_fail`` immediately before the pull request, and here
    for an execution that was abandoned or raised.
    """
    proof = _Proof(evidence.begin(project=project.id, task=claim.task["id"],
                                  epoch=claim.epoch))
    outcome = "crashed"
    try:
        outcome = _carry(conn, claim, project, deps, proof)
        return outcome
    finally:
        if not proof.closed:
            _seal(proof, {"project": project.id, "task": claim.task["id"],
                          "epoch": claim.epoch}, outcome)


def _carry(conn, claim, project, deps, proof) -> str:
    task = claim.task
    task_id = task["id"]
    epoch = claim.epoch
    claimant = task["claimed_by"]
    correlation = {"project": project.id, "task": task_id, "epoch": epoch}

    plan = queue.plan(conn, task_id)
    branch = f"task/{task_id}"
    root = Path(deps.root) / f"p{project.id}" / f"t{task_id}-e{epoch}"
    clone_url = f"{str(deps.forge_url).rstrip('/')}/{project.owner}/{project.repo}.git"

    if not queue.transition(conn, task_id, "building",
                            claimant=claimant, epoch=epoch):
        return _abandoned(correlation, "transition claimed->building")

    shutil.rmtree(root, ignore_errors=True)
    try:
        checkout = Checkout.create(root, clone_url=clone_url, username=deps.git_user,
                                   token=deps.git_token,
                                   default_branch=project.default_branch,
                                   branch=branch, correlation=correlation)
    except CheckoutError as error:
        return _abandoned(correlation, f"checkout: {error}")

    base = checkout.head()
    if not queue.set_branch(conn, task_id, claimant, epoch, branch, base):
        return _abandoned(correlation, "set_branch")

    # The project's documentation opt-in, and the paths it makes
    # untouchable for every Worker of this Task.
    docs = _docs_config(conn, project.id)
    # A project that asked for a starter pull request runs as one without a
    # section until this Task's starting commit holds that section's files:
    # no documentation here, and no Architecture Snapshot at the claim below.
    waiting = _starter_waiting(conn, project, checkout, base, docs, correlation)
    if waiting["docs"]:
        docs = {"enabled": False, "directory": docs["directory"]}
    docs_protected = _docs_protected(checkout, base, docs)

    facts = _Facts(task=task, project=project, plan=plan, correlation=correlation,
                   connection=conn, database=conn.info.dbname, base=base, docs=docs,
                   protected=tuple(_protected(project)) + docs_protected,
                   docs_protected=docs_protected)
    facts.starter = waiting
    facts.settings = _resolve_settings(project, deps, correlation)
    facts.human_notes = _human_notes(conn, task_id, correlation)
    facts.permitted = _permitted(conn, task, correlation)
    facts.proof = proof
    proof.facts, proof.checkout = facts, checkout
    _record_claim(proof, facts, project)
    refusal: _Refused | None = None
    stopped: _Stopped | None = None
    # One Architecture Snapshot of this Task execution's starting commit,
    # taken from the Scheduler's own export before the first Stage. It is
    # evidence, never a decision: no claim, gate, retry, state or draft status
    # reads it, and a failure is one event.
    #
    # The record is kept on the facts: it is this execution's own snapshot,
    # and the excerpt a later Worker's briefing carries is rendered from it.
    #
    # The Code-Graph Snapshot is taken at the same boundary, from the same
    # export — one export per claim, never a second one — and is exactly as
    # inert.
    _claim_snapshots(conn, facts, checkout)
    try:
        for stage in plan["stages"]:
            if stage["type"] == "report":
                # The cross-check, where the Task asks for one: tests appended
                # against the green implementation, and one more implementation
                # round to make them pass. Before the hidden suite, which reads
                # the implementation as it finally stands.
                _cross_check(conn, claim, project, deps, checkout, facts, stage)
                # The hidden suite, between the implementation and the report:
                # once, outside the plan, and never a reason to refuse.
                _holdout(conn, claim, project, deps, checkout, facts)
                # The Workers that follow a green implementation, each in its
                # turn (``AFTER_IMPLEMENTATION``), before the report Stage's own.
                _after_implementation(conn, claim, project, deps, checkout, facts)
            for worker in stage["workers"]:
                if worker["profile"] == stages.CROSSCHECK_PROFILE:
                    continue        # it ran above, before the Stage's others
                _position(conn, claim, project, deps, checkout, facts, stage, worker)
    except _Abandoned as lost:
        return _abandoned(correlation, lost.reason)
    except _Refused as refused:
        refusal = refused
    except _Stopped as asked:
        stopped = asked

    try:
        if stopped is None:
            # The boundary after the last Worker: a stop the human filed while
            # it ran ends the execution here, before any pull request.
            request = _pending_stop(conn, facts)
            if request is not None:
                stopped = _Stopped(request, "the pull request")
        if stopped is not None:
            outcome = _stop(conn, claim, checkout, facts, stopped)
        elif refusal is None:
            outcome = _succeed(conn, claim, project, deps, checkout, facts, branch)
        else:
            outcome = _fail(conn, claim, project, deps, checkout, facts, refusal)
    except _Abandoned as lost:
        return _abandoned(correlation, lost.reason)

    # The Task has already ended in its one pull request; noticing
    # what a skill would have prevented cannot change that.
    _detect_skills(conn, task_id, correlation)
    return outcome


# --- the Evidence Package --------------------------------------------------------
#
# What the package holds beyond the execution's own events. Everything here
# records and returns: no gate, retry, budget, state or draft status reads it.


def _record_claim(proof: _Proof, facts: _Facts, project) -> None:
    """What this execution starts from: the specification, the configuration
    its gates run under, and the image its Sandboxes are created from."""
    recorder = proof.recorder
    spec = specs.of(facts.task, facts.plan)
    recorder.json("spec.json", spec)
    # The specification is stored whole; its hash is taken over the canonical
    # form, so it does not move with the file's layout. Beside it, every
    # approval this Task ever had and the one this execution runs under.
    proof.spec = {"file": "spec.json", "sha256": specs.digest(spec),
                  **_approval(proof, facts)}
    resolved = _settings_of(facts)
    recorder.json("config/settings.json", {
        "overrides": resolved.overrides(),
        # A role's settings are in `overrides` when the project set any.
        "values": {entry.key: resolved.get(entry.key)
                   for entry in settings.CATALOG if "*" not in entry.key}})
    recorder.json("config/project.json", {
        name: getattr(project, name, None)
        for name in ("id", "slug", "owner", "repo", "default_branch",
                     "worker_image", "protected_paths", "concurrency_limit")})
    path = projects.project_file(projects.PROJECTS_DIR, getattr(project, "slug", "") or "")
    if path is not None:
        try:
            recorder.file("config/project.yaml",
                          debuglog._redact(path.read_text(encoding="utf-8")))
        except OSError:
            pass
    pin = resolved.get("sandbox.image_digest")
    try:
        proof.image = (image_identity(pin) if pin else image_identity(image_for({
            "slug": project.slug, "worker_image": project.worker_image})))
    except (SandboxError, ValueError, AttributeError):
        # The attempt that asks for the image reports why it has none.
        proof.image = {}


def _task_type(facts: _Facts) -> str:
    """What this Task must prove: feature, change, refactor or protected."""
    return facts.task.get("task_type") or specs.FEATURE


def _unchanged_suite(facts: _Facts) -> bool:
    """Whether this Task must leave the whole suite as green as it found it."""
    return _task_type(facts) in (specs.REFACTOR, specs.PROTECTED)


def _permitted(conn, task, correlation) -> tuple:
    """The Protected Paths the approval in force allows this Task to change.

    Read from the approval's own row. A Task that is not `protected`, one
    nobody approved and one whose row cannot be read are all allowed nothing —
    the `protected` gate then refuses what it always refused.
    """
    if (task.get("task_type") or specs.FEATURE) != specs.PROTECTED:
        return ()
    try:
        history = specs.versions(conn, task["id"])
    except Exception as error:  # noqa: BLE001 — unread means nothing is allowed
        conn.rollback()
        debuglog.emit(COMPONENT, "scheduler.spec_unread", **correlation,
                      error=f"{type(error).__name__}: {error}")
        return ()
    in_force = next((entry for entry in history
                     if entry["version"] == task.get("spec_version")), None)
    return tuple(in_force["protected_paths"]) if in_force else ()


def _approval(proof: _Proof, facts: _Facts) -> dict:
    """The approval this execution runs under, as the queue recorded it.

    ``version`` is the Task's version in force when it was claimed and
    ``approved`` what that approval said — its own hash, so a reader sees for
    himself whether it is an approval of *this* specification. A Task nobody
    approved says so: ``approved`` is ``None``, and that is all it changes here.
    """
    try:
        history = specs.versions(facts.connection, facts.task["id"])
    except Exception as error:  # noqa: BLE001 — the record never ends a Task
        facts.connection.rollback()
        debuglog.emit(COMPONENT, "scheduler.spec_unread", **facts.correlation,
                      error=f"{type(error).__name__}: {error}")
        return {"version": None, "approved": None}
    proof.recorder.json("spec.versions.json", history)
    in_force = next((entry for entry in history
                     if entry["version"] == facts.task.get("spec_version")), None)
    if in_force is None:
        debuglog.emit(COMPONENT, "scheduler.spec_unapproved", **facts.correlation)
        return {"version": None, "approved": None, "versions": "spec.versions.json"}
    return {"version": in_force["version"], "versions": "spec.versions.json",
            "approved": {"sha256": in_force["sha256"], "by": in_force["approved_by"],
                         "at": in_force["approved_at"],
                         "protected_paths": in_force["protected_paths"]}}


def _image(facts: _Facts, project) -> str:
    """The image this execution's Sandboxes are created from.

    The id the claim resolved, so every attempt and every gate of the execution
    runs in the image the package names — a tag can move under a running Task,
    an id cannot. A caller with no package, or a daemon that could not say,
    gets the tag as before.
    """
    pin = _settings_of(facts).get("sandbox.image_digest")
    if pin:
        return pinned_image(pin)
    proof = getattr(facts, "proof", None)
    identity = proof.image if proof is not None else {}
    return identity.get("id") or image_for({"slug": project.slug,
                                            "worker_image": project.worker_image})


def _record_attempt_start(facts: _Facts, run: _Run, endpoint) -> None:
    """The profile and the endpoint one attempt starts under, as files."""
    recorder = _recorder(facts)
    recorder.json(f"attempts/{run.attempt_id}/profile.json", run.profile)
    if endpoint is not None:
        recorder.json(f"attempts/{run.attempt_id}/endpoint.json",
                      endpoints.canonical(endpoint))


def _record_attempt(facts: _Facts, run: _Run, outcome: str) -> None:
    """One attempt, as the manifest lists it — passed or refused."""
    proof = getattr(facts, "proof", None)
    if proof is None:
        return
    proof.attempts.append({
        "id": run.attempt_id, "position": run.position,
        "stage": run.stage["type"], "profile": run.profile.get("name"),
        "attempt_no": run.attempt_no, "outcome": outcome,
        "gate": run.gate, "detail": run.detail,
        "start": run.start, "head": run.head_sha if outcome == "pass" else None,
        "changes": [list(change) for change in run.changes],
        "turns": run.turns, "tokens_in": run.tokens_in, "tokens_out": run.tokens_out,
        "usage": queue.usage_fact(run.usage) if run.usage else {},
        "report": (proof.reports.get(run.attempt_id) or {}).get("file")})


def _record_report(facts: _Facts, run: _Run, acceptance) -> None:
    """Keep one acceptance run's JUnit report, byte for byte as it was read."""
    proof = getattr(facts, "proof", None)
    if proof is None or acceptance.report is None:
        return
    name = f"junit/attempt-{run.attempt_id}.xml"
    proof.recorder.file(name, acceptance.report, attempt=run.attempt_id)
    proof.reports[run.attempt_id] = {
        **_report_fact(name, acceptance, run.head_sha), "attempt": run.attempt_id}


def _report_fact(name: str, acceptance, commit) -> dict:
    """One stored JUnit report as the manifest names it."""
    summary = acceptance.junit
    return {"file": name, "sha256": evidence.sha256(acceptance.report),
            "commit": commit, "exit_code": acceptance.exit_code,
            "summary": {"tests": summary.tests, "failures": summary.failures,
                        "errors": summary.errors, "skipped": summary.skipped}}


def _last_passed(facts: _Facts, stage_type: str):
    """The last attempt of a Stage type whose gate passed, or None."""
    return next((run for run in reversed(facts.runs)
                 if run.stage["type"] == stage_type), None)


def _manifest(proof: _Proof, identity: dict, outcome: str) -> dict:
    """The manifest's facts, from what this execution gathered.

    An execution that ended before it had facts — a lost transition, a clone
    that failed — still names itself and how it ended.
    """
    facts, checkout = proof.facts, proof.checkout
    manifest = {"package": dict(identity), "outcome": outcome,
                "sealed_at": time.time(), "spec": proof.spec or None,
                "environment": {"image": proof.image or None},
                "attempts": proof.attempts, "previous": None}
    if proof.stop is not None:
        manifest["stopped"] = dict(proof.stop)
    if facts is None:
        return manifest
    manifest["package"].update(project=getattr(facts.project, "slug", None),
                               project_id=identity.get("project"),
                               title=facts.task.get("title"))
    test, implementation = (_last_passed(facts, "test"),
                            _last_passed(facts, "implementation"))
    try:
        head = checkout.head()
    except CheckoutError:
        head = None
    cross = facts.matrix.get("cross") or {}
    manifest["commits"] = {
        "base": facts.base, "branch": checkout.branch, "head": head,
        "test": test.head_sha if test else None,
        "implementation": implementation.head_sha if implementation else None}
    record = getattr(facts, "decisions", None)
    if record:
        # The Decision Record every Worker of this execution was given: where
        # it is and what it hashed to at the base commit, so `verify` can read
        # the same file from the repository and compare.
        manifest["decisions"] = {"path": record["path"], "status": record["status"],
                                 "sha256": record["sha256"]}
    if cross.get("added"):
        # The commit the cross-check's tests were appended in, and the first
        # implementation commit they were red against.
        manifest["commits"]["crosscheck"] = cross.get("commit")
        manifest["commits"]["crosschecked"] = cross.get("against")
    strengthened = facts.matrix.get("strengthen") or {}
    if strengthened.get("added"):
        # The commit the Mutation Worker's tests were appended in. The
        # implementation commit stays the one the green run was made on: the
        # implementation Stage does not run again.
        manifest["commits"]["strengthen"] = strengthened.get("commit")
    _model_manifest(manifest, facts)
    _docs_manifest(manifest, facts)
    # A position is a Worker whose commit reached the branch; the report Stage
    # commits nothing and has none.
    manifest["positions"] = [
        {"stage": run.stage["type"], "position": run.position,
         "profile": run.profile.get("name"), "attempt": run.attempt_id,
         "paths": list(run.worker.get("paths") or ()),
         "start": run.start, "head": run.head_sha,
         "changes": [list(change) for change in run.changes]}
        for run in facts.runs if run.stage["type"] != "report"]
    # The red report is the passed test attempt's. With none passed, it is the
    # report the matrix and the criteria trace were built from — a refused
    # attempt's — so `verify` can build both again from what the package holds.
    red_from = (test.attempt_id if test else
                facts.matrix.get("red_attempt") or facts.matrix.get("criteria_attempt"))
    manifest["tests"] = {
        "red": proof.reports.get(red_from) if red_from else None,
        "green": (proof.reports.get(implementation.attempt_id)
                  if implementation else None),
        "matrix": _matrix_fact(facts),
        # The existing tests that failed on the base commit, were kept as they
        # were and pass after the implementation: repaired by this Task, by
        # name; None when no matrix was read. A package without the key was
        # sealed when every existing test had to be green before the Task, and
        # `verify` and the merge queue read it by that rule.
        "repaired": (matrix.repaired(facts.matrix["rows_read"])
                     if facts.matrix.get("rows_read") is not None else None),
        # The tests the passed test attempt retired, case by case, each with
        # the text it had on the base commit; None when it retired none.
        "retired": facts.matrix.get("retired") if test else None,
        # The proof run: how each retired test ended, unchanged, on the
        # implementation — of the last implementation attempt that had one,
        # passed or refused. None when the Task retired no test.
        "proof_run": facts.matrix.get("proof_run"),
        # The green run's repetitions, when the project asked for any.
        "repeats": facts.matrix.get("repeats"),
        # Which test proves which acceptance criterion, and the reports the
        # trace was read from.
        "criteria": _criteria_fact(facts),
        # What the tests execute and notice of the changed lines.
        "coverage": facts.matrix.get("coverage"),
        "mutation": facts.matrix.get("mutation"),
        # The Mutation Worker, when it ran: the score before and after, the
        # tests it appended, the mutants they kill — each with the report of
        # the run against it — and the mutants left. None when it did not run.
        "strengthen": facts.matrix.get("strengthen"),
        # The hidden suite's result, when the project asked for one.
        "holdout": facts.matrix.get("holdout"),
        # The project's whole suite on the base commit and on the
        # implementation, and the tests that passed before and not after.
        "regression": facts.matrix.get("regression"),
        # The cross-check, when the Task asked for one: the tests it added,
        # the files it appended them to, and what it rests each on.
        "crosscheck": ({key: value for key, value in cross.items() if key != "details"}
                       if cross else None),
        # What the Task's type had to prove: the suite before and after, the
        # public interface, a refactor's mutation score before, and the
        # protected paths the approval names against the ones changed.
        "suite": facts.matrix.get("suite"),
        "interface": facts.matrix.get("interface"),
        "refactor": facts.matrix.get("refactor"),
        "protected": facts.matrix.get("protected")}
    resolved = _settings_of(facts)
    try:
        frozen = _frozen(facts)
    except Exception:  # noqa: BLE001 — a lost connection must not lose the package
        frozen = None
    derived = (evidence.derived(proof.recorder.directory)
               if proof.recorder.available else {})
    manifest["gates"] = {
        "config": {"acceptance": facts.plan["acceptance"],
                   "acceptance_timeout": resolved.get("limits.acceptance_timeout"),
                   "limits": resolved.sandbox(),
                   "protected": list(facts.protected),
                   "permitted": list(facts.permitted),
                   "docs_protected": list(facts.docs_protected),
                   "frozen": frozen,
                   "max_new_skips": resolved.get("gates.green.max_new_skips"),
                   "parse": resolved.get("gates.parse"),
                   "checks": resolved.get("gates.checks"),
                   "settings": "config/settings.json",
                   "project": "config/project.json"},
        "verdicts": derived.get("verdicts", [])}
    manifest["environment"]["sandbox"] = create_argv(
        "<image>", "<name>", {}, Limits(**resolved.sandbox()))
    manifest["models"] = derived.get("models", [])
    manifest["instructions"] = derived.get("instructions", [])
    # Which model wrote the tests and which the implementation: the fact the
    # Success Report's line states, from the same attempts.
    manifest["authors"] = _authors(facts.runs)
    return manifest


def _seal(proof: _Proof, identity: dict, outcome: str):
    """Seal this execution's package; the seal, or None when there is none.

    The Task's commits go in as a bundle first, so they can be checked after
    the branch is gone. ``evidence.sealed`` is emitted after the seal and is
    therefore no entry of the package: it is the root's second home, in the
    events table, beside the pull request that names it.
    """
    recorder = proof.recorder
    correlation = {"project": identity.get("project"), "task": identity.get("task"),
                   "epoch": identity.get("epoch")}
    proof.closed = True
    if not recorder.available:
        debuglog.emit(COMPONENT, "evidence.unavailable", **correlation,
                      reason=recorder.reason)
        return None
    try:
        if proof.facts is not None and proof.checkout is not None:
            # Everything on the Task's branch since its base, under the
            # branch's own name; the base itself is the reader's repository's.
            span = f"{proof.facts.base}..{proof.checkout.branch}"
            recorder.bundle(lambda target: proof.checkout._run(
                "bundle", "create", str(target), span))
        proof.seal = recorder.seal(_manifest(proof, identity, outcome))
    except Exception as error:  # noqa: BLE001 — the Task's end is not the package's
        debuglog.untap(identity.get("task"), identity.get("epoch"))
        debuglog.emit(COMPONENT, "evidence.unavailable", **correlation,
                      reason=f"{type(error).__name__}: {error}")
        return None
    debuglog.emit(COMPONENT, "evidence.sealed", **correlation, outcome=outcome,
                  root=proof.seal.root, entries=proof.seal.entries,
                  lost=proof.seal.lost, signed=proof.seal.signed,
                  package=str(proof.seal.directory))
    return proof.seal


def _evidence_section(proof, identity: dict, outcome: str) -> str:
    """Seal the package and say so in the words the pull request carries."""
    if proof is None:
        return ""
    seal = _seal(proof, identity, outcome)
    return evidence.pull_section(seal, link=evidence.panel_link(identity["task"]),
                                 reason=proof.recorder.reason)


def _deployment_settings(deps) -> dict:
    """The deployment's own values for the settings it has a knob for.

    Two today: the retry budgets ``EngineSettings`` reads from ``.env``. A value
    the catalog would refuse — a budget of zero, or one above its bound — is
    read at the nearest bound, because a deployment that always ran must still
    run; the catalog's bounds are the same for a project either way.
    """
    values = {}
    for key, raw in (("retries.model", getattr(deps.engine, "retry_max_attempts", None)),
                     ("retries.infrastructure", getattr(deps.engine, "infra_retry_max", None))):
        if isinstance(raw, bool) or not isinstance(raw, int):
            continue
        entry = settings.entry_for(key)
        values[key] = max(entry.low, min(entry.high, raw))
    return values


def _resolve_settings(project, deps, correlation) -> settings.Resolved:
    """This execution's settings, read from the project file at the claim.

    The file is the statement, so it is read here and never
    from the queue's cache, and it is read once: what a human saves while the
    Task runs applies to the next execution, and the evidence of this one names
    one set of values. The event carries the keys the project changed — never a
    value, because a role's guidance is free text — and says when the file was
    absent or refused, in which case the catalog's defaults are what ran.
    """
    slug = getattr(project, "slug", "") or ""
    resolved, facts = projects.settings_for(slug, deployment=_deployment_settings(deps))
    debuglog.emit(COMPONENT, "scheduler.settings", **correlation,
                  overrides=sorted(resolved.overrides()), found=facts["found"],
                  refused=facts["refused"])
    return resolved


def _detect_skills(conn, task_id, correlation) -> None:
    """Ask the suggestion detector what this ended Task repeated.

    The detector reads the queue's own facts and writes nothing except through
    ``tomsquad_raise_suggestion``; promotion then offers
    a pattern open in two or more projects once, globally. A failure of either
    is one ``skills.detector_error`` event and nothing else — never a different
    outcome, a different pull request or an exception into the builder.
    """
    try:
        skill_detector.detect(conn, task_id)
        skill_detector.promote(conn)
    except Exception as error:
        # A detector that raised leaves its own transaction unusable; discard
        # it so the connection this carry holds stays well-formed.
        try:
            conn.rollback()
        except Exception:
            pass
        debuglog.emit(skill_detector.COMPONENT, "skills.detector_error",
                      **correlation, error=f"{type(error).__name__}: {error}")


def _abandoned(correlation, reason: str) -> str:
    """Record the loss and touch nothing else — no push, no pull request."""
    debuglog.emit(COMPONENT, "scheduler.abandoned", **correlation, reason=reason)
    return ABANDONED


# --- the lost lease ------------------------------------------------------------


def _check_lost_lease(deps, facts, boundary: str) -> None:
    """Stop at ``boundary`` when this execution's renewal was refused.

    The refusal is a fact about the Task Execution, not about one write: the
    heartbeat thread set this execution's signal when ``queue.heartbeat``
    answered False for its claimant and its claim epoch, so the Task belongs to
    someone else now. Abandoning at the next boundary — the dispatch of a Worker,
    the gate that would judge one, or the pause it waits at — is what stops an
    obsolete execution before it spends another model request, pushes a branch or
    writes a pull request.

    A Scheduler whose ``Deps`` carry no registry — a test that does not care
    about leases — checks nothing and behaves exactly as it did before.
    """
    signal = deps.lost_lease
    if signal is None:
        return
    task_id = facts.task["id"]
    epoch = facts.correlation["epoch"]
    if not signal.lost(task_id, epoch):
        return
    debuglog.emit(COMPONENT, "scheduler.lease_lost", **facts.correlation,
                  boundary=boundary)
    raise _Abandoned(f"lost lease at the {boundary} boundary")


# --- the Architecture Snapshot -------------------------------------------------
#
# A project that opted in through its project file keeps one
# Structurizr DSL workspace, and the Scheduler records what its starting commit
# held. The snapshot is taken here, at claim, from the Scheduler's own export of
# that commit — the same kind of export the repository map is rendered from,
# never a live tree and never a Sandbox — and it is evidence only: no claim, gate,
# retry, state or draft status reads it, and every failure is an event rather
# than an exception into `carry`. A project without the
# section is byte for byte unchanged.


def _starter_waiting(conn, project, checkout, base, docs, correlation) -> dict:
    """What this Task runs without until its project's starter pull request is merged.

    ``starter.at_claim`` over the Task's own starting commit: a project that
    never asked for one answers ``False`` for both without reading the tree.
    A failure to read is one ``scheduler.starter_error`` event and waits for
    nothing, so the Task runs exactly as it would have before starter pull
    requests existed; nothing here decides a gate, a retry or a state.
    """
    try:
        return starter.at_claim(
            conn, project.id, lambda prefix: checkout.paths_under(prefix, base), docs,
            _architecture_config(conn, project.id), correlation)
    except Exception as error:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            debuglog.emit(COMPONENT, "scheduler.starter_error", **correlation,
                          error=f"{type(error).__name__}: {error}")
        except Exception:
            pass
        return {"docs": False, "architecture": False}


def _architecture_config(conn, project_id) -> dict:
    """The project's architecture opt-in, as its row in the queue holds it.

    A project that has not opted in answers ``{"enabled": False, "path": None}``
    — the default the migration carries — and no snapshot is taken.
    """
    row = conn.execute(
        "SELECT architecture_enabled, architecture_path FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    conn.commit()
    if row is None:
        return {"enabled": False, "path": None}
    return {"enabled": bool(row[0]), "path": row[1]}


def _record_snapshot(conn, *, project_id, task_id, epoch, commit_sha, tree, config,
                     client=None) -> dict | None:
    """Record one Architecture Snapshot from an exported starting commit.

    The status is the tree's own, never a model's: ``absent`` when the workspace
    is not in the export, ``refused`` when the pre-screen names the size or a
    directive, ``invalid`` when the sealed service answers the parser's own
    message, ``unavailable`` when it cannot be reached, and ``valid`` when the
    normalised graph is recorded. The full DSL never travels inline — the pre-screen's
    own events carry it to a blob.
    """
    if not config.get("enabled") or not config.get("path"):
        return None
    path = config["path"]
    try:
        text = (Path(tree) / path).read_text(encoding="utf-8")
    except OSError:
        return _insert_snapshot(
            conn, project_id=project_id, task_id=task_id, epoch=epoch,
            commit_sha=commit_sha, status="absent", dsl_sha256=None, graph=None,
            errors=f"{path} is not in the starting commit", path=path)

    dsl_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    graph = None
    errors = None
    try:
        graph = architecture.parse(text, client or architecture.Client())
        status = "valid"
    except architecture.ArchitectureRefused as error:
        status, errors = "refused", str(error)
    except architecture.ArchitectureInvalid as error:
        status, errors = "invalid", str(error)
    except architecture.ArchitectureUnavailable as error:
        status, errors = "unavailable", str(error)
    return _insert_snapshot(
        conn, project_id=project_id, task_id=task_id, epoch=epoch,
        commit_sha=commit_sha, status=status, dsl_sha256=dsl_sha256,
        graph=graph.to_json() if graph is not None else None, errors=errors,
        path=path)


def _insert_snapshot(conn, *, project_id, task_id, epoch, commit_sha, status,
                     dsl_sha256, graph, errors, path=None) -> dict:
    """The one insert-only row, and the ``architecture.snapshot`` event.

    The record also carries the workspace ``path`` the project file named: the
    table has no such column — the path is the project's, not the row's — and
    the ``architecture-invalid`` Finding is on that path, so it travels with
    the record the facts hold.
    """
    row = conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " dsl_sha256, status, graph, errors)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, task_id, epoch, commit_sha, dsl_sha256, status,
         Jsonb(graph) if graph is not None else None, errors)).fetchone()
    conn.commit()
    record = {"id": row[0], "status": status, "commit_sha": commit_sha,
              "dsl_sha256": dsl_sha256, "graph": graph, "errors": errors,
              "path": path}
    try:
        debuglog.emit(
            architecture.COMPONENT, "architecture.snapshot",
            project=project_id, task=task_id, epoch=epoch, status=status,
            commit=commit_sha, dsl_sha256=dsl_sha256,
            elements=len(graph["elements"]) if graph else 0,
            relationships=len(graph["relationships"]) if graph else 0)
    except Exception:
        pass  # instrumentation never raises into its caller
    return record


def _snapshot_error(conn, facts, error) -> None:
    """One ``scheduler.snapshot_error`` event and no row.

    A failed statement leaves this carry's transaction unusable; discard it so
    the connection stays well-formed, exactly as the detector does. Nothing here
    may raise into ``carry`` or change its outcome.
    """
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        debuglog.emit(COMPONENT, "scheduler.snapshot_error", **facts.correlation,
                      error=f"{type(error).__name__}: {error}")
    except Exception:
        pass


def _claim_snapshots(conn, facts, checkout) -> None:
    """Both claim-time snapshots, from **one** export of the starting commit.

    The Architecture Snapshot and the Code-Graph Snapshot are facts about
    the same commit, so they are read from the same ``_tree(checkout, facts.base)``
    export: one export per claim, never a second one, and never a live checkout.
    Each records its own row and each failure is its own event, so one snapshot
    failing leaves the other's row and this Task's outcome exactly as they were.
    """
    try:
        with _tree(checkout, facts.base) as tree:
            facts.snapshot = _snapshot(conn, facts, checkout, tree=tree)
            facts.codegraph = _codegraph_snapshot(conn, facts, tree)
            facts.decisions = _decision_record(conn, facts, tree)
    except Exception as error:
        _snapshot_error(conn, facts, error)


def _decision_record(conn, facts, tree) -> dict | None:
    """The project's Decision Record at the commit this Task starts from.

    Read from the claim's own export, so a Worker is given the decisions of
    exactly the code it works on — never today's default branch, never another
    execution's. A project that keeps no record answers ``None`` and nothing
    changes for it. What was read goes into the Evidence Package — the facts
    and, for a valid record, the text every briefing carried — and into one
    ``decisions.read`` event. Nothing here may raise into ``carry`` or change
    its outcome: a failure is one ``scheduler.snapshot_error`` event and no
    record, exactly like the two snapshots beside it.
    """
    try:
        opt_in = decision_store.config(conn, facts.project.id)
        if opt_in is None:
            return None
        record = decisions.read(tree, opt_in["path"], expected=opt_in["expected"])
        recorder = _recorder(facts)
        recorder.json("config/decisions.json", decisions.facts(record))
        if record["status"] == decisions.VALID:
            recorder.file("config/decisions.md", record["text"])
        debuglog.emit(decision_store.COMPONENT, "decisions.read",
                      **facts.correlation, commit=facts.base,
                      path=record["path"], status=record["status"],
                      sha256=record["sha256"], entries=len(record["entries"]),
                      broken=list(record["broken"]),
                      unlinked=list(record["unlinked"]))
        return record
    except Exception as error:
        _snapshot_error(conn, facts, error)
        return None


def _decisions_pull_section(facts) -> str:
    """The Decision Record the Workers were given, as the pull request names it.

    The path and the sha256 of exactly the text every Worker's briefing carried,
    read at the base commit — the reviewer can open that file at that commit and
    see what the Workers decided inside, and ``verify`` compares the same hash.
    A project that keeps no record adds nothing; a record that was absent or
    could not be read says so, because "no record" and "a record nobody got"
    are different facts.
    """
    record = getattr(facts, "decisions", None)
    if not record:
        return ""
    path, base = record["path"], str(getattr(facts, "base", "") or "")
    at = f" at base commit {base}" if base else ""
    if record["status"] == decisions.VALID:
        line = (f"- `{path}`{at}, sha256 `{record['sha256']}`,"
                f" {len(record['entries'])} entries")
        if record["broken"]:
            line += ("; links that name no file: "
                     + ", ".join(f"`{link}`" for link in record["broken"]))
    elif record["status"] == decisions.ABSENT:
        line = f"- `{path}`{at}: the commit holds no such file"
    else:
        line = f"- `{path}`{at}: not read — {record.get('error') or 'invalid'}"
    return ("\n\nDecision Record given to every Worker of this Task:\n\n"
            + line + "\n")


def _snapshot(conn, facts, checkout, tree=None) -> dict | None:
    """Take the Architecture Snapshot of the Task's starting commit.

    The config is read from the queue, the export is the Scheduler's own export
    of ``facts.base`` — the one :func:`_claim_snapshots` already opened, handed in
    as ``tree``, or one of its own when it is called alone — and nothing here may
    raise into ``carry`` or change its outcome: any failure is one
    ``scheduler.snapshot_error`` event and no row.
    """
    try:
        opt_in = _architecture_config(conn, facts.project.id)
        if not opt_in.get("enabled") or not opt_in.get("path"):
            return None
        if (getattr(facts, "starter", None) or {}).get("architecture"):
            return None  # the starter pull request is not merged: no model yet
        if tree is not None:
            return _record_snapshot(
                conn, project_id=facts.project.id, task_id=facts.task["id"],
                epoch=facts.correlation["epoch"], commit_sha=facts.base,
                tree=tree, config=opt_in)
        with _tree(checkout, facts.base) as exported:
            return _record_snapshot(
                conn, project_id=facts.project.id, task_id=facts.task["id"],
                epoch=facts.correlation["epoch"], commit_sha=facts.base,
                tree=exported, config=opt_in)
    except Exception as error:
        _snapshot_error(conn, facts, error)
        return None


def _codegraph_snapshot(conn, facts, tree) -> dict | None:
    """Record this execution's Code-Graph Snapshot from the claim's own export.

    One insert-only row per claim, from the export
    :func:`_claim_snapshots` already holds, with the status its own facts decided
    — a missing or unreadable export is ``unavailable`` before ``prescreen`` runs,
    a refusal is ``refused`` with its reason, a readable tree with no element is
    ``absent``, an extraction that raises is ``invalid``, and anything extracted
    is ``valid``. The record kept on the facts is the row's id and never its
    bytes. Nothing here may raise into ``carry``: a failure is one
    ``scheduler.snapshot_error`` event and no row, exactly like the Architecture Snapshot's.
    """
    try:
        snapshot_id = codegraph_store.record(
            conn, project=facts.project.id, task=facts.task["id"],
            epoch=facts.correlation["epoch"], commit=facts.base, tree=tree)
    except Exception as error:
        _snapshot_error(conn, facts, error)
        return None
    return {"id": snapshot_id}


def _architecture_excerpt(facts, run) -> str | None:
    """The Architecture Excerpt this Worker's briefing carries.

    Only a **valid** snapshot of this Task execution supplies one: every other
    status — ``invalid``, ``refused``, ``absent``, ``unavailable`` — and a Task
    whose project has not opted in pass ``None``, so the Worker's briefing is
    byte for byte the one it always was. The graph is read from the
    record stored on the facts, never from the queue, the service or a
    repository, and the Worker's own paths are what ``architecture.excerpt``
    matches against.

    ``getattr`` rather than ``facts.snapshot``: a caller that builds a smaller
    stand-in (the ``_dispatch`` test) simply carries no snapshot, and gets no
    excerpt. Nothing here can raise into the Scheduler, change a path, a gate,
    a frozen set, the Sandbox or the Acceptance Command.
    """
    snapshot = getattr(facts, "snapshot", None)
    if not isinstance(snapshot, dict) or snapshot.get("status") != "valid":
        return None
    if not snapshot.get("graph"):
        return None
    graph = architecture.Graph.from_json(snapshot["graph"])
    return architecture.excerpt(graph, run.worker.get("paths") or ())


def _code_neighbourhood(facts, run) -> str:
    """The code-neighbourhood block this Worker's briefing carries.

    Only a **valid** Code-Graph Snapshot of
    this Task execution supplies one. The status is read with
    ``codegraph_store.for_task`` — this execution's own row, by task and epoch,
    never another's and never the bytes — and only a ``valid`` row's document is
    then read, once, through ``codegraph_store.document``. ``absent``,
    ``refused``, ``unavailable`` and ``invalid`` answer ``""``, and so does an
    execution whose claim recorded no snapshot at all, which does not ask the
    queue: the briefing is then byte for byte the one it always was.

    A ``valid`` row whose document is missing or does not match its own hash is
    **not** "absent": it is one ``scheduler.snapshot_error`` health event, and
    still no block. Nothing here may raise into the Scheduler or change a path,
    a gate, a frozen set, the Sandbox or the Acceptance Command — the block is
    text ``codegraph.excerpt`` rendered, capped and scanned, and nothing else.
    Both store reads commit this execution's connection, as ``_frozen`` does.

    ``getattr`` rather than ``facts.codegraph``: a caller that builds a smaller
    stand-in simply carries no snapshot, and gets no block.
    """
    record = getattr(facts, "codegraph", None)
    if not isinstance(record, dict) or record.get("id") is None:
        return ""
    conn = facts.connection
    try:
        document = _codegraph_document(facts)
        if document is None:
            return ""
        return codegraph.excerpt(
            document, run.worker.get("paths") or (),
            correlation={**facts.correlation, "attempt": run.attempt_id})
    except Exception as error:
        _snapshot_error(conn, facts, error)
        return ""


def _codegraph_document(facts) -> dict | None:
    """This execution's **valid** Code-Graph Snapshot document, or None.

    The one read of the stored document in the Scheduler, shared by the
    briefing's block and the ``codegraph-dependents`` Finding:
    the status comes from ``codegraph_store.for_task`` — this execution's own
    row, by task and epoch — and only a ``valid`` row's bytes are then read
    through ``codegraph_store.document``. Every other status, and no row, is
    None. A ``valid`` row that holds no document raises ``LookupError`` and a
    tampered one raises the store's own error: the caller owns the health
    event, because what an unreadable record costs differs by caller and is
    never a verdict.
    """
    conn = facts.connection
    row = codegraph_store.for_task(conn, facts.task["id"],
                                   facts.correlation["epoch"])
    if row is None or row.get("status") != "valid":
        return None
    document = codegraph_store.document(conn, row["id"])
    if document is None:
        raise LookupError(
            f"code-graph snapshot {row['id']} is valid and holds no document")
    return document


def _position(conn, claim, project, deps, checkout, facts, stage, worker, *,
              first_attempt: int = 0, after_crosscheck: bool = False,
              once: bool = False) -> None:
    """Run one Worker position as a loop of attempts.

    ``start`` is read once, and every attempt begins with ``reset_to(start)``:
    a failed attempt's commit is discarded and never pushed, so nothing it
    changed escapes the gate that refused it. A model failure spends
    ``retry_max_attempts``; an infrastructure failure spends
    ``infra_retry_max`` and never the model budget. Exhausting either ends the
    Task in its one draft pull request.

    The human's control row is read *before every attempt*. A
    paused or stopped project starts no Worker — and the pause is observed here,
    at the boundary, so a Worker already running is never interrupted: it
    finishes, its gate judges what it produced, and only the next attempt waits.

    The execution's own lost-lease signal is read at the same boundary: an
    execution whose renewals are being refused starts no further attempt.

    The attempt itself runs through ``agentctl/attempt.py``, which reads
    the same signal at its own dispatch and gate boundaries. What stays here is
    everything that is the Scheduler's and not an attempt's: the budgets, the
    retry, the Failure Report the next attempt reads, the push of a passing
    Stage, and the Task's fate.

    ``once`` makes the position one attempt and no more, whatever its end: the
    Mutation Worker's round, which no failure of its own repeats.
    """
    task = facts.task
    task_id = task["id"]
    epoch = claim.epoch
    claimant = task["claimed_by"]
    stage_type = stage["type"]

    start = checkout.head()
    # The Agent Profile with this project's own bounds for it on top.
    # The row an attempt writes pins this resolved profile, so
    # the evidence names the bounds the Worker actually ran under.
    profile = _settings_of(facts).profile(select_by_name(worker["profile"]))
    # The Worker skills this attempt carries are the versions the claim
    # pinned — resolved once, against the queue, when the Task was taken — and
    # never today's active set. The pins are read from the Task's own build
    # state, once for this position and before the first attempt, so every
    # retry of the position loads the same record. They are text in the briefing
    # and they change nothing else: not a path, a tool, a gate, the Sandbox or
    # the Acceptance.
    skill_set = _load_skills(conn, queue.claim_skill_pins(conn, task_id),
                             project.id, stage_type, facts.correlation)
    budgets = {"model": _settings_of(facts).get("retries.model"),
               "infra": _settings_of(facts).get("retries.infrastructure")}
    ceiling = _settings_of(facts).get("limits.task_tokens")
    spent = {"model": 0, "infra": 0}
    # The round after a cross-check is the same Worker position once more: its
    # attempts are numbered on from the ones the position already has.
    attempt_no = first_attempt
    previous = None      # the Failure Report the next model retry reads
    previous_stat = None  # and the diff stat of the change it refused

    while True:
        # The human's control row is read *before every attempt*.
        # The pause is observed here, at the boundary between two Workers, so a
        # Worker already running is never interrupted: it finishes, its gate
        # judges what it produced, and only the next attempt waits.
        # The human's stop is read at the same boundary, and while a pause
        # holds the execution here: the attempt that would have run is recorded
        # as an infrastructure outcome, and the execution ends.
        request = _wait_for_running(conn, project, deps, facts, stage, worker)
        if request is not None:
            raise _stopped_attempt(
                conn, deps, facts, request, stage=stage, worker=worker,
                profile=profile, start=start, attempt_no=attempt_no + 1,
                after_crosscheck=after_crosscheck)
        attempt_no += 1
        started = deps.clock()
        checkout.reset_to(start)
        # The model id this attempt records is the one the profile's
        # Endpoint Settings resolve to when the attempt *starts*,
        # never the deployment's. The loop resolves again before every request,
        # so the attempt itself may still be served by more than one model.
        endpoint = _endpoint_now(deps, profile, _settings_of(facts))
        model_id = endpoint.model if endpoint is not None else deps.model_id
        attempt_id = queue.start_attempt(
            conn, task_id=task_id, epoch=epoch, stage_id=stage["id"],
            worker_id=worker["id"], attempt_no=attempt_no, base_sha=start,
            model_id=model_id,
            # The instructions this attempt runs under, pinned on the
            # row it writes and named in the briefing it renders.
            profile=profile)
        if deps.in_flight is not None:
            # The heartbeat's in_flight entry names where this Worker is,
            # written at the moment the attempt starts.
            deps.in_flight(project=project, task=task_id, stage=stage_type,
                           worker=worker["ordinal"], attempt=attempt_no)

        run = _Run(stage=stage, worker=worker, profile=profile,
                   attempt_id=attempt_id, start=start, attempt_no=attempt_no,
                   previous=previous, previous_stat=previous_stat,
                   counts=dict(spent), skills=skill_set,
                   after_crosscheck=after_crosscheck, model_id=model_id)
        correlation = {**facts.correlation, "attempt": attempt_id}
        failure = ""
        _record_attempt_start(facts, run, endpoint)

        try:
            if stage_type == DOCS_KIND and (getattr(facts, "starter", None)
                                            or {}).get("docs"):
                # A Docs Task of a project whose documentation waits for its
                # starter pull request: refused before any model is asked.
                _docs_wait(facts, run)
            if stage_type == "implementation" and _unchanged_suite(facts):
                # A Task that must leave the suite as green as it found it
                # needs a suite that is green to begin with. Read before any
                # model is asked: a red base is nobody's work to fix here.
                _suite_before(facts, run, checkout, project)
            # One attempt, through the one seam. The request states what
            # this position runs with, the hooks lend it the Scheduler's own
            # Checkout, its model client and its watchdog, and the gate policy
            # below is the one that judges what came back.
            # The lost-lease signal rides in the request: the seam reads it
            # at the dispatch boundary and again before any gate judges.
            request = _attempt_request(run, facts, checkout, project, deps,
                                       endpoint, stage, worker)
            result = attempt.run_attempt(
                request, hooks=_attempt_hooks(run, facts, checkout, deps))
            run.duration = f"{deps.clock() - started:.1f}s"
            run.turns = result.turns
            run.tokens_in = result.tokens_in
            run.tokens_out = result.tokens_out
            run.usage = result.usage
            run.changes = list(result.changed_paths)
            run.missing_programs = result.missing_programs
            # The Acceptance Command's exit code and test counts are the gate
            # policy's own — it is the code that ran it — and the seam reports
            # the same facts on the result for a caller that has no policy.
            run.head_sha = checkout.head()
            if result.verdict != attempt.PASS:
                # A refused gate or a Worker that stopped before it finished:
                # both spend the model budget, and the gate policy has already
                # recorded its own gate and detail for a refusal.
                failure = "model"
                if result.stop_reason != attempt.DONE:
                    run.gate = result.verdict
                    run.detail = attempt.stop_detail(
                        result.stop_reason, getattr(result, "stall_kind", ""))
            else:
                if stage_type in ("test", "implementation", CROSSCHECK, STRENGTHEN,
                                  MODEL_KIND, DOCS_REFRESH):
                    # The commit about to be pushed, on the queue's record as it
                    # stands now.
                    _frozen_now(checkout, facts, run)
                if stage_type == "implementation":
                    # The advisory Findings of the attempt this gate
                    # accepted. It runs after the gate and it can change nothing
                    # the gate decided.
                    _scan_findings(checkout, facts, run)
        except PushRejected:
            # This builder lost the Task; it is not a retryable failure.
            raise
        except (gates.StageFailure, UnsafeOutput, ModelError) as error:
            failure = "model"
            _spent(run, error)
            _classify(run, error)
            run.head_sha = checkout.head()
        except (InfraError, EndpointRefused, SandboxError, CheckoutError) as error:
            failure = "infra"
            run.infra = True
            _spent(run, error)
            if isinstance(error, EndpointRefused):
                # A refused endpoint is configuration, never a model
                # failure. It spends the infrastructure budget, and
                # the attempt records the gate `config` with a reason naming the
                # profile and the refusal — a key variable's *name*, never a
                # value. Exhausting the budget ends the Task like any other
                # infrastructure exhaustion.
                run.gate = "config"
                run.detail = _config_reason(error, run.profile["name"])
                # What the next attempt would meet unchanged ends the
                # position now; a fixed endpoint is a human's requeue away.
                run.final = run.final or _refusal_is_final(error)
                debuglog.emit(COMPONENT, "scheduler.endpoint_refused",
                              **correlation, profile=run.profile["name"],
                              reason=error.reason)
            else:
                run.gate = "infra"
                run.detail = f"{type(error).__name__}: {error}"
            run.head_sha = checkout.head()

        facts.tokens = getattr(facts, "tokens", 0) + run.tokens_in + run.tokens_out
        # The message gate. What the Worker left is recorded whatever
        # the attempt's fate; a note is passed on only from an attempt that
        # passed, and only when the scan found nothing in it.
        _record_messages(conn, facts, run, passed=not failure)
        if not failure:
            # The attempt passed its gates; keep it and move to the next position.
            run.head_sha = checkout.head()
            _finish(conn, run, head=run.head_sha)
            facts.runs.append(run)
            _record_attempt(facts, run, "pass")
            if _is_reviewer(run):
                # A review is one attempt whose whole product is its note.
                # It pushes nothing (the report Stage commits nothing anyway),
                # and the Reporter that follows is the Stage's other Worker.
                _review_event(run, correlation)
            elif stage_type in ("test", "implementation", DOCS_KIND, CROSSCHECK,
                                STRENGTHEN, MODEL_KIND, DOCS_REFRESH):
                # A Stage whose commit is part of the Task's product reaches the
                # branch as soon as its gate passes; the report Stage commits
                # nothing, and a docs Stage's unit is the whole product.
                if not queue.heartbeat(conn, task_id, claimant, epoch,
                                       deps.engine.lease_seconds):
                    raise _Abandoned("heartbeat")
                try:
                    checkout.push()
                except PushRejected as rejected:
                    # The remote refused the compare-and-set: this builder does
                    # not own the Task's branch. A push refusal is never a
                    # retryable failure — it abandons.
                    raise _Abandoned(f"push: {rejected}") from None
            debuglog.emit(COMPONENT, "scheduler.position", **correlation,
                          position=run.position, stage=stage_type,
                          worker=worker["ordinal"], outcome="pass")
            return

        # A refused attempt: its changes are evidence, and its commit is
        # discarded by the next attempt's reset_to(start) — never pushed.
        run.head_sha = checkout.head()
        if _is_reviewer(run):
            # The reviewer's failure is its own and nothing more.
            # It is recorded as this attempt's outcome — a model or an
            # infrastructure failure, with no retry and no budget spent — and the
            # position ends there, so the Reporter after it runs exactly as it
            # would have and the Task's verdict, state, retry budget and draft
            # status are untouched. A reviewer that failed leaves the empty note
            # it had — its words are a review of work that never passed — and
            # the section says the review failed, and why.
            run.review_note = ""
            facts.review_failure = _failed_review(run, correlation)
            _record_failure(conn, checkout, run, correlation,
                            outcome="fail" if failure == "model" else "infra_error",
                            facts=facts)
            debuglog.emit(COMPONENT, "reviewer.failed", **correlation,
                          position=run.position, budget_kind=failure,
                          reason=f"{run.gate}: {run.detail}")
            _review_event(run, correlation)
            return
        spent[failure] += 1
        # A refusal no further attempt can change ends the position at once,
        # and so does the one attempt of a position that is run once.
        exhausted = spent[failure] >= budgets[failure] or run.final or once
        if exhausted:
            run.budget = failure
            run.counts = dict(spent)
        elif ceiling is not None and facts.tokens >= ceiling:
            # The project's token ceiling (`limits.task_tokens`). A
            # refused attempt is not retried once the execution has spent it —
            # the Task ends in its one draft pull request like any other
            # exhausted budget, and the report names the ceiling and the spend.
            exhausted = True
            run.budget = "tokens"
            run.counts = {**spent, "tokens": facts.tokens, "ceiling": ceiling}

        # The row is written once the position's fate is known, so a refused
        # attempt's own evidence says which budget ran out.
        _record_failure(conn, checkout, run, correlation,
                        outcome="fail" if failure == "model" else "infra_error",
                        facts=facts)
        debuglog.emit(COMPONENT,
                      "attempt.exhausted" if exhausted else "attempt.retrying",
                      **correlation, position=run.position, budget_kind=failure,
                      attempt_no=attempt_no,
                      attempts=spent[failure] if exhausted else budgets[failure],
                      reason=f"{run.gate}: {run.detail}")
        if exhausted:
            raise _Refused(run) from None

        # Only a model failure's report is context for the next attempt; an
        # infrastructure failure judged no work. The text is the one
        # `_record_failure` just scanned and stored, so what re-enters a
        # prompt is what the queue holds — never the raw model text.
        previous = run.failure_text if failure == "model" else None
        previous_stat = run.diff_stat if failure == "model" else None


def _endpoint_now(deps, profile, resolved=None):
    """The endpoint this profile's next request uses, or None.

    ``None`` means this Scheduler was built without a resolver — a test that
    does not care about Endpoint Settings — in which case the deployment's own
    client and model id serve exactly as they always did.
    """
    if deps.endpoints is None:
        return None
    return _role_model(deps.endpoints.resolve(profile["name"]), profile, resolved)


def _role_model(endpoint, profile, resolved):
    """The endpoint with this project's model for the role, when it names one.

    ``roles.<profile>.model`` changes **which model** the profile's endpoint is
    asked for and nothing else: the provider, the address, the key variable and
    the declared locality are the Endpoint Settings' own, so the remote-source consent is
    judged on the same host as before and a project cannot reach a provider the
    human did not configure.
    """
    if endpoint is None or resolved is None:
        return endpoint
    model = resolved.role(profile.get("name", "")).get("model")
    return dataclasses.replace(endpoint, model=model) if model else endpoint


def _locality_refusal(endpoint, project, profile) -> str | None:
    """Why this endpoint may not carry this project's source, or ``None``.

    A project file may carry ``allow_remote_source: true`` and
    absent means no. The refusal names the project, the profile and the
    endpoint's host, and it is raised as an :class:`EndpointRefused` — so this
    is a *configuration* failure with the gate ``config``, it spends the
    infrastructure budget and never the model budget, and no request is built
    or sent. A declared-local endpoint is never refused; an **undeclared**
    locality is a refusal too, never an assumption of ``local``.
    The host is read through
    :func:`agentctl.endpoints.endpoint_host`, so userinfo and port stay out.
    """
    locality = getattr(endpoint, "locality", None)
    if locality == endpoints.LOCALITY_LOCAL:
        return None
    slug = getattr(project, "slug", "") or ""
    host = endpoints.endpoint_host(endpoint) or "its endpoint"
    if locality is None:
        return (f"the endpoint's locality is undeclared: profile {profile},"
                f" project {slug}, host {host} — an undeclared locality is a"
                f" configuration refusal, never assumed local")
    if projects.allows_remote_source(slug):
        return None
    return (f"project {slug} has not allowed a remote source: profile"
            f" {profile} would send Target Project source to {host}, and the"
            f" project file carries no allow_remote_source: true")


def _endpoint_for(deps, profile, project=None, resolved=None):
    """``run_worker``'s ``endpoint_for``: re-resolved before every request.

    A profile's Endpoint Settings are re-resolved before every model request,
    and the remote-source consent is checked on the same snapshot: a save that points a
    profile at a remote endpoint mid-attempt is refused at the next request
    rather than slipping past a check made only when the attempt began. The
    loop calls this once per turn, before it builds a request, so a refusal
    means nothing is sent.
    """
    if deps.endpoints is None:
        return None
    name = profile["name"]

    def resolve():
        endpoint = _role_model(deps.endpoints.resolve(name), profile, resolved)
        if endpoint is not None:
            reason = _locality_refusal(endpoint, project, name)
            if reason is not None:
                raise EndpointRefused("locality", reason)
        return endpoint

    return resolve


def _wait_for_running(conn, project, deps, facts, stage, worker) -> dict | None:
    """Wait at the Worker boundary while the human has this project paused.

    Returns the human's granted stop request for this execution, or None. It
    is read before the pause and on every poll of it, so a paused execution the
    human then stops ends without resuming — nobody pays for an attempt to
    find out it was not wanted.

    The row is read fresh through ``deps.paused`` — the panel's callable, which
    is ``control.desired() != "running"`` — so the wait ends the moment
    the human starts the project again. Nothing here touches the Worker, the
    Sandbox or the Task's lease: the carry's own heartbeat keeps the claim alive
    for as long as the Scheduler legitimately holds it.

    The execution's lost-lease signal is read here too, before the wait and
    on every poll of it. A human pause is not a termination — a Worker already
    running finishes, and a paused execution waits — but an execution
    whose lease renewals are being refused must not hold its slot at this
    boundary until the human happens to resume the project.
    """
    _check_lost_lease(deps, facts, "pause")
    request = _pending_stop(conn, facts)
    if request is not None:
        return request
    paused = deps.paused(project.id)
    if not paused:
        return None
    debuglog.emit(COMPONENT, "builder.paused_at_boundary", **facts.correlation,
                  position=f"{stage['ordinal']}.{worker['ordinal']}",
                  stage=stage["type"], worker=worker["ordinal"])
    while paused:
        time.sleep(control.POLL_SECONDS)
        _check_lost_lease(deps, facts, "pause")
        request = _pending_stop(conn, facts)
        if request is not None:
            return request
        paused = deps.paused(project.id)
    return None


# --- the human's stop ------------------------------------------------------------
#
# A claimed or building Task is ended by the human only through a stop request
# bound to its claim epoch (``queue.request_stop``). The Scheduler reads it at a
# Worker boundary — before an attempt, while a pause holds one, before the
# holdout Worker, and after the last Worker before the pull request — and never
# inside a Worker's turn: what runs, finishes, and its gate judges it. Then the
# execution ends: the Task is `cancelled` with no pull request, the attempt
# that never ran is an infrastructure outcome, and the Evidence Package is
# sealed with who stopped it before what.


def _pending_stop(conn, facts) -> dict | None:
    """This execution's granted, unhonoured stop request, or None.

    A caller that built its own facts without a connection to the queue has
    nothing to read and is never stopped.
    """
    epoch = facts.correlation.get("epoch")
    if conn is None or epoch is None:
        return None
    return queue.pending_stop(conn, facts.task["id"], epoch)


def _stop_detail(request: dict, before: str) -> str:
    """The one sentence every record of the stop carries."""
    return f"{request.get('requested_by')} asked to stop the Task before {before}"


def _stopped_attempt(conn, deps, facts, request, *, stage, worker, profile, start,
                     attempt_no, after_crosscheck=False, before=None) -> _Stopped:
    """Record the attempt a stop kept from running; the exception that ends it.

    The row is an infrastructure outcome — ``infra_error`` with the gate
    ``stopped`` — with no turn, no token, no gate verdict and no Failure Report,
    because no Worker ran: no retry is spent on it, no later attempt reads it,
    and no rule over model failures counts it. The model id is the one the
    attempt would have started under, as every attempt row names one.
    """
    task_id = facts.task["id"]
    epoch = facts.correlation["epoch"]
    try:
        endpoint = _endpoint_now(deps, profile, _settings_of(facts))
    except Exception:  # noqa: BLE001 — the endpoint is not why this ends
        endpoint = None
    attempt_id = queue.start_attempt(
        conn, task_id=task_id, epoch=epoch, stage_id=stage.get("id"),
        worker_id=worker.get("id"), attempt_no=attempt_no, base_sha=start,
        model_id=endpoint.model if endpoint is not None else deps.model_id,
        profile=profile)
    run = _Run(stage=stage, worker=worker, profile=profile, attempt_id=attempt_id,
               start=start, attempt_no=attempt_no, infra=True,
               after_crosscheck=after_crosscheck)
    before = before or (f"Worker {run.position} ({stage['type']},"
                        f" profile {profile.get('name')})")
    run.gate, run.detail = queue.STOP_GATE, _stop_detail(request, before)
    run.head_sha = start
    queue.finish_attempt(
        conn, attempt_id, outcome="infra_error", reason=f"{run.gate}: {run.detail}",
        head_sha=start, tokens_in=0, tokens_out=0, turns=0,
        evidence={"stopped": {"request": request["id"],
                              "requested_by": request.get("requested_by"),
                              "before": before}})
    _record_attempt(facts, run, "infra_error")
    return _Stopped(request, before, attempt_id)


def _stop(conn, claim, checkout, facts, stopped: _Stopped) -> str:
    """End the execution the human stopped: `cancelled`, sealed, no pull request.

    No Failure Report is committed: it exists to travel with a pull request and
    to brief the next attempt, and a stopped Task has neither — `cancelled` is
    final. The record is the event below, the Task's reason, the request row
    and the sealed Evidence Package, whose manifest names the request.
    """
    task_id = facts.task["id"]
    request = stopped.request
    reason = f"{queue.STOP_GATE}: {_stop_detail(request, stopped.before)}"
    stop = {"request": request["id"], "requested_by": request.get("requested_by"),
            "requested_at": (request["requested_at"].isoformat()
                             if hasattr(request.get("requested_at"), "isoformat")
                             else request.get("requested_at")),
            "before": stopped.before, "attempt": stopped.attempt}
    # Emitted before the seal, so the package's own log holds it.
    debuglog.emit(COMPONENT, "scheduler.stopped", **facts.correlation, **stop)
    if not queue.stop(conn, task_id, claimant=facts.task["claimed_by"],
                      epoch=claim.epoch, request_id=request["id"],
                      before=stopped.before, reason=reason,
                      attempt_id=stopped.attempt):
        raise _Abandoned("stop: transition to cancelled")
    proof = facts.proof
    if proof is not None:
        proof.stop = stop
        _seal(proof, facts.correlation, CANCELLED)
    debuglog.emit(COMPONENT, "scheduler.cancelled", **facts.correlation,
                  reason=reason, branch=checkout.branch)
    return CANCELLED


def _spent(run: _Run, error: Exception) -> None:
    """Keep what an attempt that raised had spent, and what its endpoint said.

    The loop leaves ``partial`` on an exception a request ended in: the turns
    and the tokens of the requests answered before it. They are written on the
    attempt row like any other attempt's, so the row, the cost and the Task
    view add up to the ``model.response`` events. An exception that came from
    an HTTP status also names it, the body and the request's shape.
    """
    partial = getattr(error, "partial", None)
    if partial is not None:
        run.turns = partial.turns
        run.tokens_in = partial.tokens_in
        run.tokens_out = partial.tokens_out
        run.usage = dict(partial.usage or {})
    status = getattr(error, "status", None)
    if status is not None:
        run.endpoint = {"status": status,
                        "body": getattr(error, "body", "") or "",
                        "shape": getattr(error, "request", None) or {}}


def _endpoint_lines(run: _Run) -> list:
    """What the endpoint answered, as the Failure Report's own lines."""
    if not run.endpoint:
        return []
    return [f"endpoint status: {run.endpoint['status']}",
            f"endpoint body: {run.endpoint['body'] or '(empty)'}",
            f"request: {_shape_line(run.endpoint['shape'])}"]


def _shape_line(shape: dict) -> str:
    """One request's shape in a sentence: counts, the roles, the last calls."""
    if not shape:
        return "(not recorded)"
    messages = shape.get("messages") or []
    line = (f"model {shape.get('model')}, {len(messages)} messages,"
            f" {shape.get('chars')} chars, {shape.get('tools')} tools,"
            f" parameters {', '.join(shape.get('parameters') or ()) or 'none'};"
            f" roles: {' '.join(str(role) for role in shape.get('roles') or ())}")
    tail = []
    for entry in messages[-SHAPE_TAIL:]:
        words = f"{entry.get('role')}({entry.get('chars')}"
        if entry.get("tool_calls"):
            words += f", calls {' '.join(map(str, entry['tool_calls']))}"
        if entry.get("tool_call_id"):
            words += f", answers {entry['tool_call_id']}"
        tail.append(words + ")")
    return f"{line}; last: {' '.join(tail)}" if tail else line


def _classify(run: _Run, error: Exception) -> None:
    """Record a model failure's gate and detail on the attempt."""
    if isinstance(error, gates.StageFailure):
        run.gate = error.facts.get("gate", "gate")
        run.detail = error.facts.get("detail", str(error))
        # Keep the gate's own facts. Later gates have only a name and a
        # detail; the size gate also carries the limit, the count and the ten
        # paths it recorded, and the Failure Report names them as it saw them.
        run.gate_facts = dict(error.facts)
    elif isinstance(error, UnsafeOutput):
        run.gate, run.detail = "unsafe", str(error)
    else:
        run.gate, run.detail = "model", str(error)


#: The refusals no second attempt can change: the next one resolves the same
#: endpoint and meets the same key, model, parameter and locality.
FINAL_REFUSALS = ("key", "auth", "model", "parameter", "locality")


def _refusal_is_final(error) -> bool:
    """Whether a refused endpoint ends the position at its first attempt.

    A window too small for the *first* request is final too: that request is
    the system prompt, the briefing and the tools, and the next attempt sends
    them again with a Failure Report on top. A history that grew on a later
    turn is that attempt's path, and a provider's own "prompt is too long"
    names no turn — both are tried again from the infrastructure budget.
    """
    reason = getattr(error, "reason", "")
    if reason in FINAL_REFUSALS:
        return True
    return reason == "context" and getattr(error, "turn", None) == 1


def _config_reason(error: EndpointRefused, profile: str) -> str:
    """The attempt's reason for a refused endpoint: the profile and the refusal.

    The endpoint's own words where it said any, else the reason word — never a
    key value, which :class:`EndpointRefused` never carries. With
    ``run.gate`` at ``config`` this is what the attempt row and the Failure
    Report read, for example ``config: key DEEPSEEK_API_KEY is unset or empty
    for profile implementer``.
    """
    return f"{error.detail or error.reason} for profile {profile}"


def _load_skills(conn, pins, project_id, stage_type, correlation) -> tuple:
    """The Worker skills one attempt carries, read from the claim's pins.

    ``pins`` is the claimed Task's ``skill_pins`` — the list the claim statement
    wrote, ``[{name, version, sha256}]`` — and ``queue.parse_skill_pins`` turns it
    into ``(name, version, sha256)`` triples. The queue is still the only source,
    but no longer the *current* one: each pin is read from
    ``skill_versions`` at exactly the version it names, never at the name's
    ``current_version``, so a version superseded or retired between the claim and
    the attempt still runs as it was pinned, and a retry runs the instructions
    the attempt before it ran.

    A pin's version the queue does not hold is a :class:`ValueError` naming the
    skill and the version, raised here — before any model request and before the
    attempt's run record — because a Task whose pinned instructions cannot be
    loaded must not run with different ones. It is the same refusal a replay
    gets. The other two answers are unchanged: a version whose bytes
    are not the bytes the pin's sha256 covers is left out and reported, because
    a version whose bytes moved is a version no human approved;
    and a version's skill that declares no Stage type of this one is not this
    Worker's to receive. The briefing's cap is still the briefing's own bound:
    injection stops at it in name order, reports every skill it leaves out
    (``skills.cap_exceeded``), and never truncates a skill's text to fit.

    The returned triples are ``(name, version, body)`` — the shape
    ``worker_briefing`` renders and ``attempts.skills`` records. With no pins the
    answer is empty: a Task's pin is the whole set it may carry.
    """
    carried: list = []
    total = 0
    for name, version, sha256 in queue.parse_skill_pins(pins):
        row = conn.execute(
            "SELECT s.stages, v.body FROM skills s"
            " JOIN skill_versions v ON v.skill_id = s.id"
            " WHERE s.audience = 'worker' AND s.name = %s AND v.version = %s"
            " AND (s.project_id IS NULL OR s.project_id = %s)"
            " ORDER BY s.project_id NULLS LAST",
            (name, version, project_id)).fetchone()
        if row is None:
            raise ValueError(
                f"the Task pins version {version} of the skill {name!r}, which"
                f" the queue does not hold")
        stages, body = row
        if stage_type not in (stages or ()):
            continue
        if skills.sha256(body) != sha256:
            debuglog.emit("skills", "skills.hash_mismatch", **correlation,
                          skill=name, version=version)
            continue
        size = len((body or "").encode("utf-8"))
        if total + size > skills.WORKER_SKILL_CAP_BYTES:
            debuglog.emit("skills", "skills.cap_exceeded", **correlation,
                          skill=name, version=version, total=total,
                          cap=skills.WORKER_SKILL_CAP_BYTES)
            continue
        total += size
        carried.append((name, version, body))

    if carried:
        debuglog.emit("skills", "skills.injected", **correlation,
                      skills=[{"skill": name, "version": version}
                              for name, version, _body in carried])
    return tuple(carried)


def _attempt_request(run: _Run, facts: _Facts, checkout, project, deps,
                     endpoint, stage, worker) -> attempt.AttemptRequest:
    """The one request this position's attempt is stated with.

    Everything the seam needs that is *data* is gathered here, once, before the
    Worker runs: the frozen set read fresh from the queue, the
    project's protected paths, the Skills this project and Stage type receive,
    and the map of the commit the Worker starts from — rendered from
    the Scheduler's own export of it, never from the live working tree and never
    from a Sandbox, with the Worker's own paths first, and before
    ``.tomsquad/facts.md`` is written into the tree the Worker is given, so the
    exchange directory is never in it.
    """
    stage_type = stage["type"]
    if stage_type == STRENGTHEN:
        # What this attempt starts from, kept on the run whatever its end: the
        # measurement's own numbers, and the commit they were measured on.
        run.strengthen = {"attempt": run.attempt_id, "problem": "", "added": [],
                          "files": [], "against": run.start,
                          "before": proofs.score_of(facts.matrix["mutation"])}
    with _tree(checkout, run.start) as tree:
        # The code neighbourhood of this Worker's own paths follows the
        # map, from this execution's own valid snapshot and from nothing else;
        # every other status adds not one byte.
        map_text = repomap.render(tree, own_paths=worker.get("paths") or (),
                                  neighbourhood=_code_neighbourhood(facts, run))
    if stage_type == DOCS_KIND:
        # The one unit this Worker owns, and the globs its front matter
        # will carry. Both are read once, before the Worker runs, so the
        # briefing, the gate and the stamp all speak of the same unit.
        run.unit = _docs_unit(worker)
        run.covers = _docs_covers(facts.connection, checkout, facts.task["id"],
                                  run.unit, run.start)
    return attempt.AttemptRequest(
        start_sha=run.start,
        profile=run.profile,
        endpoint=endpoint,
        worker=worker,
        stage_type=stage_type,
        briefing_inputs={
            "task": facts.task, "plan": facts.plan, "stage": stage,
            "worker": worker,
            "failure": run.previous,   # a model retry reads the previous report
            # What that attempt changed, as git's diff stat: the compact
            # briefing's report names it beside the gate and the assertion.
            "failure_stat": run.previous_stat,
            # This execution's own snapshot, when it is valid, as the
            # excerpt the briefing carries after the repository map.
            # Any other status passes None, so the briefing is byte for byte the
            # one it always was.
            "architecture": _architecture_excerpt(facts, run),
            # The project's Decision Record at this execution's starting
            # commit, or None for a project that keeps none.
            "record": getattr(facts, "decisions", None),
            # This project's guidance for this role, when its settings
            # carry any (`roles.<profile>.instructions`). Text below the binding
            # rules and nothing else: it changes no path, tool, gate or Sandbox.
            "guidance": _settings_of(facts).role(
                run.profile.get("name", "")).get("instructions"),
            # What was said to this Worker — the human's notes on the
            # Task and the notes the message gate passed on from the Workers
            # before it — and whether it may leave a note of its own.
            "messages": (_strengthen_messages(facts) if stage_type == STRENGTHEN
                         else _briefing_messages(facts, stage_type)),
            # How red is proven beyond the plain run, so a test Worker is told
            # what the gate accepts (briefing.ASSERTION_NOTE_STUBBED).
            "red_proof": _red_proof(facts),
            # Whether a test this Task retires is held to the proof run though
            # the Task is not of type `change`, and what the proof run said
            # when it refused the execution before this one: both for a test
            # Worker, who alone decides which tests are retired.
            "proof_run": stage_type == "test" and _matrix_mode(facts) == "advisory",
            "previous_execution": (_refused_before(facts)
                                   if stage_type == "test" else None),
            # The round after a cross-check is told what it finds: tests in the
            # frozen files that fail on the implementation as it stands.
            "after_crosscheck": run.after_crosscheck,
            # The Mutation Worker's targets: the survivors of the measurement,
            # as it recorded them. Every other Worker gets none.
            "survivors": (facts.matrix["mutation"]["survivors"]
                          if stage_type == STRENGTHEN else None),
            # The project's own gates for this Stage, stated as the
            # Acceptance Command is, so a Worker can meet one before it refuses.
            # The Mutation Worker is held to the test Stage's checks.
            "checks": _settings_of(facts).checks(
                "test" if stage_type == STRENGTHEN else stage_type),
            # The hint "possible Specification problem" an earlier execution
            # of this Task ended with, or None: what a requeued Task's Workers
            # are told about the failure before.
            "earlier": _earlier_hint(facts)},
        skills=tuple(run.skills or ()),
        # The cross-check and the Mutation Worker append to the test files they
        # are handed: they are frozen for everybody else, and not listed as
        # forbidden to these two.
        frozen=tuple(sorted(
            path for path in _frozen(facts)
            if not (stage_type in (CROSSCHECK, STRENGTHEN) and any(
                gates.matches(path, pattern) for pattern in worker.get("paths") or ())))),
        # What the owner allowed this Task is not listed as forbidden to it.
        protected=tuple(pattern for pattern in facts.protected
                        if not any(gates.matches(entry, pattern)
                                   for entry in facts.permitted)),
        repomap=map_text,
        # The execution's own lost-lease signal, read by the seam at the
        # dispatch and gate boundaries it owns. The pause boundary stays here.
        cancellation=partial(_check_lost_lease, deps, facts),
        deadline_s=run.profile["timeout"],
        gate_policy=partial(_gate_policy, facts, run),
        image=_image(facts, project),
        labels=_labels(facts, "worker"),
        # The project's own Sandbox limits (`sandbox.*`). They size the
        # container and never unseal it: `create_argv` writes the same flags.
        limits=_limits(facts),
        correlation={**facts.correlation, "attempt": run.attempt_id})


def _attempt_hooks(run: _Run, facts: _Facts, checkout, deps) -> attempt.AttemptHooks:
    """The Scheduler's own side of the seam for one attempt.

    ``checkout`` is the Scheduler's, never a Worker's, and no Worker ever sees it.
    ``client`` is the one model client, handed the endpoint
    re-resolved before every request; ``watchdog`` is the deadline watchdog, armed for exactly
    the Sandbox's life. ``prepare`` writes the report Stage's own facts into the
    tree the Worker is given and ``output`` reads the Worker's note back out of
    what it left; ``brief`` is the docs briefing — the one Worker that is not
    briefed by ``worker_briefing``.
    """
    stage_type = run.stage["type"]
    prepare = None
    if stage_type == "report":
        prepare = partial(_write_facts, facts=facts, checkout=checkout,
                          diff_text=_is_reviewer(run))
    brief = None
    if stage_type == DOCS_KIND:
        brief = partial(_docs_renderer, run, facts)
    if stage_type == DOCS_REFRESH:
        brief = partial(_refresh_renderer, run, facts)
    if stage_type == MODEL_KIND:
        brief = partial(_model_renderer, run, facts)
    return attempt.AttemptHooks(
        checkout=checkout, client=deps.model,
        endpoint_for=_endpoint_for(
            deps, run.profile, getattr(facts, "project", None), _settings_of(facts)),
        prepare=prepare, tiers=_price_tiers(),
        brief=brief, output=partial(_read_output, run), watchdog=deps.watchdog)


def _price_tiers() -> dict:
    """The prompt sizes the deployment's prices change at, per model.

    Read for each attempt, so a price the human adds is counted by from the
    next one. A prices file that cannot be read prices nothing and therefore
    names no threshold — it is the cost view's to report, never an attempt's
    to fail on.
    """
    try:
        return cost.tiers(cost.load_prices())
    except (OSError, ValueError):
        return {}


def _docs_renderer(run: _Run, facts: _Facts, request) -> str:
    """The briefing for one docs Worker, from the request's own inputs.

    A docs Task has no test Stage and no Acceptance Command, so it is not the
    code Task briefing: the unit the Worker must describe and the
    globs that unit covers stand where the Acceptance Command and the frozen set
    stand there.
    """
    return _docs_briefing(
        facts.task, facts.plan, run.stage, run.worker, run.unit, run.covers,
        forbidden=_docs_forbidden(facts, run.worker),
        failure=request.briefing_inputs.get("failure"), skills=request.skills,
        record=getattr(facts, "decisions", None))


def _read_output(run: _Run, tree) -> None:
    """The Worker's note — the one piece of free text a model contributes.

    The reviewer's note is kept apart from the Reporter's, which is the
    one the Success Report's own section carries. Both are
    read through ``_read_note``, so both lose their invisible characters, and
    the reviewer's flags are kept on the run beside its note — where
    ``_review_note`` renders them, and only as a report.
    """
    note, flags = _read_note(tree)
    if _is_reviewer(run):
        run.review_note = note
        run.review_flags = tuple(flags)
    else:
        run.note = note
    # The two files of the message gate, read the same way.
    run.message, message_flags = _read_exchange(tree, MESSAGE_FILE)
    run.attention, attention_flags = _read_exchange(tree, ATTENTION_FILE)
    run.message_flags, run.attention_flags = tuple(message_flags), tuple(attention_flags)


def _gate_policy(facts: _Facts, run: _Run, view) -> attempt.AttemptGate:
    """carry's gate policy for one attempt.

    The gates are the ones this file has always applied, in the order it has
    always applied them; what this adds is the shape the seam reads — the gate's
    own word, its reason and the Acceptance Command's result — and the
    classification the Failure Report and the attempt row read. That
    classification belongs to the caller, because what a refusal costs — a
    retry, a budget, a state and a draft — is the caller's decision and never
    the seam's.
    """
    run.changes = list(view.changed_paths)
    try:
        return _judge(facts.connection, view, facts, run)
    except gates.StageFailure as failure:
        _classify(run, failure)
        raise


def _size_limit(conn, project_id) -> int | None:
    """The project's own file cap, as its row in the queue holds it.

    A project that names no ``max_changed_files`` — and every project that
    existed before the limit — answers ``None``, which is no limit: its attempts are
    gated exactly as they were. The value is the project file's, copied into the
    ``projects`` cache by ``sync_projects``, never a rule this engine
    invents.
    """
    row = conn.execute(
        "SELECT max_changed_files FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    conn.commit()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _size_detail(changes, limit) -> str:
    """The size gate's passing detail — what it measured, and under what cap."""
    if limit is None:
        return "no limit"
    return f"{len(list(changes))} of at most {limit} files"


def _judge(conn, view, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """Apply this Stage's gates to the Scheduler's own change list.

    The change list is the Scheduler's own — computed in its own checkout against
    the commit the Worker started from — and the tree judged is that checkout,
    never anything a model says about its own work. Every branch answers with the
    gate's own result, which is what the seam folds into the attempt's facts.
    """
    checkout = view.checkout
    stage_type = view.stage_type
    task_id = facts.task["id"]
    epoch = facts.correlation["epoch"]
    changes = run.changes
    labels = _labels(facts, "gate")
    image = view.image
    # The project's own limits and timeout, as keyword arguments: empty when the
    # project changed neither, so the gates are then called exactly as before.
    limits = {} if _limits(facts) is None else {"limits": _limits(facts)}
    timeout = _settings_of(facts).get("limits.acceptance_timeout")

    if stage_type == DOCS_KIND:
        # A docs Task has no red or green verdict — its one gate is the
        # path gate, and the front matter is the Scheduler's own.
        _judge_docs(conn, checkout, facts, run)
        return attempt.AttemptGate()

    if stage_type == CROSSCHECK:
        return _judge_crosscheck(conn, view, facts, run)

    if stage_type == DOCS_REFRESH:
        return _judge_refresh(conn, checkout, facts, run)

    if stage_type == MODEL_KIND:
        return _judge_model(conn, checkout, facts, run)

    if stage_type == STRENGTHEN:
        return _judge_strengthen(conn, view, facts, run)

    if stage_type == "test":
        _check(facts, run, "paths",
               lambda: gates.check_paths(changes, run.worker["paths"],
                                         protected=facts.docs_protected))
        _check_units(facts, checkout, run)
        run.head_sha = checkout.commit(f"Task {task_id}: {_label(run)} tests")
        frozen = _frozen(facts)   # the record as the test gate finds it
        with _tree(checkout, run.head_sha) as tree:
            # A test Worker may add test files, which freeze when this gate
            # passes; a file already frozen is frozen for it too.
            _check(facts, run, "frozen",
                   lambda: gates.check_frozen(tree, frozen),
                   detail=_frozen_detail(frozen))
            parsed = [path for status, path in changes
                      if status in ("A", "M") and path.endswith(_PARSED_SUFFIXES)]
            if _settings_of(facts).get("gates.parse"):
                _check(facts, run, "parse",
                       lambda: gates.check_parse(tree, parsed, image=image,
                                                 labels=labels, **limits),
                       detail=", ".join(parsed))
            else:
                _gate_skipped(facts, run, "parse", "gates.parse")
            acceptance = gates.run_acceptance(tree, facts.plan["acceptance"],
                                              image=image, labels=labels,
                                              timeout=timeout, **limits)
            run.exit_code, run.tests, run.output = _summarise(acceptance)
            _record_report(facts, run, acceptance)
            # A test that fails because it cannot reach a host is no red.
            _offline(facts, run, acceptance)
            _check(facts, run, "red", lambda: gates.verdict_red(acceptance),
                   detail=_tests_detail(run.tests))
            # The project's own gates for this Stage, after the engine's
            # verdict and on the same commit. They are added, never substituted.
            _project_checks(facts, run, tree, image, labels, limits)
            # The red run, read test by test. It may write the stub hook into
            # this export and run once more with it.
            _matrix_red(facts, run, checkout, tree, acceptance,
                        {"image": image, "labels": labels, "timeout": timeout,
                         **limits})
            # The red run, read for a test per acceptance criterion — with the
            # stubbed run's tests, where a file only that run could collect.
            _criteria_red(facts, run, acceptance)
        queue.freeze(conn, task_id, epoch, run.attempt_id,
                     {path: checkout.file_hash(path) for status, path in changes
                      if status in ("A", "M")})
        return attempt.AttemptGate(exit_code=run.exit_code,
                                   junit=acceptance.junit)

    if stage_type == "implementation":
        _check(facts, run, "paths",
               lambda: gates.check_paths(changes, run.worker["paths"],
                                         protected=facts.protected,
                                         permitted=getattr(facts, "permitted", ())))
        if _unchanged_suite(facts) and run.worker is run.stage["workers"][-1]:
            # No new test forces these Tasks to change anything, so an empty
            # diff would pass every gate below: it is refused by name.
            _check(facts, run, "change", lambda: _changed_something(facts, run, checkout))
        if _task_type(facts) == specs.REFACTOR:
            # A refactor that may rewrite its tests proves nothing.
            pattern = stages.test_file_pattern(_settings_of(facts))
            _check(facts, run, "tests",
                   lambda: gates.check_untouched(changes, pattern))
        # The project's own file cap, on this attempt's diff against the
        # commit it started from — the same list the other gates read, and before
        # the pull request exists. The test Stage is deliberately not capped: a
        # regression test it writes must not eat the budget, and its
        # paths are already its own gate's business.
        limit = _size_limit(facts.connection, facts.project.id)
        _check(facts, run, "size",
               lambda: gates.check_size(changes, limit),
               detail=_size_detail(changes, limit))
        _check_units(facts, checkout, run)
        run.head_sha = checkout.commit(f"Task {task_id}: {_label(run)}")
        frozen = _frozen(facts)
        summary = None
        with _tree(checkout, run.head_sha) as tree:
            _check(facts, run, "frozen",
                   lambda: gates.check_frozen(tree, frozen),
                   detail=_frozen_detail(frozen))
            if run.worker is run.stage["workers"][-1]:
                acceptance = gates.run_acceptance(tree, facts.plan["acceptance"],
                                                  image=image, labels=labels,
                                                  timeout=timeout, **limits)
                run.exit_code, run.tests, run.output = _summarise(acceptance)
                _record_report(facts, run, acceptance)
                summary = acceptance.junit
                _offline(facts, run, acceptance)
                def green():
                    try:
                        gates.verdict_green(
                            acceptance, queue.red_tests(conn, task_id, epoch),
                            red_skipped=queue.red_skipped(conn, task_id, epoch),
                            max_new_skips=_settings_of(facts).get(
                                "gates.green.max_new_skips"))
                    except gates.StageFailure as failure:
                        # A hint for the Failure Report; the verdict is the
                        # gate's.
                        run.failing_alike = _failing_alike(facts, acceptance)
                        run.hint_fact = _red_existing_hint_fact(facts, acceptance)
                        # Tests that failed on the base commit and still
                        # fail: the refusal names them and the way past
                        # one no implementation can make pass.
                        said = _red_before_said(facts, acceptance)
                        if not said:
                            raise
                        raise gates.StageFailure(str(failure), {
                            **failure.facts, "detail": f"{failure.facts.get('detail')}"
                                                       f"; {said}"}) from None
                _check(facts, run, "green", green, detail=_tests_detail(run.tests))
                # Green again, as often as the project asks: a test that
                # ends differently on the same commit proves nothing.
                _green_again(facts, run, tree, acceptance,
                             {"image": image, "labels": labels, "timeout": timeout,
                              **limits})
                # The project's own gates, once the Stage is green.
                _project_checks(facts, run, tree, image, labels, limits)
                # What a cross-check is made against: this green run, test by
                # test — kept whether or not the matrix is read.
                facts.matrix["green"] = _details(acceptance)
                _matrix_green(facts, run, checkout, acceptance)
                gate = {"image": image, "labels": labels, "timeout": timeout,
                        **limits}
                # The tests the Task retired, run unchanged against this green
                # commit: each must fail there. After every implementation
                # gate that passed, so again in the round after a cross-check;
                # before the measurements, which a refusal here spares.
                _proof_run(facts, run, checkout, gate)
                # What a Task of this type must prove beyond green: the suite
                # as it was, the interface as it was, the protected paths the
                # approval names. Before the measurements, which write into
                # the export.
                _type_proofs(facts, run, checkout, tree, acceptance, gate)
                # The project's whole suite against the base commit: what
                # this change broke that the Task's own tests do not name.
                _regression(facts, run, checkout, tree, acceptance, gate)
                _proofs_on_the_change(facts, run, checkout, tree, gate)
                if _task_type(facts) == specs.REFACTOR:
                    _mutation_before(facts, run, checkout, gate)
        return attempt.AttemptGate(exit_code=run.exit_code, junit=summary)

    if _is_reviewer(run):
        # The reviewer commits nothing and adds nothing. `check_report`
        # lets a report Worker *add* files, because the Reporter's job is a note
        # and not a change; the reviewer's whole rule is stricter, so an addition
        # is a change too and the diff must be empty.
        _check(facts, run, "report", lambda: _review_changes(changes))
    else:
        _check(facts, run, "report", lambda: gates.check_report(changes))
    # No Worker of a code Task writes a documentation unit, the report
    # Stage's Worker included.
    _check_units(facts, checkout, run)
    # The report gate's own frozen check, on the commit the Reporter is given.
    _frozen_now(checkout, facts, run)
    # Nothing the Reporter leaves is committed: the note is its whole output.
    checkout.reset_to(run.start)
    return attempt.AttemptGate()


# --- what a Task's type must prove -------------------------------------------------
#
# A feature is proven by its own tests, red and then green. A refactor and a
# protected Task write none (a protected Task may), so they are held to the
# tests that were there — all green on the base commit, all still there and
# green afterwards — and to what is theirs alone: a refactor moves nothing a
# caller can see and no test file, a protected Task changes exactly the
# Protected Paths its approval names.


def _changed_something(facts: _Facts, run: _Run, checkout) -> None:
    """The implementation Stage of a Task with no test of its own changed a file."""
    earlier = any(done.changes for done in facts.runs
                  if done.stage["type"] == "implementation")
    if not (run.changes or earlier):
        raise gates.StageFailure(
            "the Worker changed no file",
            {"gate": "change", "detail": "no file was changed — the Task asked"
                                         " for a change and got none"})


def _suite_command(facts: _Facts) -> str:
    """The project's whole suite, or the Task's Acceptance Command as that."""
    return _settings_of(facts).get("gates.suite.command") or facts.plan["acceptance"]


def _suite_base(facts: _Facts, checkout, gate: dict) -> dict:
    """How every test of the suite ends on the base commit — one run."""
    command = _suite_command(facts)
    if command == facts.plan["acceptance"]:
        return _base_details(facts, checkout, gate)
    if "suite_base" not in facts.matrix:
        with _tree(checkout, facts.base) as tree:
            base = gates.run_acceptance(tree, command, **gate)
        proof = getattr(facts, "proof", None)
        if proof is not None and base.report is not None:
            proof.recorder.file("junit/suite-base.xml", base.report, commit=facts.base)
            proof.reports["suite-base"] = _report_fact("junit/suite-base.xml", base,
                                                       facts.base)
        facts.matrix["suite_base"] = _details(base)
    return facts.matrix["suite_base"]


#: Why a Docs Task does not run while its project's documentation waits.
DOCS_WAIT = ("this project's documentation waits for its starter pull request:"
             " the docs directory is not on the commit this Task starts from, so"
             " documentation is off until the owner merges that pull request."
             " Requeue this Task once it is merged")


def _docs_wait(facts: _Facts, run: _Run) -> None:
    """Refuse the attempt, and every later one: documentation is not there yet."""
    def judge():
        run.final = True
        raise gates.StageFailure(DOCS_WAIT, {"gate": DOCS_KIND, "detail": DOCS_WAIT})
    _check(facts, run, DOCS_KIND, judge)


def _suite_before(facts: _Facts, run: _Run, checkout, project) -> None:
    """Refuse the attempt, and every later one, when the base suite is not green."""
    resolved = _settings_of(facts)
    limits = {} if _limits(facts) is None else {"limits": _limits(facts)}
    gate = {"image": _image(facts, project), "labels": _labels(facts, "gate"),
            "timeout": resolved.get("limits.acceptance_timeout"), **limits}
    problems = matrix.suite_before_problems(_suite_base(facts, checkout, gate))

    def judge():
        if problems:
            run.final = True
            run.output = "\n".join(problems)
            said = "; ".join(problems[:3]) + (
                f" (and {len(problems) - 3} more)" if len(problems) > 3 else "")
            raise gates.StageFailure(said, {"gate": "suite", "detail": said})
    _check(facts, run, "suite", judge, detail="the suite is green on the base commit")


def _type_proofs(facts: _Facts, run: _Run, checkout, tree, acceptance, gate: dict) -> None:
    """The suite, the interface and the protected paths, once the Stage is green."""
    if _unchanged_suite(facts):
        _suite_after(facts, run, checkout, tree, acceptance, gate)
    if _task_type(facts) == specs.REFACTOR:
        _interface(facts, run, checkout, gate)
    if _task_type(facts) == specs.PROTECTED:
        facts.matrix["protected"] = {
            "approved": list(facts.permitted),
            "changed": _protected_changed(facts, checkout, run.head_sha)}


def _suite_after(facts: _Facts, run: _Run, checkout, tree, acceptance, gate: dict) -> None:
    """Every test that was there is still there, and ends as well as it did."""
    command = _suite_command(facts)
    base = _suite_base(facts, checkout, gate)
    same = command == facts.plan["acceptance"]
    if same:
        after = _details(acceptance)
    else:
        again = gates.run_acceptance(tree, command, **gate)
        proof = getattr(facts, "proof", None)
        if proof is not None and again.report is not None:
            name = f"junit/suite-{run.attempt_id}.xml"
            proof.recorder.file(name, again.report, attempt=run.attempt_id)
            proof.reports["suite"] = _report_fact(name, again, run.head_sha)
        after = _details(again)
    problems = matrix.suite_problems(base, after)
    reports = getattr(getattr(facts, "proof", None), "reports", {})
    facts.matrix["suite"] = {"command": command, "acceptance": same,
                             # The files the base run stood in empty for.
                             "absent_on_base": (facts.matrix.get("absent_on_base")
                                                or [] if same else []),
                             "before": matrix.suite_summary(base),
                             "after": matrix.suite_summary(after),
                             "problems": problems,
                             # The two stored reports it was read from.
                             "base_report": reports.get("base" if same
                                                        else "suite-base"),
                             "after_report": reports.get(run.attempt_id if same
                                                         else "suite")}
    _advise(facts, run, "suite", problems, "required",
            detail=f"{len(base)} tests before, {len(after)} after")


# --- the whole suite against the base commit ---------------------------------------
#
# A Task's own Acceptance Command names its own tests; what else its change
# breaks it never runs. The project's Acceptance convention without a selector
# is its whole suite: run once on the base commit per execution, and on every
# green implementation commit, in the same Sandbox the gates use. What passed
# before and does not pass now is a regression; ``gates.regression.mode`` says
# what that costs. The rule and the pull request's words are
# ``agentctl/regression.py``'s.


def _regression_command(facts: _Facts) -> str | None:
    """The project's whole suite, read once from its cached Acceptance convention."""
    if "regression_command" not in facts.matrix:
        conn = facts.connection
        row = conn.execute("SELECT acceptance FROM projects WHERE id = %s",
                           (facts.project.id,)).fetchone()
        conn.commit()
        facts.matrix["regression_command"] = regression.suite_command(
            row[0] if row else None)
    return facts.matrix["regression_command"]


def _regression_base(facts: _Facts, checkout, command: str, gate: dict) -> dict:
    """How every test of the whole suite ends on the base commit — one run."""
    if command == facts.plan["acceptance"]:
        return _base_details(facts, checkout, gate)
    if "regression_base" not in facts.matrix:
        with _tree(checkout, facts.base) as tree:
            base = gates.run_acceptance(tree, command, **gate)
        proof = getattr(facts, "proof", None)
        if proof is not None and base.report is not None:
            proof.recorder.file("junit/regression-base.xml", base.report,
                                commit=facts.base)
            proof.reports["regression-base"] = _report_fact(
                "junit/regression-base.xml", base, facts.base)
        facts.matrix["regression_base"] = _details(base)
    return facts.matrix["regression_base"]


def _regression(facts: _Facts, run: _Run, checkout, tree, acceptance,
                gate: dict) -> None:
    """Run the whole suite on this green commit and judge it against the base."""
    mode = _settings_of(facts).get(regression.SETTING)
    if mode == "off":
        _gate_skipped(facts, run, regression.GATE, regression.SETTING)
        return
    command = _regression_command(facts)
    if command is None:
        # Nothing ran, so the attempt's evidence keeps nothing of it.
        facts.matrix["regression"] = {"mode": mode, "command": None,
                                      "problem": regression.NO_CONVENTION}
        debuglog.emit(COMPONENT, "scheduler.advisory", **facts.correlation,
                      attempt=run.attempt_id, position=run.position,
                      gate=regression.GATE, passed=True,
                      detail=f"not run: {regression.NO_CONVENTION}", problems=[])
        return
    same = command == facts.plan["acceptance"]
    base = _regression_base(facts, checkout, command, gate)
    proof = getattr(facts, "proof", None)
    reports = getattr(proof, "reports", {})
    if same:
        after = _details(acceptance)
    else:
        again = gates.run_acceptance(tree, command, **gate)
        if proof is not None and again.report is not None:
            name = f"junit/regression-{run.attempt_id}.xml"
            proof.recorder.file(name, again.report, attempt=run.attempt_id)
            reports[f"regression-{run.attempt_id}"] = _report_fact(
                name, again, run.head_sha)
        after = _details(again)
    names = regression.regressions(base, after)
    held = {"mode": mode, "command": command, "acceptance": same,
            "before": regression.summary(base), "after": regression.summary(after),
            "already_red": len(regression.already_red(base)),
            "regressions": names,
            # The two stored reports it was read from, as `verify` reads them.
            "base_report": reports.get("base" if same else "regression-base"),
            "after_report": reports.get(run.attempt_id if same
                                        else f"regression-{run.attempt_id}")}
    facts.matrix["regression"] = held
    run.regression = regression.attempt_fact(held)
    _advise(facts, run, regression.GATE, regression.problems(names, after), mode,
            detail=f"{len(base)} tests on the base commit, {len(after)} now,"
                   f" none that passed fails")


def _text_at(checkout, commit: str, path: str) -> str | None:
    """One file of one commit as text, or ``None`` when it is not there."""
    proc = checkout._run("cat-file", "blob", f"{commit}:{path}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def _changed_files(checkout, start: str, head: str) -> list:
    out = checkout._run("diff", "--no-renames", "--name-only", "-z", start, head,
                        check=False).stdout
    return sorted(name.decode("utf-8", "surrogateescape")
                  for name in out.split(b"\0") if name)


def _interface(facts: _Facts, run: _Run, checkout, gate: dict) -> None:
    """A refactor leaves what a caller can see as it was (agentctl/interface.py)."""
    resolved = _settings_of(facts)
    mode = resolved.get("gates.interface.mode")
    if mode == "off":
        _gate_skipped(facts, run, "interface", "gates.interface.mode")
        return
    command = resolved.get("gates.interface.command")
    if command:
        sized = {key: value for key, value in gate.items() if key == "limits"}
        listings = []
        for commit in (facts.base, run.head_sha):
            with _tree(checkout, commit) as tree:
                listings.append(gates.run_listing(
                    tree, command, image=gate["image"], labels=gate["labels"], **sized))
        if None in listings:
            found = {"removed": [], "changed": [], "added": [],
                     "unread": ["(the interface command failed)"]}
        else:
            found = interface.compare_listings(*listings)
        files = []
    else:
        files = [path for path in _changed_files(checkout, facts.base, run.head_sha)
                 if path.endswith(".py")]
        found = interface.compare(
            {path: _text_at(checkout, facts.base, path) for path in files},
            {path: _text_at(checkout, run.head_sha, path) for path in files})
    problems = interface.problems(found)
    facts.matrix["interface"] = {**found, "files": files, "mode": mode,
                                 "command": command or None,
                                 "base": facts.base, "head": run.head_sha}
    _advise(facts, run, "interface", problems, mode,
            detail=f"{len(files)} files read" if not command else "the project's listing")


def _protected_changed(facts: _Facts, checkout, head: str) -> list:
    """The files this Task changed that a Protected Path pattern matches."""
    return [path for path in _changed_files(checkout, facts.base, head)
            if any(gates.matches(path, pattern) for pattern in facts.protected)]


def _refactored(facts: _Facts, run: _Run, checkout) -> list:
    """The Python files a refactor changed, among its implementation paths."""
    allowed = _implementation_paths(facts)
    return [path for path in _changed_files(checkout, facts.base, run.head_sha)
            if path.endswith(".py")
            and any(gates.matches(path, pattern) for pattern in allowed)]


def _whole_files(checkout, commit: str, files) -> dict:
    """``{path: every line number}`` of ``files`` as they are on ``commit``."""
    lines = {}
    for path in files:
        text = _text_at(checkout, commit, path)
        if text:
            lines[path] = list(range(1, len(text.splitlines()) + 1))
    return lines


def _mutation_before(facts: _Facts, run: _Run, checkout, gate: dict) -> None:
    """A refactor's tests notice a mutant at least as often as they did before.

    The files the refactor changed are mutated as they were on the base commit,
    under the same bounds as they were just mutated on the commit under
    judgment, and the two scores are compared. A side with no mutant to run
    cannot be compared, and is said so rather than judged.
    """
    resolved = _settings_of(facts)
    mode = resolved.get("proof.refactor.mutation")
    after = facts.matrix.get("mutation")
    if mode == "off" or after is None:
        _gate_skipped(facts, run, "mutation.before", "proof.refactor.mutation")
        return
    sized = {key: value for key, value in gate.items() if key == "limits"}
    with _tree(checkout, facts.base) as tree:
        before = proofs.measure_mutation(
            tree, facts.plan["acceptance"],
            _whole_files(checkout, facts.base, _refactored(facts, run, checkout)),
            image=gate["image"], labels=gate["labels"], **sized,
            timeout=resolved.get("proof.mutation.timeout"),
            max_mutants=resolved.get("proof.mutation.max_mutants"),
            budget=resolved.get("proof.mutation.budget"),
            command=resolved.get("proof.mutation.command"))
    before["scope"] = "files"
    problems = []
    if before["run"] and after["run"] and after["score"] < before["score"]:
        problems.append(
            f"the mutation score of the changed files fell from"
            f" {before['score']:g} % to {after['score']:g} %")
    facts.matrix["refactor"] = {"mutation": {"before": before, "mode": mode,
                                             "problems": problems}}
    _advise(facts, run, "mutation", problems, mode,
            detail=f"{before['score']} % before, {after['score']} % after"
            if before["run"] and after["run"] else "nothing to compare")


def _type_section(facts: _Facts, checkout) -> str:
    """What the Task's type had to prove, in the pull request's words."""
    lines = []
    suite = facts.matrix.get("suite")
    found = facts.matrix.get("interface")
    kept = (facts.matrix.get("refactor") or {}).get("mutation")
    if _task_type(facts) == specs.REFACTOR and (suite or found or kept):
        lines += ["", "", "Refactor proof:", ""]
        lines += _suite_lines(suite)
        if found:
            problems = interface.problems(found)
            lines.append(
                "- " + (problems[0] + (f" (and {len(problems) - 1} more)"
                                       if len(problems) > 1 else "")
                        if problems else
                        (f"the public interface of {len(found['files'])} changed"
                         f" file{'' if len(found['files']) == 1 else 's'} is unchanged"
                         if not found.get("command") else
                         "the project's interface listing is unchanged")))
            if found.get("added"):
                lines.append("- new public names: " + ", ".join(
                    f"`{name}`" for name in found["added"][:10]))
        if kept:
            after = facts.matrix.get("mutation") or {}
            lines.append(
                "- " + (kept["problems"][0] if kept["problems"] else
                        f"mutation score of the changed files: {kept['before']['score']:g} %"
                        f" before, {after.get('score', 0):g} % after"
                        if kept["before"]["run"] and after.get("run") else
                        "mutation score: nothing to compare (no mutant on one side)"))
    protected = facts.matrix.get("protected")
    if _task_type(facts) == specs.PROTECTED and protected is not None:
        lines += ["", "", "Protected paths changed (allowed by the owner for this"
                  " Task):", ""]
        lines.append("- allowed: " + (", ".join(f"`{path}`" for path
                                                  in protected["approved"]) or "none"))
        lines += _suite_lines(suite)
        changed = protected["changed"]
        if changed:
            head = (_last_passed(facts, "implementation") or facts.runs[-1]).head_sha
            diff = checkout._run("diff", "--no-renames", facts.base, head, "--",
                                 *changed, check=False).stdout.decode("utf-8", "replace")
            cut = diff.splitlines()[:PROTECTED_DIFF_LINES]
            lines += ["", "```diff", *cut, "```"]
            if len(diff.splitlines()) > len(cut):
                lines.append(f"({len(diff.splitlines()) - len(cut)} more lines"
                             f" in the pull request's own diff)")
        else:
            lines.append("- no protected file was changed")
    return "\n".join(lines) + "\n" if lines else ""


def _suite_lines(suite) -> list:
    if not suite:
        return []
    before, after = suite["before"], suite["after"]
    line = (f"- the whole suite: {before['passed']} of {before['tests']} passed"
            f" before, {after['passed']} of {after['tests']} after")
    return [line] + [f"- {problem}" for problem in suite["problems"][:5]]


#: How much of a protected path's diff the pull request's body repeats.
PROTECTED_DIFF_LINES = 200


# --- the red/green matrix --------------------------------------------------------
#
# The red and green verdicts count; the matrix names. It is read after each
# verdict passed, on the same commit, and what a problem costs is the project's
# setting: `required` refuses the attempt like any gate, `advisory` records the
# same sentence and refuses nothing, `off` does not look.


def _details(acceptance) -> dict:
    """``junit.details`` of one acceptance run; ``{}`` for a run with no report."""
    return junit.details(acceptance.report) if acceptance.report else {}


def _assertion(facts: _Facts) -> str:
    return _settings_of(facts).get("gates.matrix.assertion") or matrix.ASSERTION


def _advise(facts: _Facts, run: _Run, name: str, problems, mode: str,
            *, detail: str = "") -> None:
    """Judge one switchable proof: refuse when required, report when advisory.

    ``problems`` are sentences. Required, they refuse the attempt through
    ``_check`` — the gate ``name``, the first of them as its detail, and all of
    them as the output the next attempt's Failure Report quotes. Advisory, the
    same sentences are one ``scheduler.advisory`` event and nothing else.
    """
    said = "; ".join(problems[:3]) + (
        f" (and {len(problems) - 3} more)" if len(problems) > 3 else "")
    if mode == "required":
        def judge():
            if problems:
                run.output = "\n".join(problems)
                raise gates.StageFailure(said, {"gate": name, "detail": said})
        _check(facts, run, name, judge, detail=detail)
        return
    debuglog.emit(COMPONENT, "scheduler.advisory", **facts.correlation,
                  attempt=run.attempt_id, position=run.position, gate=name,
                  passed=not problems, detail=said or detail,
                  problems=list(problems))


def _base_details(facts: _Facts, checkout, gate: dict) -> dict:
    """How every test ends on the base commit — one run per execution.

    A test this run has is an *existing* one. The base commit is the same for
    every attempt, so the run is made once; a base with no report has no
    existing tests, which is what a new suite's first Task looks like.
    """
    if "base" not in facts.matrix:
        with _tree(checkout, facts.base) as tree:
            # A test file the Task adds is named before it exists: it stands
            # there empty, so the files that were there are read.
            facts.matrix["absent_on_base"] = gates.stand_in_absent(
                tree, facts.plan["acceptance"])
            base = gates.run_acceptance(tree, facts.plan["acceptance"], **gate)
        proof = getattr(facts, "proof", None)
        if proof is not None and base.report is not None:
            proof.recorder.file("junit/base.xml", base.report, commit=facts.base)
            proof.reports["base"] = _report_fact("junit/base.xml", base, facts.base)
        facts.matrix["base"] = _details(base)
    return facts.matrix["base"]


def _implementation_paths(facts: _Facts) -> list:
    return [path for stage in facts.plan["stages"] if stage["type"] == "implementation"
            for worker in stage["workers"] for path in worker.get("paths") or ()]


def _matrix_mode(facts: _Facts) -> str:
    """What a problem of the matrix costs in this Task: the project's
    ``gates.matrix.mode`` — and ``advisory`` where the project says ``off``
    and the Task is of type `change`. Such a Task may retire a test, and which
    tests it retired is read from the matrix: its sentences then refuse
    nothing, and the tests it retired are still known and held to the proof
    run."""
    mode = _settings_of(facts).get("gates.matrix.mode")
    task = getattr(facts, "task", None) or {}
    if mode == "off" and (task.get("task_type") or specs.FEATURE) == specs.CHANGE:
        return "advisory"
    return mode


def _matrix_red(facts: _Facts, run: _Run, checkout, tree, acceptance, gate: dict) -> None:
    """Read the red run test by test, stubbing the implementation when needed.

    Called after the red verdict passed. When a new test was left uncollected
    or crashed, the stubbed run (``agentctl/redstub.py``) is made — only then,
    in a Sandbox of its own, on the same tree: it collects a file that could
    not import, tells a test that passes on an implementation that does
    nothing, and reads a crash that fails an assertion under the stub as an
    assertion. What the two runs said is kept for the green matrix only when
    this attempt passes.
    """
    mode = _matrix_mode(facts)
    if mode == "off":
        _gate_skipped(facts, run, "matrix", "gates.matrix.mode")
        return
    pattern = _assertion(facts)
    base = _base_details(facts, checkout, gate)
    red, stubbed = _details(acceptance), None
    # What the Task did to the tests that were there: which it changed, case
    # by case and through what, and which it renamed — and whether it is of
    # the one type that may retire a test. No list in its body is read.
    compared = _test_changes(checkout, facts.base, run.head_sha)
    told = {"changed": compared["changed"], "renamed": compared["renamed"],
            "cases": compared["cases"], "why": compared["why"],
            "retires": _task_type(facts) == specs.CHANGE,
            # The Task's type, for the words of a refusal: a `protected` Task
            # is not sent to a type that may name no Protected Path.
            "task_type": _task_type(facts),
            # The rule for a test that failed on the base commit: kept, still
            # failing before the implementation and passing after it, it is
            # repaired; it is never removed. The package says so by naming
            # the tests it repaired (`tests.repaired`).
            "repairs": True}
    rows = matrix.build(base, red, None, pattern=pattern, **told)
    paths = _implementation_paths(facts)
    unreached = any(row["kind"] == matrix.NEW and row["red"] == matrix.CRASHED
                    for row in rows)
    if unreached and paths and _settings_of(facts).get("gates.matrix.stub") == "python":
        redstub.write(tree)
        again = gates.run_acceptance(
            tree, redstub.command(facts.plan["acceptance"], paths), **gate)
        proof = getattr(facts, "proof", None)
        if proof is not None and again.report is not None:
            name = f"junit/attempt-{run.attempt_id}-stubbed.xml"
            proof.recorder.file(name, again.report, attempt=run.attempt_id)
            proof.reports[f"stubbed-{run.attempt_id}"] = _report_fact(
                name, again, run.head_sha)
        stubbed = _details(again)
        rows = matrix.build(base, red, None, stubbed=stubbed, pattern=pattern, **told)
    run.hint_fact = _retired_hint_fact(facts, rows)
    _advise(facts, run, "matrix", matrix.red_problems(rows), mode,
            detail=f"{len(rows)} tests read")
    # The tests this attempt retired, each with the text it had on the base
    # commit: kept with the attempt in the queue and in the package, for
    # whatever is asked of a retired test after the implementation.
    run.retired = _retired(checkout, facts.base, run.head_sha, rows)
    facts.matrix.update(red=red, stubbed=stubbed, red_attempt=run.attempt_id,
                        stub_paths=paths if stubbed is not None else None,
                        red_commit=run.head_sha, told=told, retired=run.retired)


def _test_changes(checkout, start: str, head: str) -> dict:
    """:func:`matrix.test_changes` of the Python files changed between two
    commits, read from git."""
    return matrix.test_changes(*_python_texts(checkout, start, head))


def _python_texts(checkout, start: str, head: str) -> tuple:
    """The Python files changed between two commits, as text on each."""
    files = [path for path in _changed_files(checkout, start, head)
             if path.endswith(".py")]
    return ({path: _text_at(checkout, start, path) for path in files},
            {path: _text_at(checkout, head, path) for path in files})


def _retired(checkout, base: str, head: str, rows) -> dict | None:
    """The tests a test attempt retired, as the queue and the package keep
    them (:func:`matrix.retired_record`); ``None`` when it retired none."""
    return matrix.retired_record(rows, *_python_texts(checkout, base, head),
                                 base=base, commit=head)


def _red_proof(facts) -> str | None:
    """``"python-stub"`` where the stubbed red run backs the matrix: the matrix
    is on, its stub is `python`, and the Acceptance Command runs pytest."""
    resolved = _settings_of(facts)
    if (_matrix_mode(facts) != "off"
            and resolved.get("gates.matrix.stub") == "python"
            and "pytest" in str((facts.plan or {}).get("acceptance") or "")):
        return "python-stub"
    return None


def _failing_alike(facts: _Facts, acceptance) -> list:
    """The Task's tests that end a refused green run as they ended a red run
    (:func:`matrix.failing_alike`), read from the Scheduler's own reports;
    ``[]`` where the matrix read no red run. A test with a mistake of its own
    crashes before the implementation exists, which is red, and crashes the
    same way after it: the Failure Report names it, and nothing else changes.

    A test the Cross-check appended is left out: its red run was made with the
    implementation there, so failing as it did is what the round after the
    Cross-check is for, not a sign that the test is wrong. Its red run is not
    merged in, and its name is dropped besides.

    It runs inside the green gate's refusal and is a hint: whatever it meets —
    a report the parser refuses, facts it cannot read — it raises nothing and
    names nothing, and the verdict and the rest of the report are the gate's."""
    try:
        if "red" not in facts.matrix:
            return []
        green = _details(acceptance)
        rows = matrix.build(facts.matrix.get("base"), facts.matrix["red"], green,
                            stubbed=facts.matrix.get("stubbed"),
                            pattern=_assertion(facts), **facts.matrix["told"])
        appended = set((facts.matrix.get("cross") or {}).get("added") or ())
        return [name for name in matrix.failing_alike(rows, green)
                if name not in appended]
    except Exception as error:  # noqa: BLE001 — a hint never reaches a verdict
        debuglog.emit(COMPONENT, "scheduler.hint_failed",
                      **getattr(facts, "correlation", {}), hint="failing_alike",
                      error=f"{type(error).__name__}: {error}")
        return []


def _red_before_said(facts: _Facts, acceptance) -> str:
    """What the green gate's refusal says beside its verdict when existing
    tests that failed on the base commit fail in the refused run too
    (:func:`matrix.red_before_sentence`): which, what such a test has to do,
    and the way past one no implementation can make pass — its file left out
    of the Acceptance Command. ``""`` where the matrix read no red run.

    It runs inside the green gate's refusal and adds words to it, never a
    verdict: whatever it meets, it raises nothing and adds nothing."""
    try:
        if "red" not in facts.matrix:
            return ""
        rows = matrix.build(facts.matrix.get("base"), facts.matrix["red"],
                            _details(acceptance), stubbed=facts.matrix.get("stubbed"),
                            pattern=_assertion(facts), **facts.matrix["told"])
        return matrix.red_before_sentence(matrix.red_before(rows)) if rows.repairs else ""
    except Exception as error:  # noqa: BLE001 — words never reach a verdict
        debuglog.emit(COMPONENT, "scheduler.hint_failed",
                      **getattr(facts, "correlation", {}), hint="red_before",
                      error=f"{type(error).__name__}: {error}")
        return ""


def _matrix_green(facts: _Facts, run: _Run, checkout, acceptance) -> None:
    """Read the green run test by test, beside the base and the red runs."""
    mode = _matrix_mode(facts)
    if mode == "off" or "red" not in facts.matrix:
        if mode == "off":
            _gate_skipped(facts, run, "matrix", "gates.matrix.mode")
        return
    # The tests a cross-check added have their red run on the cross-check
    # commit; every other test has it on the test commit, as always.
    cross = (facts.matrix.get("cross") or {}).get("details")
    red = (matrix.with_cross(facts.matrix["red"], facts.matrix.get("stubbed"), cross,
                             facts.matrix.get("base"))
           if cross else facts.matrix["red"])
    # A test changed after its red run was never red as it now stands.
    altered = _test_changes(checkout, facts.matrix["red_commit"],
                            run.head_sha)["changed"]
    rows = matrix.build(facts.matrix.get("base"), red,
                        _details(acceptance), stubbed=facts.matrix.get("stubbed"),
                        pattern=_assertion(facts), altered=altered,
                        **facts.matrix["told"])
    _advise(facts, run, "matrix", matrix.green_problems(rows), mode,
            detail=f"{len(rows)} tests read")
    facts.matrix["rows"] = list(rows)
    # The rows with what they were read beside — for the summary's problems
    # and the pull request's list of the tests that were there.
    facts.matrix["rows_read"] = rows
    facts.matrix["altered"] = altered


# --- the proof run -----------------------------------------------------------------
#
# A test the test Stage retired — changed or removed — is held by one more run,
# with no model: the green commit exported, the base commit's version of the
# test files put over it, the Acceptance Command in a fresh Sandbox, the JUnit
# report read (``matrix.proof_entries``). A retired test that fails there,
# unchanged, is contradicted by the change. One that still passes was retired
# without need; one that failed on the base commit fails there whatever the
# Task changed, and removed, it is refused too. The refusal is final for the
# execution: the test files are frozen, so no implementation can mend the one
# or put back the other, and the human's requeue is the way back to the test
# Stage. The gate has no mode of its own: whatever the Scheduler knows to be
# retired is held to it.


def _blob_at(checkout, commit: str, path: str) -> bytes | None:
    """One file of one commit as bytes, or ``None`` when it is not there."""
    proc = checkout._run("cat-file", "blob", f"{commit}:{path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def _proof_files(facts: _Facts, checkout, retired: dict, gate: dict) -> dict:
    """``{path: bytes}`` — the base commit's version of every test file the
    Acceptance Command ran there: the files the base run's report names its
    tests by, and the files the test Stage changed or removed that the base
    commit holds — a module the tests import is run with them, and a report in
    another language names no file."""
    held = {path for _mode, _sha, path in checkout._tree(facts.base)}
    files = matrix.proof_files(_base_details(facts, checkout, gate), held,
                               _changed_files(checkout, facts.base, retired["commit"]))
    return {path: _blob_at(checkout, facts.base, path) for path in files}


def _proof_run(facts: _Facts, run: _Run, checkout, gate: dict) -> None:
    """Run the tests the Task retired, unchanged, against this green commit.

    Called after the green verdict and the green matrix passed, for a Task
    whose test Stage retired a test. A test the plain run could not collect —
    its file no longer imports — is read from the run made once more with the
    stub hook, as the red run does it, when the project stubs in Python. Both
    reports are kept; what they said is this attempt's and the package's,
    passed or refused; a refusal ends the position at once.
    """
    retired = facts.matrix.get("retired")
    if not retired or not retired.get("tests"):
        return
    acceptance, pattern = facts.plan["acceptance"], _assertion(facts)
    contents = _proof_files(facts, checkout, retired, gate)
    proof = getattr(facts, "proof", None)
    silent: list = []

    def made(name: str, command: str, prepare=None):
        with _tree(checkout, run.head_sha) as tree:
            gates.put_over(tree, contents)
            if prepare is not None:
                prepare(tree)
            again = gates.run_acceptance(tree, command, **gate)
        fact = None
        if proof is not None and again.report is not None:
            stored = f"junit/attempt-{run.attempt_id}-{name}.xml"
            proof.recorder.file(stored, again.report, attempt=run.attempt_id)
            fact = _report_fact(stored, again, run.head_sha)
            proof.reports[f"{name}-{run.attempt_id}"] = fact
        if again.report is None:
            # A run that wrote no report proves nothing; what it printed is
            # the only word of why, and the Failure Report quotes it.
            silent.append(f"The proof run wrote no JUnit report. Its output ended:"
                          f"\n{(again.output or '')[-OUTPUT_LIMIT // 2:]}")
        return _details(again), fact

    base = _base_details(facts, checkout, gate)
    plain, report = made("proof-run", acceptance)
    entries = matrix.proof_entries(retired, plain, base=base, pattern=pattern)
    stubbed = stubbed_report = paths = None
    if (matrix.proof_uncollected(entries) and _implementation_paths(facts)
            and _settings_of(facts).get("gates.matrix.stub") == "python"):
        paths = _implementation_paths(facts)
        stubbed, stubbed_report = made(
            "proof-run-stubbed", redstub.command(acceptance, paths), redstub.write)
        entries = matrix.proof_entries(retired, plain, stubbed, base=base,
                                       pattern=pattern)
    problems = matrix.proof_problems(entries, plain, stubbed, retired=retired)
    run.proof_run = {
        "attempt": run.attempt_id, "commit": run.head_sha, "base": facts.base,
        # The base commit's files that were put over the export.
        "files": sorted(contents), "assertion": pattern,
        "report": report, "stubbed": stubbed_report, "stub_paths": paths,
        # The base run the tests' ends there were read from.
        "base_report": (proof.reports.get("base") if proof is not None else None),
        "tests": entries, "problems": problems,
        # The same sentences as a later execution's Task Briefing may carry
        # them: none quotes what a run printed.
        "told": matrix.proof_problems(entries, plain, stubbed, retired=retired,
                                      quote=False),
        # The rule the run was read by: a test that failed on the base commit
        # is not retired on it alone. A proof run without the key was read
        # before that rule, and `verify` reads it by the rule before.
        "repairs": True}
    facts.matrix["proof_run"] = run.proof_run
    said = "; ".join(problems[:3]) + (
        f" (and {len(problems) - 3} more)" if len(problems) > 3 else "")

    def judge():
        if problems:
            # No implementation can mend a frozen test: no further attempt.
            run.final = True
            run.output = "\n".join([*silent[:1], *problems])
            raise gates.StageFailure(said, {"gate": matrix.PROOF_GATE, "detail": said})
    _check(facts, run, matrix.PROOF_GATE, judge,
           detail=f"{len(entries)} retired tests, each fails unchanged on the new"
                  f" implementation")


def _refused_before(facts: _Facts):
    """What the proof run said when it refused the execution before this one:
    its sentences, each naming a test that was retired without need or a
    removed test that failed on the base commit — or ``None``. They are the
    sentences kept for a briefing (``told``): where the Failure Report quotes a
    run's collection error, these say only that the error stands there.

    Read once per execution, from the queue: the last attempt of an earlier
    execution of this Task that the proof run refused. The human requeued the
    Task since; the test Workers of this execution are told what the gate
    found, test by test — also after an execution in between that ended some
    other way, where it stays as true as it was. The sentences are the Scheduler's
    own and quote no run, but they name tests a Worker named: they are scanned
    like any text that enters a briefing. Whatever goes wrong reading them, the Task runs
    without them.
    """
    if "refused_before" not in facts.matrix:
        found = None
        conn = facts.connection
        try:
            row = conn.execute(
                "SELECT evidence -> 'proof_run' -> 'told' FROM attempts"
                " WHERE task_id = %s AND epoch < %s AND outcome = 'fail'"
                " AND left(reason, %s) = %s ORDER BY id DESC LIMIT 1",
                (facts.task["id"], facts.correlation["epoch"],
                 len(matrix.PROOF_GATE) + 2, f"{matrix.PROOF_GATE}: ")).fetchone()
            conn.commit()
            if row and isinstance(row[0], list):
                found = [textscan.scan(str(sentence))[0] for sentence in row[0]] or None
        except Exception as error:  # noqa: BLE001 — a hint never ends a Task
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 — nor does a connection that is gone
                pass
            debuglog.emit(COMPONENT, "scheduler.hint_failed", **facts.correlation,
                          hint="refused_before",
                          error=f"{type(error).__name__}: {error}")
        facts.matrix["refused_before"] = found
    return facts.matrix["refused_before"]


def _criteria_red(facts: _Facts, run: _Run, acceptance) -> None:
    """Read the red run for a test per acceptance criterion.

    The criteria are the Task's own body's (``- K1: …``); a test names the one
    it proves in its name. Two rules: every criterion has a test, and no test
    names a criterion the Task does not have. A Task whose criteria carry no
    ids — filed before they had any, or by hand — is not traced, and says so.
    """
    resolved = _settings_of(facts)
    mode = resolved.get("gates.criteria.mode")
    known = criteria.of_body(facts.task.get("body"))
    if mode == "off" or not known:
        _gate_skipped(facts, run, "criteria",
                      "gates.criteria.mode" if mode == "off"
                      else "(the Task's criteria carry no ids)")
        return
    pattern = resolved.get("gates.criteria.pattern")
    stubbed = (facts.matrix.get("stubbed")
               if facts.matrix.get("red_attempt") == run.attempt_id else None)
    # The tests the base commit already held are another Task's: they are no
    # part of this Task's trace (criteria.trace).
    traced = criteria.trace(known, matrix.collected(_details(acceptance), stubbed),
                            pattern=pattern, existing=facts.matrix.get("base") or ())
    run.hint_fact = _untested_hint_fact(traced)
    _advise(facts, run, "criteria", criteria.problems(traced), mode,
            detail=f"{len(known)} criteria, each with a test")
    facts.matrix["criteria"] = {**traced, "pattern": pattern, "mode": mode}
    facts.matrix["criteria_attempt"] = run.attempt_id


def _criteria_section(facts: _Facts) -> str:
    """Which test proves which criterion, as the pull request shows it."""
    traced = facts.matrix.get("criteria")
    if not traced:
        return ""
    proven = sum(1 for entry in traced["criteria"].values() if entry["tests"])
    return (f"\n\nAcceptance criteria — {proven} of {len(traced['criteria'])}"
            f" with a test:\n\n{criteria.table(traced)}\n")


# --- the hint "possible Specification problem" -------------------------------------
#
# What an attempt shows is read at the gate that reads it, kept with the
# attempt only when that gate refused it, and added up when the Task ends
# failed (``agentctl/spec_hint.py``). Every function here is a hint: it raises
# nothing into a gate and changes no verdict, retry, budget, state or class.


def _retired_hint_fact(facts: _Facts, rows) -> dict | None:
    """Pattern a: the existing tests a `feature`'s test attempt retired."""
    return spec_hint.retired_fact(rows, _task_type(facts))


def _red_existing_hint_fact(facts: _Facts, acceptance) -> dict | None:
    """Pattern b, read inside the green gate's refusal from the matrix rows of
    the refused run; None where the matrix read no red run, and on anything it
    cannot read."""
    try:
        if "red" not in facts.matrix:
            return None
        rows = matrix.build(facts.matrix.get("base"), facts.matrix["red"],
                            _details(acceptance), stubbed=facts.matrix.get("stubbed"),
                            pattern=_assertion(facts), **facts.matrix["told"])
        return spec_hint.red_existing_fact(rows)
    except Exception as error:  # noqa: BLE001 — a hint never reaches a verdict
        debuglog.emit(COMPONENT, "scheduler.hint_failed",
                      **getattr(facts, "correlation", {}), hint="specification_hint",
                      error=f"{type(error).__name__}: {error}")
        return None


def _untested_hint_fact(traced) -> dict | None:
    """Pattern c: the criteria the criteria gate found no test for."""
    return spec_hint.untested_fact(traced)


def _hint_evidence(run: _Run) -> dict:
    """What a refused attempt's ``evidence`` keeps for the hint: the pattern it
    showed at the gate that refused it, or nothing."""
    fact = spec_hint.shown(run.gate, run.hint_fact)
    return {"specification_hint": fact} if fact else {}


def _specification_hint(conn, facts: _Facts, run: _Run) -> dict | None:
    """The hint the failed attempts of the position that ended the Task add up
    to, or None.

    The position's attempts are read from the queue: this execution's attempts
    of the Worker, started from the commit this run started from — a round after
    a cross-check is a position of its own — that did not pass. What each
    showed is what its ``evidence`` kept. A caller without a queue has none.
    """
    try:
        if conn is None or run.worker.get("id") is None:
            return None
        attempts = [{"id": row["id"], "outcome": row["outcome"],
                     "fact": (row.get("evidence") or {}).get("specification_hint")}
                    for row in queue.attempts_for(conn, facts.task["id"],
                                                  facts.correlation["epoch"],
                                                  run.worker["id"])
                    if row.get("base_sha") == run.start
                    and row.get("outcome") in ("fail", "infra_error")]
        # The run that ended the Task must be the last attempt of the series:
        # a Task ended by a run of another kind gets no hint.
        hint = spec_hint.decide(attempts, ending=run.attempt_id,
                                position=run.position, stage=run.stage["type"],
                                epoch=facts.correlation["epoch"],
                                spec_version=facts.task.get("spec_version"))
    except Exception as error:  # noqa: BLE001 — a hint never ends a Task
        debuglog.emit(COMPONENT, "scheduler.hint_failed", **facts.correlation,
                      hint="specification_hint",
                      error=f"{type(error).__name__}: {error}")
        return None
    debuglog.emit(COMPONENT, "scheduler.specification_hint", **facts.correlation,
                  position=run.position, added=hint is not None,
                  pattern=hint["pattern"] if hint else None,
                  attempts=[attempt["id"] for attempt in attempts],
                  tests=hint["tests"] if hint else [],
                  criteria=sorted(hint["criteria"]) if hint else [])
    return hint


def _earlier_hint(facts: _Facts) -> str | None:
    """The words of the hint the execution right before this one ended failed
    with, as the claimed row holds it — or None.

    Only that execution's hint, and only while the Specification is the version
    the hint was computed on: an execution between them (one that went green and
    was requeued from `needs_rebase`, one the reaper took back) or a revision of
    the Specification since makes it a statement about something that no longer
    stands.
    """
    task = facts.task or {}
    hint = task.get("specification_hint")
    if not isinstance(hint, dict) or not hint.get("text"):
        return None
    epoch = facts.correlation.get("epoch")
    if epoch is None or hint.get("epoch") is None \
            or int(hint["epoch"]) != int(epoch) - 1:
        return None
    if hint.get("spec_version") != task.get("spec_version"):
        return None
    return str(hint["text"])


def _changed_lines(facts: _Facts, run: _Run, checkout) -> dict:
    """The lines the implementation Stage changed, per file, from git.

    From the commit the Stage's first Worker started on to the commit under
    judgment, and only files an implementation Worker's paths name — never a
    test file, whose lines are not what the tests are there to look at.
    """
    start = next((earlier.start for earlier in facts.runs
                  if earlier.stage["type"] == "implementation"), run.start)
    diff = checkout._run("diff", "-U0", "--no-renames", start, run.head_sha,
                         check=False).stdout
    allowed = _implementation_paths(facts)
    return {path: lines for path, lines in proofs.changed_lines(diff).items()
            if any(gates.matches(path, pattern) for pattern in allowed)}


def _minimum(facts: _Facts, run: _Run, name: str, measured, minimum, what: str) -> None:
    """Hold one measurement to the project's minimum, when it named one.

    Without a minimum the measurement is advisory: one event, no refusal. With
    one it is a gate like any other — and a measurement that measured nothing
    (no executable changed line, no mutant) has nothing to fall short with.
    """
    problems = []
    if minimum is not None and measured is not None and measured < minimum:
        problems = [f"{what} is {measured:g} %, and this project asks for {minimum} %"]
    _advise(facts, run, name, problems, "required" if minimum is not None else "advisory",
            detail=f"{what}: " + ("nothing to measure" if measured is None
                                  else f"{measured:g} %"))


def _proofs_on_the_change(facts: _Facts, run: _Run, checkout, tree, gate: dict) -> None:
    """Coverage and mutation of the changed lines, after the Stage is green.

    Both are advisory unless the project names a minimum. They run last: both
    write into the export, and nothing judges it afterwards.
    """
    resolved = _settings_of(facts)
    cover = resolved.get("proof.coverage.mode") != "off"
    # A refactor's score is compared with the one before it, so it is measured
    # whatever the project says about the advisory measurement — and over the
    # whole of the files it changed, because "before" has no changed lines.
    compared = (_task_type(facts) == specs.REFACTOR
                and resolved.get("proof.refactor.mutation") != "off")
    mutate = resolved.get("proof.mutation.mode") != "off" or compared
    if not cover:
        _gate_skipped(facts, run, "coverage", "proof.coverage.mode")
    if not mutate:
        _gate_skipped(facts, run, "mutation", "proof.mutation.mode")
    if not (cover or mutate):
        return
    changed = _changed_lines(facts, run, checkout)
    sized = {key: value for key, value in gate.items() if key == "limits"}
    if cover:
        measured = proofs.measure_coverage(
            tree, facts.plan["acceptance"], changed, image=gate["image"],
            labels=gate["labels"], timeout=gate["timeout"], **sized,
            command=resolved.get("proof.coverage.command"))
        facts.matrix["coverage"] = measured
        _minimum(facts, run, "coverage", measured["percent"],
                 resolved.get("proof.coverage.min"), "coverage of the changed lines")
    if mutate:
        if compared:
            changed = _whole_files(checkout, run.head_sha, _refactored(facts, run, checkout))
        measured = proofs.measure_mutation(
            tree, facts.plan["acceptance"], changed, image=gate["image"],
            labels=gate["labels"], **sized,
            timeout=resolved.get("proof.mutation.timeout"),
            max_mutants=resolved.get("proof.mutation.max_mutants"),
            budget=resolved.get("proof.mutation.budget"),
            command=resolved.get("proof.mutation.command"))
        if compared:
            measured["scope"] = "files"
        facts.matrix["mutation"] = measured
        _minimum(facts, run, "mutation", measured["score"],
                 resolved.get("proof.mutation.min_score"),
                 "the mutation score of the changed lines")


def _proofs_section(facts: _Facts) -> str:
    """The two measurements, as the pull request shows them."""
    lines = []
    cover = facts.matrix.get("coverage")
    if cover is not None:
        if cover["percent"] is None:
            lines.append("- coverage of the changed lines: no executable line changed")
        else:
            lines.append(f"- coverage of the changed lines: {cover['percent']:g} %"
                         f" ({cover['covered']} of {cover['lines']})")
            for name, entry in cover["files"].items():
                if entry["uncovered"]:
                    shown = ", ".join(map(str, entry["uncovered"][:20]))
                    lines.append(f"  - `{name}` not executed: {shown}"
                                 + (" …" if len(entry["uncovered"]) > 20 else ""))
    mutation = facts.matrix.get("mutation")
    if mutation is not None:
        what = "files" if mutation.get("scope") == "files" else "lines"
        if mutation["score"] is None:
            lines.append(f"- mutation of the changed {what}: no mutant"
                         + (f" ({mutation['stopped']})" if mutation["stopped"] else ""))
        else:
            lines.append(f"- mutation of the changed {what}: {mutation['score']:g} %"
                         f" ({mutation['killed']} of {mutation['run']} mutants killed"
                         + (f"; {mutation['stopped']}" if mutation["stopped"] else "") + ")")
            for survivor in mutation["survivors"][:15]:
                lines.append(f"  - survived: `{survivor['file']}:{survivor['line']}`"
                             f" {survivor['mutation']}")
            if len(mutation["survivors"]) > 15:
                lines.append(f"  - … {len(mutation['survivors']) - 15} more")
        # What the Mutation Worker made of the survivors, below the score it
        # started from.
        lines += _strengthen_lines(facts.matrix.get("strengthen"))
    if not lines:
        return ""
    return "\n\nProofs on the changed lines — advisory unless the project sets a" \
           " minimum:\n\n" + "\n".join(lines) + "\n"


# --- the cross-check ------------------------------------------------------------------
#
# Tests and implementation come from one specification, and the implementation
# is held to its tests: what the test Worker did not show, nobody is asked for.
# In the bmd comparison of 2026-12-09 that cost every lost point — a reader
# narrower than its contract, and every gate green — and measured again the
# same Task read 8, 12 and 9 of 12 hidden documents, narrow somewhere else each
# time. The cross-check is the Worker that looks: against the green
# implementation it tries inputs the specification allows, and what the
# implementation gets wrong it appends, as tests, to the Task's test files.
#
# Its tests are held to what a test Worker's are, read against real code
# instead of a stub: each fails on the implementation as it is — at an assertion
# or by a crash, as at the test gate — and nothing that was green is
# disturbed. The files then freeze as they stand
# — the bytes that were frozen stay a prefix of them — and the implementation
# Stage's Workers run once more. One round: what a second look would find is
# the next Task's.
#
# The cross-check's own failure is its own. A Worker that could not write a
# test that holds is no reason to refuse an implementation that was green; the
# pull request says it did not finish. The round after it is the
# implementation's: tests it cannot make pass refuse the Task like any red
# green gate.


def _cross_check(conn, claim, project, deps, checkout, facts: _Facts, stage) -> None:
    """Run the cross-check of a Task that asks for one, and the round after it."""
    worker = next((entry for entry in stage["workers"]
                   if entry["profile"] == stages.CROSSCHECK_PROFILE), None)
    tested = next((entry for entry in facts.plan["stages"]
                   if entry["type"] == "test"), None)
    built = next((entry for entry in facts.plan["stages"]
                  if entry["type"] == "implementation"), None)
    if worker is None or tested is None or built is None:
        return
    against = checkout.head()
    paths = list(dict.fromkeys(path for entry in tested["workers"]
                               for path in entry.get("paths") or ()))
    position = {**worker, "paths": paths}
    try:
        _position(conn, claim, project, deps, checkout, facts,
                  {**stage, "type": CROSSCHECK, "workers": [position]}, position)
    except _Refused as refused:
        # Its own failure: the implementation stays as it was accepted, and
        # the pull request says the cross-check did not finish.
        checkout.reset_to(against)
        run = refused.run
        facts.matrix["cross"] = {
            "attempt": run.attempt_id, "added": [], "files": [],
            "problem": f"{run.gate}: {run.detail}".strip(": ") or "did not finish"}
        debuglog.emit(COMPONENT, "crosscheck.unfinished", **facts.correlation,
                      attempt=run.attempt_id, reason=facts.matrix["cross"]["problem"])
        return
    cross = facts.matrix.setdefault("cross", {"added": [], "files": []})
    cross["against"] = against
    if not cross.get("added"):
        return
    for entry in built["workers"]:
        counted = _attempt_counts(conn, facts.task["id"], claim.epoch, entry["id"])
        _position(conn, claim, project, deps, checkout, facts, built, entry,
                  first_attempt=counted["total"], after_crosscheck=True)


def _judge_crosscheck(conn, view, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The cross-check's gate: appended tests, each red on the implementation."""
    checkout = view.checkout
    task_id = facts.task["id"]
    epoch = facts.correlation["epoch"]
    changes = run.changes
    labels, image = _labels(facts, "gate"), view.image
    limits = {} if _limits(facts) is None else {"limits": _limits(facts)}
    timeout = _settings_of(facts).get("limits.acceptance_timeout")
    cross = {"attempt": run.attempt_id, "added": [], "files": [], "problem": ""}

    if not changes:
        # Nothing found is an answer: no commit, and no further round.
        _check(facts, run, CROSSCHECK, lambda: None, detail="no test added")
        facts.matrix["cross"] = cross
        return attempt.AttemptGate()

    _check(facts, run, "paths",
           lambda: gates.check_paths(changes, run.worker["paths"],
                                     protected=facts.docs_protected))
    _check_units(facts, checkout, run)
    frozen = _frozen(facts)
    run.head_sha = checkout.commit(f"Task {task_id}: cross-check tests")
    changed = [path for _status, path in changes]
    _check(facts, run, "append",
           lambda: _appended_only(checkout, run.start, run.head_sha, changes, frozen),
           detail=", ".join(changed))
    with _tree(checkout, run.head_sha) as tree:
        # Every frozen file the cross-check was not handed is as frozen for it
        # as for anybody.
        others = {path: digest for path, digest in frozen.items()
                  if path not in changed}
        _check(facts, run, "frozen", lambda: gates.check_frozen(tree, others),
               detail=_frozen_detail(others))
        parsed = [path for path in changed if path.endswith(_PARSED_SUFFIXES)]
        if _settings_of(facts).get("gates.parse"):
            _check(facts, run, "parse",
                   lambda: gates.check_parse(tree, parsed, image=image,
                                             labels=labels, **limits),
                   detail=", ".join(parsed))
        acceptance = gates.run_acceptance(tree, facts.plan["acceptance"],
                                          image=image, labels=labels,
                                          timeout=timeout, **limits)
        run.exit_code, run.tests, run.output = _summarise(acceptance)
        _record_report(facts, run, acceptance)
        _offline(facts, run, acceptance)
        now = _details(acceptance)
        before = facts.matrix.get("green") or {}
        # What no earlier run of the Task held, the cross-check added. Where
        # the matrix was not read, the implementation's green run says what
        # was there.
        added = (matrix.cross_added(facts.matrix["red"], facts.matrix.get("stubbed"),
                                    now, facts.matrix.get("base"))
                 if "red" in facts.matrix else
                 matrix.cross_added(before, None, now))
        _advise(facts, run, CROSSCHECK,
                matrix.cross_problems(before, now, added, pattern=_assertion(facts)),
                "required", detail=f"{len(added)} tests added, each red on the"
                                   f" implementation as it is")
        known = criteria.of_body(facts.task.get("body"))
        mode = _settings_of(facts).get("gates.criteria.mode")
        if known and mode != "off":
            traced = criteria.trace(known, added,
                                    pattern=_settings_of(facts).get(
                                        "gates.criteria.pattern"))
            _advise(facts, run, "criteria",
                    [f"{test} names {', '.join(ids)}, which the Task does not have"
                     for test, ids in traced["unknown"].items()]
                    + [f"{test} names no criterion: a cross-check test carries the"
                       f" id of the criterion it rests on"
                       for test in traced["untraced"]], mode,
                    detail=f"{len(added)} cross-check tests, each naming a criterion")
    # The files as they now stand are the frozen ones: a second record beside
    # the test gate's, and the newer one is what every later gate reads.
    queue.freeze(conn, task_id, epoch, run.attempt_id,
                 {path: checkout.file_hash(path) for path in changed})
    appended = "".join(
        (_text_at(checkout, run.head_sha, path) or "")[
            len(_text_at(checkout, run.start, path) or ""):]
        for path in changed)
    cross.update(added=sorted(added), files=changed, details=now,
                 commit=run.head_sha, rests_on=_rests_on_tests(appended))
    facts.matrix["cross"] = cross
    return attempt.AttemptGate(exit_code=run.exit_code, junit=acceptance.junit)


def _appended_only(checkout, start: str, head: str, changes, frozen, *,
                   who: str = "a cross-check") -> None:
    """Every change of a cross-check — or of ``who`` — is an append to a
    frozen test file.

    The file as it was frozen is a prefix of the file as it now stands, so no
    test that was proven red and green has moved by a byte. For a Python file
    the appended part may not define a name the file already holds — a later
    ``def test_x`` replaces the earlier one, which a prefix cannot see.
    """
    problems = []
    for status, path in changes:
        if status != "M" or path not in frozen:
            problems.append(f"{path} is not one of the Task's frozen test files — "
                            f"{who} appends to those and adds no file")
            continue
        before = _text_at(checkout, start, path) or ""
        after = _text_at(checkout, head, path) or ""
        if not after.startswith(before):
            problems.append(f"{path} was changed above its end — {who}"
                            f" appends, and what the file held stays as it was")
            continue
        if not after[len(before):].strip():
            problems.append(f"{path} gained nothing but white space")
            continue
        if path.endswith(".py"):
            problems += [f"{path} defines {name} again — the file already holds"
                         f" it, and the later definition would replace it"
                         for name in _redefined(before, after)]
    if problems:
        said = "; ".join(problems[:3])
        raise gates.StageFailure(said, {"gate": "append", "detail": said})


def _redefined(before: str, after: str) -> list:
    """The top-level names of ``before`` that the appended part defines again."""
    import ast
    try:
        old, new = ast.parse(before), ast.parse(after)
    except SyntaxError:
        return []                   # the parse gate says so, in its own words
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    held = {node.name for node in old.body if isinstance(node, kinds)}
    cut = before.count("\n")
    return sorted({node.name for node in new.body
                   if isinstance(node, kinds) and node.lineno > cut
                   and node.name in held})


#: A test with the comment lines that stand directly above it.
_RESTS_ON = re.compile(r"((?:^[ \t]*#[^\n]*\n)+)(?:^[ \t]*@[^\n]*\n)*"
                       r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", re.MULTILINE)
#: How much of one test's comment the pull request quotes.
RESTS_ON_CHARS = 400


def _rests_on_tests(appended: str) -> dict:
    """``{test name: the comment above it}`` for the appended tests that have one.

    The cross-check is told to quote, above each test, the sentence of the
    specification it rests on. It is model text and proves nothing: it is what
    the human reads to see whether a test asks for what the specification says.
    """
    found = {}
    for comment, name in _RESTS_ON.findall(appended):
        lines = [line.strip().lstrip("#").strip() for line in comment.splitlines()]
        found[name] = " ".join(line for line in lines if line)[:RESTS_ON_CHARS]
    return found


def _crosscheck_section(facts: _Facts) -> str:
    """The cross-check as the pull request shows it; '' for a Task without one."""
    cross = facts.matrix.get("cross")
    if cross is None:
        return ""
    head = ("\n\nCross-check — tests appended against the green implementation,"
            " then one more implementation round:\n\n")
    if cross.get("problem"):
        return head + (f"- not finished: {cross['problem']}. The implementation is"
                       f" the one its own tests accepted.\n")
    added = cross.get("added") or []
    if not added:
        return head + "- no test added: the cross-check found nothing.\n"
    rests = cross.get("rests_on") or {}
    lines = [f"- {len(added)} tests appended to {', '.join(cross.get('files') or [])};"
             f" each was red on the implementation before it and is green now. What"
             f" each rests on"
             f" is the cross-check's own words — read them against the"
             f" specification:"]
    for test in added[:40]:
        name = test.rsplit("::", 1)[-1].split("[", 1)[0]
        quoted = rests.get(name)
        lines.append(f"  - `{test}`" + (f" — {quoted}" if quoted else
                                        " — (no sentence quoted)"))
    if len(added) > 40:
        lines.append(f"  - … {len(added) - 40} more")
    return head + "\n".join(lines) + "\n"


# --- the Mutation Worker -------------------------------------------------------------
#
# The mutation measurement says which small changes to the changed lines the
# Task's tests did not notice. Reported only, a fifth of the mutants survived
# in the median of the measured runs, in suites every gate had accepted. The
# survivors are therefore a Worker's targets: after the measurement — and so
# after a cross-check and its round — one attempt on the profile of the Task's
# first test writer is handed them, each with its file, its line and the
# statement as it reads and as the mutant has it, and appends tests to the
# Task's own test files.
#
# It is never the Worker that wrote the implementation: it is an attempt of its
# own, with its own Sandbox and a briefing of its own, and its conversation
# begins with that briefing. It reads what a cross-check reads — the tree of
# the green commit, the implementation included — and may change what a
# cross-check may: the test Stage's paths, by appending to the frozen files.
#
# Its gate uses no model. Everything that was green is still there and green,
# and nothing but the Task's test files changed; every appended test passes on
# the implementation as it is; and every appended test fails against at least
# one surviving mutant — the Acceptance Command run against each survivor with
# the new tests, read test by test as a red run is read. The files then freeze
# as they stand. The implementation Stage does not run again.
#
# It never fails the Task. A Worker that does not finish, an endpoint that
# refuses, a test the gate refuses: the checkout goes back to the green commit,
# nothing is appended, and the Task goes on as it was. One attempt, no retry.


def _strengthen_position(plan) -> tuple | None:
    """The Mutation Worker's Stage and Worker, as the Scheduler runs them, or
    ``None`` for a Task with no test writer.

    Neither is a row of the plan: the Stage stands where the report Stage does
    — the Worker runs when that Stage begins, before its own Workers — with
    this Stage type, and the Worker is the profile of the Task's first test
    writer with every test writer's paths.
    """
    tested = next((entry for entry in plan["stages"] if entry["type"] == "test"), None)
    reported = next((entry for entry in plan["stages"] if entry["type"] == "report"),
                    None)
    if tested is None or reported is None or not tested.get("workers"):
        return None
    paths = list(dict.fromkeys(path for entry in tested["workers"]
                               for path in entry.get("paths") or ()))
    worker = {"id": None, "ordinal": 1, "profile": tested["workers"][0]["profile"],
              "paths": paths}
    return {**reported, "id": None, "type": STRENGTHEN, "workers": [worker]}, worker


def _strengthen_skip(facts: _Facts) -> str:
    """Why this Task gets no Mutation Worker, or ``""`` when it gets one.

    It acts only where the built-in mutator measured the lines a Task with
    tests of its own changed, and left survivors it recorded with their texts.
    """
    resolved = _settings_of(facts)
    measured = facts.matrix.get("mutation")
    if facts.matrix.get(STRENGTHEN) is not None:
        return "it ran once already"
    if not resolved.get("proof.mutation.strengthen"):
        return "proof.mutation.strengthen is off"
    if measured is None:
        return "no mutation measurement was made"
    if resolved.get("proof.mutation.command"):
        return ("the project's own mutation command measured, and its mutants"
                " cannot be run again here")
    if measured.get("scope") == "files":
        return "a refactor's measurement is compared with the one before it"
    if _task_type(facts) == specs.PROTECTED:
        # Even one with a test Stage: its approval names what it may change,
        # and no Worker after the implementation is part of what was approved.
        return ("a protected Task changes what its approval allows, and that names"
                " no Worker after the implementation")
    if _strengthen_position(facts.plan) is None:
        return "the Task has no test Stage, so there is no test writer's profile"
    if _last_passed(facts, "test") is None or _last_passed(facts, "implementation") is None:
        return "the Task has no test commit and no implementation commit"
    survivors = measured.get("survivors") or []
    if not survivors:
        return "no mutant survived"
    if not all(isinstance(found, dict) and found.get("changed") for found in survivors):
        return "the survivors carry no text to run them again by"
    return ""


def _strengthen(conn, claim, project, deps, checkout, facts: _Facts) -> None:
    """Hand the surviving mutants to the Mutation Worker, once."""
    skip = _strengthen_skip(facts)
    if skip:
        if facts.matrix.get("mutation") is not None:
            debuglog.emit(COMPONENT, "strengthen.skipped", **facts.correlation,
                          reason=skip)
        return
    stage, position = _strengthen_position(facts.plan)
    against = checkout.head()
    before = proofs.score_of(facts.matrix["mutation"])
    try:
        _position(conn, claim, project, deps, checkout, facts, stage, position,
                  once=True)
    except _Refused as refused:
        # Its own failure: nothing is appended, the checkout is the green
        # commit again, and the Task goes on as it was.
        checkout.reset_to(against)
        run = refused.run
        problem = f"{run.gate}: {run.detail}".strip(": ") or "did not finish"
        facts.matrix[STRENGTHEN] = {"attempt": run.attempt_id, "problem": problem,
                                    "added": [], "files": [], "against": against,
                                    "before": before}
        debuglog.emit(COMPONENT, "strengthen.unfinished", **facts.correlation,
                      attempt=run.attempt_id, reason=problem)
        return
    run = facts.runs[-1]
    found = dict(run.strengthen or {})
    read = found.pop("_matrix", None)
    facts.matrix[STRENGTHEN] = found
    if read is not None:
        # The matrix with the appended tests in it: their red run is the run
        # against a mutant, their green run the run on this commit.
        facts.matrix.update(rows=list(read["rows"]), rows_read=read["rows"],
                            altered=read["altered"])
    debuglog.emit(COMPONENT, "strengthen.finished", **facts.correlation,
                  attempt=run.attempt_id, added=len(found.get("added") or ()),
                  killed=len(found.get("killed") or ()),
                  left=len(found.get("left") or ()),
                  before=before.get("score"),
                  after=(found.get("after") or before).get("score"))


def _judge_strengthen(conn, view, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The Mutation Worker's gate; whatever goes wrong in it refuses the
    attempt and never the Task."""
    try:
        return _strengthen_gate(conn, view, facts, run)
    except (gates.StageFailure, SandboxError, CheckoutError, _Abandoned,
            attempt.AttemptCancelled):
        raise
    except Exception as error:  # noqa: BLE001 — this Worker never fails the Task
        said = f"the gate could not judge the attempt: {type(error).__name__}: {error}"
        debuglog.emit(COMPONENT, "scheduler.gate", **facts.correlation,
                      attempt=run.attempt_id, position=run.position,
                      gate=STRENGTHEN, passed=False, detail=said)
        raise gates.StageFailure(said, {"gate": STRENGTHEN, "detail": said}) from None


def _strengthen_gate(conn, view, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """Appended tests, green on the implementation, each red against a mutant."""
    checkout = view.checkout
    task_id = facts.task["id"]
    epoch = facts.correlation["epoch"]
    changes = run.changes
    labels, image = _labels(facts, "gate"), view.image
    limits = {} if _limits(facts) is None else {"limits": _limits(facts)}
    resolved = _settings_of(facts)
    measured = facts.matrix["mutation"]
    found = run.strengthen

    if not changes:
        # Every survivor left is an answer: no commit, and nothing to freeze.
        _check(facts, run, STRENGTHEN, lambda: None, detail="no test added")
        return attempt.AttemptGate()

    # Nothing outside the Task's test files changed, and in them nothing that
    # was frozen: every change is an append to a frozen file.
    _check(facts, run, "paths",
           lambda: gates.check_paths(changes, run.worker["paths"],
                                     protected=facts.docs_protected))
    _check_units(facts, checkout, run)
    frozen = _frozen(facts)
    run.head_sha = checkout.commit(f"Task {task_id}: tests against surviving mutants")
    changed = [path for _status, path in changes]
    _check(facts, run, "append",
           lambda: _appended_only(checkout, run.start, run.head_sha, changes, frozen,
                                  who="the Mutation Worker"),
           detail=", ".join(changed))
    pattern = _assertion(facts)
    survivors = [dict(survivor) for survivor in measured["survivors"]]
    implemented = _last_passed(facts, "implementation")
    with _tree(checkout, run.head_sha) as tree:
        others = {path: digest for path, digest in frozen.items()
                  if path not in changed}
        _check(facts, run, "frozen", lambda: gates.check_frozen(tree, others),
               detail=_frozen_detail(others))
        parsed = [path for path in changed if path.endswith(_PARSED_SUFFIXES)]
        if resolved.get("gates.parse"):
            _check(facts, run, "parse",
                   lambda: gates.check_parse(tree, parsed, image=image,
                                             labels=labels, **limits),
                   detail=", ".join(parsed))
        # The implementation as it is, with the appended tests: everything
        # that was green is still there and green, and every new test passes.
        acceptance = gates.run_acceptance(
            tree, facts.plan["acceptance"], image=image, labels=labels,
            timeout=resolved.get("limits.acceptance_timeout"), **limits)
        run.exit_code, run.tests, run.output = _summarise(acceptance)
        _record_report(facts, run, acceptance)
        _offline(facts, run, acceptance)
        now = _details(acceptance)
        before = facts.matrix.get("green") or {}
        added = matrix.appended(before, now)
        _advise(facts, run, STRENGTHEN, matrix.appended_problems(before, now, added),
                "required", detail=f"{len(added)} tests appended, each passing on"
                                   f" the implementation as it is")
        _check(facts, run, "green",
               lambda: gates.verdict_green(
                   acceptance, queue.red_tests(conn, task_id, epoch),
                   red_skipped=queue.red_skipped(conn, task_id, epoch),
                   max_new_skips=resolved.get("gates.green.max_new_skips")),
               detail=_tests_detail(run.tests))
        # The green run, made again as often as the implementation's is: an
        # appended test that does not end the same every time is refused.
        repeats = _strengthen_repeat(facts, run, tree, acceptance, {
            "image": image, "labels": labels,
            "timeout": resolved.get("limits.acceptance_timeout"), **limits})
        # The project's own checks of its test files, on this commit.
        _strengthen_checks(facts, run, tree, image, labels, limits)
        # The same suite against each surviving mutant, after one control run
        # per file: a test that fails against none of them — or fails on how
        # the file is written — notices none of them.
        candidates = proofs.candidates(
            tree, _changed_lines(facts, implemented, checkout))
        chosen = [proofs.find_mutant(candidates, survivor) for survivor in survivors]
        made = proofs.against(
            tree, facts.plan["acceptance"], chosen, image=image, labels=labels,
            **limits, timeout=resolved.get("proof.mutation.timeout"),
            budget=resolved.get("proof.mutation.budget"))
    runs = [junit.details(entry["report"]) if entry and entry["report"] else None
            for entry in made["runs"]]
    controls = {entry["file"]: (junit.details(entry["run"]["report"])
                                if entry["run"] and entry["run"]["report"] else None)
                for entry in made["controls"]}
    allowed = matrix.counted(added, [mutant["file"] if mutant else None
                                     for mutant in chosen], controls)
    red = matrix.mutant_red(added, runs, pattern=pattern, counted=allowed)
    said = made["stopped"]
    _advise(facts, run, "mutants",
            [problem + (f" ({said})" if said else "") for problem in
             matrix.unnoticed_problems(added, red, mutants=len(survivors),
                                       controls=controls)],
            "required", detail=f"{len(added)} appended tests, each failing against"
                               f" a surviving mutant")
    read = None
    mode = _matrix_mode(facts)
    if mode != "off" and "red" in facts.matrix:
        # The matrix with the appended tests: new, red against a mutant, green
        # on this commit — and no earlier test changed by what was appended.
        cross = (facts.matrix.get("cross") or {}).get("details")
        earlier = (matrix.with_cross(facts.matrix["red"], facts.matrix.get("stubbed"),
                                     cross, facts.matrix.get("base"))
                   if cross else facts.matrix["red"])
        altered = _test_changes(checkout, facts.matrix["red_commit"],
                                run.head_sha)["changed"]
        rows = matrix.build(facts.matrix.get("base"), matrix.with_appended(earlier, red),
                            now, stubbed=facts.matrix.get("stubbed"), pattern=pattern,
                            altered=altered, **facts.matrix["told"])
        _advise(facts, run, "matrix", matrix.green_problems(rows), mode,
                detail=f"{len(rows)} tests read")
        read = {"rows": rows, "altered": altered}
    # The mutants the appended tests now kill, each with the tests that fail
    # against it and the report of that run, and the mutants left. Each keeps
    # its number among the measurement's survivors, by which its report is
    # named.
    proof = getattr(facts, "proof", None)
    killed, left = [], []
    for number, (survivor, details, entry, tests) in enumerate(
            zip(survivors, runs, made["runs"], allowed), start=1):
        noticed = matrix.noticing(details, added, pattern=pattern, counted=tests)
        if not noticed:
            left.append({**survivor, "number": number})
            continue
        fact = {**survivor, "number": number, "tests": noticed, "report": None}
        if proof is not None:
            name = f"junit/attempt-{run.attempt_id}-mutant-{number}.xml"
            proof.recorder.file(name, entry["report"], attempt=run.attempt_id)
            fact["report"] = _report_fact(
                name, gates.AcceptanceRun(entry["exit_code"], junit.parse(entry["report"]),
                                          "", entry["report"]), run.head_sha)
        killed.append(fact)
    found.update(
        added=sorted(added), files=changed, commit=run.head_sha, assertion=pattern,
        # The record each extended file had: what the implementation commit
        # holds, where the newer record is the file as it now stands.
        frozen_before={path: frozen[path] for path in changed},
        report=(proof.reports.get(run.attempt_id) if proof is not None else None),
        after=proofs.score_after(measured, len(killed)),
        killed=killed, left=left, stopped=said, repeats=repeats,
        # The control runs, one per file the survivors change: the file only
        # rewritten from its syntax tree, as each mutant of it is written.
        controls=_strengthen_controls(facts, run, made["controls"]))
    if read is not None:
        found["_matrix"] = read
    # The files as they now stand are the frozen ones. Last, after everything
    # that can refuse: a record of files that never reach the branch would
    # fail every gate after it.
    queue.freeze(conn, task_id, epoch, run.attempt_id,
                 {path: checkout.file_hash(path) for path in changed})
    return attempt.AttemptGate(exit_code=run.exit_code, junit=acceptance.junit)


def _strengthen_repeat(facts: _Facts, run: _Run, tree, first, gate: dict):
    """The Mutation Worker's green run, made again ``gates.green.repeat``
    times in all, each in a fresh Sandbox; a test that does not end the same
    every time is the gate ``flaky``. The reports are kept and returned."""
    wanted = _settings_of(facts).get("gates.green.repeat")
    if wanted <= 1:
        _gate_skipped(facts, run, "flaky", "gates.green.repeat")
        return None
    proof = getattr(facts, "proof", None)
    runs, kept = [junit.cases(first.report) if first.report else {}], []
    for number in range(2, wanted + 1):
        again = gates.run_acceptance(tree, facts.plan["acceptance"], **gate)
        runs.append(junit.cases(again.report) if again.report else {})
        if proof is not None and again.report is not None:
            name = f"junit/attempt-{run.attempt_id}-green-{number}.xml"
            proof.recorder.file(name, again.report, attempt=run.attempt_id)
            kept.append(_report_fact(name, again, run.head_sha))
    problems = matrix.flaky(runs)

    def judge():
        if problems:
            run.output = "\n".join(problems)
            said = "; ".join(problems[:3])
            raise gates.StageFailure(said, {"gate": "flaky", "detail": said})
    _check(facts, run, "flaky", judge, detail=f"{wanted} runs end the same")
    return {"runs": wanted, "reports": kept}


def _strengthen_checks(facts: _Facts, run: _Run, tree, image, labels, limits) -> None:
    """The project's own checks of the test Stage (``gates.checks`` with
    ``stage: test``), on the Mutation Worker's commit, in the file's order:
    its commit holds test files, and those checks are the project's word on
    them. The first that refuses refuses the attempt, as on a test attempt."""
    for check in _settings_of(facts).checks("test"):
        def judge(check=check):
            try:
                gates.run_check(tree, check, image=image, labels=labels, **limits)
            except gates.StageFailure as failure:
                run.output = failure.facts.get("output", "")
                raise
        _check(facts, run, f"check:{check['name']}", judge, detail=check["command"])


def _strengthen_controls(facts: _Facts, run: _Run, made) -> list:
    """The control runs as the package keeps them: ``{file, report}`` each,
    the report stored beside the runs against the mutants."""
    proof = getattr(facts, "proof", None)
    kept = []
    for number, entry in enumerate(made, start=1):
        fact = None
        made_run = entry["run"]
        if proof is not None and made_run and made_run["report"]:
            name = f"junit/attempt-{run.attempt_id}-control-{number}.xml"
            proof.recorder.file(name, made_run["report"], attempt=run.attempt_id)
            fact = _report_fact(
                name, gates.AcceptanceRun(made_run["exit_code"],
                                          junit.parse(made_run["report"]), "",
                                          made_run["report"]), run.head_sha)
        kept.append({"file": entry["file"], "report": fact})
    return kept


def _strengthen_fact(found: dict) -> dict:
    """The Mutation Worker's attempt as its ``evidence`` keeps it: the numbers,
    and the names, without the reports."""
    kept = {"before": found.get("before"), "added": list(found.get("added") or ())}
    if found.get("added"):
        kept.update(after=found.get("after"), files=list(found.get("files") or ()),
                    killed=len(found.get("killed") or ()),
                    left=len(found.get("left") or ()))
    return kept


def _strengthen_messages(facts: _Facts):
    """What the Mutation Worker's briefing says about messages: every note
    another Worker gets, except the implementation Workers'. It judges the
    tests against the implementation, and hears nothing from who wrote it."""
    told = _briefing_messages(facts, STRENGTHEN)
    if told is None:
        return None
    incoming = [entry for entry in told["incoming"]
                if not str(entry.get("sender", "")).startswith("implementation ")]
    if not incoming and not told["outbox"]:
        return None
    return {**told, "incoming": incoming}


def _strengthen_runs(facts: _Facts):
    """The runs the matrix read the appended tests from, as the manifest names
    them; ``None`` where no test was appended."""
    found = facts.matrix.get(STRENGTHEN) or {}
    if not found.get("added"):
        return None
    return {"report": found.get("report"),
            "mutants": [entry.get("report") for entry in found.get("killed") or ()],
            # Which file each of those mutants changes, and the control run of
            # each file: a test is red against a mutant only where it passed
            # the control run of its file.
            "files": [entry.get("file") for entry in found.get("killed") or ()],
            "controls": found.get("controls") or []}


#: How much of the reason a Mutation Worker did not finish the pull request shows.
STRENGTHEN_PROBLEM_LIMIT = 300
#: How many mutants the pull request names on each side.
STRENGTHEN_SHOWN = 15


def _strengthen_lines(found) -> list:
    """What the Mutation Worker made of the survivors, as lines below the
    mutation score in the pull request; none for a Task it did not run in."""
    if not found:
        return []
    head = "- tests against the surviving mutants, by a Worker that did not write" \
           " the implementation: "
    if found.get("problem"):
        problem = " ".join(textscan.scan(found["problem"])[0].split())
        if len(problem) > STRENGTHEN_PROBLEM_LIMIT:
            problem = problem[:STRENGTHEN_PROBLEM_LIMIT - 1] + "…"
        return [f"{head}none appended — {problem}. The Task's tests are the ones its"
                f" test Stage froze."]
    added = found.get("added") or []
    if not added:
        return [f"{head}none appended — the Worker left every survivor."]
    before, after = found["before"], found["after"]

    def score(numbers) -> str:
        return "no score" if numbers.get("score") is None else f"{numbers['score']:g} %"
    lines = [f"{head}{len(added)} appended to {', '.join(found.get('files') or [])}."
             f" The mutation score was {score(before)} before"
             f" ({before['killed']} of {before['run']} mutants killed) and is"
             f" {score(after)} after ({after['killed']} of {after['run']})."]
    for entry in (found.get("killed") or [])[:STRENGTHEN_SHOWN]:
        tests = entry.get("tests") or []
        by = f"`{tests[0]}`" + (f" and {len(tests) - 1} more" if len(tests) > 1 else "")
        lines.append(f"  - now killed: `{entry['file']}:{entry['line']}`"
                     f" {entry['mutation']} — by {by}")
    if len(found.get("killed") or []) > STRENGTHEN_SHOWN:
        lines.append(f"  - … {len(found['killed']) - STRENGTHEN_SHOWN} more now killed")
    for entry in (found.get("left") or [])[:STRENGTHEN_SHOWN]:
        lines.append(f"  - left: `{entry['file']}:{entry['line']}` {entry['mutation']}")
    if len(found.get("left") or []) > STRENGTHEN_SHOWN:
        lines.append(f"  - … {len(found['left']) - STRENGTHEN_SHOWN} more left")
    if found.get("stopped"):
        lines.append(f"  - not every survivor was run against: {found['stopped']}")
    return lines


# --- the Model Worker of a code Task ------------------------------------------------
#
# In a project with an Architecture Model, a code Task whose change added a file
# no element covers, or an import the model has no relationship for — the facts
# behind the Findings `architecture-unmapped` and `architecture-dependency` —
# gets one more Worker on the `modelwriter` profile once the implementation is
# green, after the Mutation Worker and before the docs Worker. It is never the
# Worker that wrote the implementation: another attempt, with its own Sandbox,
# a conversation that begins with its own briefing, and none of the
# implementation Workers' notes. Its path gate admits the model's file and
# nothing else; for every other Worker the file stays a Protected Path. Its gate
# uses no model: the text passes the pre-screen and parses, the change only adds
# — every element, path glob and declared relationship of the model it started
# from is in the new one unchanged, an Implied Relationship of it not held — and
# every file the Task added is covered. Changing
# or removing what exists stays the owner's own commit. Its failure, an
# exhausted budget or a refusal never fails the Task: the checkout goes back to
# where it was, the model stays as it was, the Findings are reported as they
# always were, and the pull request says at its top that the model was not
# updated and why. A Task whose change the model already describes, and that
# states no intended architecture, runs no such Worker.
#
# A Task may state the architecture it is meant to add — elements by
# identifier, the element each stands in and its path globs, relationships by
# their two ends — in its body, which the owner approved. That statement is a
# third reason to run, and the Worker's briefing carries its identifiers so it
# uses them. Planned against built is then computed with no model from the
# statement and the model before and after the Worker, in three lists — planned
# and built, built but not planned, planned but not built — and stands at the
# top of the pull request; the lists are kept with the Worker's attempt in the
# queue and in the Evidence Package, where verify computes them again. They
# decide nothing.

#: The Model Worker's position, as the Scheduler runs it inside a code Task. It
#: is no Worker of the plan: it stands where the report Stage does, with this
#: Stage type, and its attempt row names no Stage and no Worker.
MODEL_KIND = "architecture"
#: The profile it runs on.
MODEL_PROFILE = "modelwriter"
#: How much of the model's diff the pull request shows: so many lines, and so
#: many characters of them.
MODEL_DIFF_LINES = 200
MODEL_DIFF_CHARS = 12000
#: How much of the reason the model was not updated the top of the pull
#: request carries.
MODEL_REASON_LIMIT = 300
#: How many added elements, relationships and covered files the pull request
#: names, each list on its own.
MODEL_LISTED = 50


def _model_worker(conn, claim, project, deps, checkout, facts: _Facts) -> None:
    """Add what the Task built to the Architecture Model, where it is missing."""
    snapshot = getattr(facts, "snapshot", None)
    if not isinstance(snapshot, dict) or snapshot.get("status") != "valid" \
            or not snapshot.get("path"):
        return
    if facts.task.get("kind") == DOCS_KIND or _last_passed(facts, "implementation") is None:
        return
    if not any(entry["type"] == "report" for entry in facts.plan["stages"]):
        return
    path = snapshot["path"]
    graph = architecture.Graph.from_json(snapshot.get("graph"))
    added = sorted(changed for status, changed in checkout.changes(facts.base)
                   if status == "A" and changed != path)
    intended = stages.intended_of(facts.task.get("body"))
    found = {"path": path, "uncovered": architecture.uncovered(graph, added),
             "dependencies": _model_dependencies(checkout, facts, snapshot),
             "intended": intended,
             "added_files": added, "attempt": None, "updated": False, "problem": "",
             "added": {"elements": [], "relationships": []}, "commit": None,
             "base": {"sha256": snapshot.get("dsl_sha256"), "graph": graph.to_json()},
             "head": None, "diff": "",
             # Until the Worker adds something, nothing of the statement is built.
             "planned": architecture.planned_against_built(intended, graph, graph)}
    if not found["uncovered"] and not found["dependencies"] \
            and not stages.states_intended(intended):
        return
    facts.model_worker = found
    skip = _model_skip(checkout, facts, snapshot)
    if skip:
        found["problem"] = skip
        debuglog.emit(COMPONENT, "model.skipped", **facts.correlation, reason=skip)
        return
    stage, position = _model_position(facts.plan, path)
    against = checkout.head()
    try:
        _position(conn, claim, project, deps, checkout, facts, stage, position)
    except _Refused as refused:
        # Its own failure: the model stays as the Task found it, and the
        # Findings say what it does not describe, as they always did.
        checkout.reset_to(against)
        run = refused.run
        found.update(attempt=run.attempt_id,
                     problem=" ".join(f"{run.gate}: {run.detail}".strip(": ").split())
                     or "the Model Worker did not finish")
        debuglog.emit(COMPONENT, "model.unfinished", **facts.correlation,
                      attempt=run.attempt_id, reason=found["problem"])
        return
    run = facts.runs[-1]
    done = run.model or {}
    found["attempt"] = run.attempt_id
    if not done.get("head"):
        found["problem"] = "the Model Worker left the model unchanged"
    else:
        found.update(updated=True, commit=run.head_sha, head=done["head"],
                     added=done["added"], diff=_model_diff(checkout, run, path),
                     planned=done["planned"])
    debuglog.emit(COMPONENT, "model.finished", **facts.correlation,
                  attempt=run.attempt_id, updated=found["updated"],
                  elements=len(found["added"]["elements"]),
                  relationships=len(found["added"]["relationships"]),
                  **{name: sum(len(items) for items in found["planned"][name].values())
                     for name in architecture.PLANNED_LISTS})


def _model_skip(checkout, facts: _Facts, snapshot) -> str:
    """Why this Task gets no Model Worker though its change is not in the
    model, or ``""`` when it gets one."""
    if _task_type(facts) == specs.PROTECTED:
        # Its approval names what it may change, and no Worker after the
        # implementation is part of what was approved.
        return ("a protected Task changes what its approval allows, and that names"
                " no Worker after the implementation")
    text = _checkout_text(checkout, snapshot["path"])
    if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() \
            != snapshot.get("dsl_sha256"):
        return "the model on the Task's branch is not the one its starting commit holds"
    return ""


def _model_dependencies(checkout, facts: _Facts, snapshot) -> list:
    """The imports the Task's change added that the model has no relationship
    for, as the ``architecture-dependency`` rule finds them over the whole
    change against the base commit. A tree the code graph's pre-screen refuses,
    or an extraction that fails, gives none: it is one event and no reason to
    run."""
    try:
        with _tree(checkout, facts.base) as base_tree:
            with _tree(checkout, checkout.head()) as tree:
                if (codegraph.prescreen(base_tree) is not None
                        or codegraph.prescreen(tree) is not None):
                    return []
                found = findings.scan_architecture_dependencies(
                    checkout.changes(facts.base), snapshot,
                    codegraph.extract(base_tree), codegraph.extract(tree))
    except Exception as error:  # noqa: BLE001 — a reason to run, never a failure
        debuglog.emit(COMPONENT, "scheduler.findings_error", **facts.correlation,
                      error=f"{type(error).__name__}: {error}")
        return []
    return [{"path": item.path, "line": item.line, "text": item.text}
            for item in found]


def _model_position(plan, path: str) -> tuple:
    """The Model Worker's Stage and Worker, as the Scheduler runs them.

    Neither is a row of the plan: the Stage stands where the report Stage
    does, with this Stage type, and the Worker owns exactly the model's file.
    """
    reported = next(entry for entry in plan["stages"] if entry["type"] == "report")
    worker = {"id": None, "ordinal": 1, "profile": MODEL_PROFILE, "paths": [path]}
    return {**reported, "id": None, "type": MODEL_KIND, "workers": [worker]}, worker


#: The one briefing the Model Worker receives.
MODEL_BRIEFING = """# Task {task_id} — {task_title}

## The Architecture Model of this Task's change — Model Worker

This Task's change is green. Add what it built to the project's Architecture
Model, the Structurizr DSL workspace `{path}`, and change no other file. Read the
model and the files below first, and describe the code as it is now: the model
holds only what exists.

- Every file under "Files no element covers" must be covered when you finish:
  add a new element whose `tomsquad.paths` property holds a glob that matches
  it, or add a glob to the `tomsquad.paths` of the element it belongs to.
- For each import under "Imports the model has no relationship for", add the
  relationship between the two elements where the import belongs there.
- The Task states the architecture it is meant to add, under "The architecture
  this Task states". Where the code built one of those elements, give it
  exactly that identifier as its name, inside the element named as its parent;
  name a relationship's two ends the same way. Add nothing the code did not
  build, stated or not.
- Only add. Every element, relationship and path glob the model holds now must
  stay exactly as it is — the same name, the same place, the same technology
  and description. Changing or removing what exists is the owner's own commit.
- Keep the model one workspace: `!include`, `!script`, `!plugin`, `!docs`,
  `!adrs` and `extends` are refused.

Your gate uses no model: the file passes the pre-screen and parses, everything
the model held is still there unchanged, and every file listed below is covered.
If your change is refused, the model stays as it was and the Task stays green.

## Files no element covers

{uncovered}

## Imports the model has no relationship for

{dependencies}

## The architecture this Task states

{intended}

## What the Task is for

{goal}

## You may change

- {path}

## You may not change

- every other path: the code, the tests, the documentation

## Rules

{rules}{messages}{skills}{previous_attempt}
"""


def _model_briefing(task, found: dict, *, failure=None, skills=(), record=None,
                    messages=None) -> str:
    """The briefing the Model Worker receives."""
    uncovered = "\n".join(f"- `{path}`" for path in found["uncovered"]) or "(none)"
    dependencies = "\n".join(
        f"- `{item['path']}` line {item['line']}: {textscan.scan(item['text'])[0]}"
        for item in found["dependencies"]) or "(none)"
    stated = found.get("intended") or {}
    intended = "\n".join(
        [f"- element `{element['identifier']}`"
         + (f" in `{element['parent']}`" if element.get("parent") else
            " at the top level")
         + (" covering " + ", ".join(f"`{glob}`" for glob in element["paths"])
            if element.get("paths") else "")
         for element in stated.get("elements") or ()]
        + [f"- relationship `{item['from']}` -> `{item['to']}`"
           for item in stated.get("relationships") or ()]) \
        or "(none: the Task states no intended architecture)"
    previous = f"\n## Previous attempt\n\n{failure}\n" if failure else ""
    return MODEL_BRIEFING.format(
        task_id=task["id"], task_title=task["title"], path=found["path"],
        uncovered=uncovered, dependencies=dependencies, intended=intended,
        goal=task["body"],
        rules="\n".join(f"- {rule}" for rule in briefing.BINDING_RULES),
        messages=briefing._messages_section(messages),
        skills=briefing._decisions_section(record) + briefing._skills_section(skills),
        previous_attempt=previous)


def _model_messages(facts: _Facts):
    """What the Model Worker hears: every note another Worker would, except the
    implementation Workers'. It describes the code as it is, and hears nothing
    from who wrote it."""
    told = _briefing_messages(facts, MODEL_KIND)
    if told is None:
        return None
    incoming = [entry for entry in told["incoming"]
                if not str(entry.get("sender", "")).startswith("implementation ")]
    return {"incoming": incoming, "outbox": False} if incoming else None


def _model_renderer(run: _Run, facts: _Facts, request) -> str:
    """The briefing for the Model Worker, from the request's own inputs."""
    return _model_briefing(
        facts.task, facts.model_worker,
        failure=request.briefing_inputs.get("failure"), skills=request.skills,
        record=getattr(facts, "decisions", None), messages=_model_messages(facts))


def _model_refusal(gate: str, detail: str):
    """A refusal of the Model Worker's gate, naming the part that refused."""
    def refuse():
        raise gates.StageFailure(detail, {"gate": gate, "detail": detail})
    return refuse


def _judge_model(conn, checkout, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The Model Worker's gate; whatever goes wrong in it refuses the attempt
    and never the Task — the model text it reads is a model's. A service that
    cannot be reached stays what it is: an infrastructure failure."""
    try:
        return _model_gate(conn, checkout, facts, run)
    except (gates.StageFailure, SandboxError, CheckoutError, _Abandoned,
            attempt.AttemptCancelled, InfraError):
        raise
    except Exception as error:  # noqa: BLE001 — this Worker never fails the Task
        said = f"the gate could not judge the attempt: {type(error).__name__}: {error}"
        said = said[:REVIEW_FAILURE_LIMIT]
        debuglog.emit(COMPONENT, "scheduler.gate", **facts.correlation,
                      attempt=run.attempt_id, position=run.position,
                      gate=MODEL_KIND, passed=False, detail=said)
        raise gates.StageFailure(said, {"gate": MODEL_KIND, "detail": said}) from None


def _model_gate(conn, checkout, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The Model Worker's gate, with no model.

    The path gate admits the model's file and nothing else, rewritten and
    never removed; every other Protected Path stays refused. The text the
    Worker left passes the pre-screen and parses through the sealed service;
    the normalised graph it gives holds every element, path glob and declared
    relationship of the model the Worker started from, unchanged — an Implied
    Relationship of that model is not held; and every file the Task added is
    covered. A service that cannot be reached judges nothing: it
    is an infrastructure failure, never the Worker's.
    """
    found = facts.model_worker
    path = found["path"]
    task_id = facts.task["id"]
    run.model = {"head": None, "added": {"elements": [], "relationships": []},
                 "planned": found["planned"]}
    others = [pattern for pattern in facts.protected
              if not gates.matches(path, pattern)]
    _check(facts, run, "paths",
           lambda: gates.check_named(run.changes, [path], protected=others))
    removed = [f"{status} {changed}" for status, changed in run.changes if status != "M"]
    if removed:
        _check(facts, run, MODEL_KIND, _model_refusal(
            MODEL_KIND, f"{', '.join(removed)}: the Model Worker rewrites the model"
                        f" and never removes it"))
    base = architecture.Graph.from_json(found["base"]["graph"])
    if not run.changes:
        still = architecture.uncovered(base, found["added_files"])
        if still:
            _check(facts, run, "model-covers", _model_refusal(
                "model-covers", "the model was left unchanged, and no element covers "
                                + ", ".join(still)))
        _check(facts, run, MODEL_KIND, lambda: None, detail="the model was left unchanged")
        return attempt.AttemptGate()
    text = _checkout_text(checkout, path)
    if text is None:
        _check(facts, run, "model-prescreen", _model_refusal(
            "model-prescreen", f"{path} is not UTF-8 text"))

    def prescreen():
        try:
            architecture.prescreen(text)
        except architecture.ArchitectureRefused as error:
            raise gates.StageFailure(str(error), {"gate": "model-prescreen",
                                                  "detail": str(error)}) from None
    _check(facts, run, "model-prescreen", prescreen)
    parsed = {}

    def parse():
        try:
            parsed["graph"] = architecture.parse(text, architecture.Client())
        except architecture.ArchitectureInvalid as error:
            said = f"the model does not parse: {error}"
            raise gates.StageFailure(said, {"gate": "model-parse", "detail": said}) \
                from None
    try:
        _check(facts, run, "model-parse", parse)
    except architecture.ArchitectureUnavailable as error:
        raise InfraError(f"the architecture service could not judge the model:"
                         f" {error}") from None
    head = parsed["graph"]
    lost = architecture.missing(base, head)
    if lost:
        _check(facts, run, "model-additive", _model_refusal(
            "model-additive", "the change does not only add: " + "; ".join(lost)))
    _check(facts, run, "model-additive", lambda: None,
           detail="every element, path glob and declared relationship is still there")
    still = architecture.uncovered(head, found["added_files"])
    if still:
        _check(facts, run, "model-covers", _model_refusal(
            "model-covers", "no element covers " + ", ".join(still)))
    _check(facts, run, "model-covers", lambda: None,
           detail=f"{len(found['added_files'])} added files, each covered")
    run.head_sha = checkout.commit(f"Task {task_id}: architecture model")
    run.model = {"head": {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                          "graph": head.to_json()},
                 "added": architecture.added(base, head),
                 "planned": architecture.planned_against_built(
                     found.get("intended"), base, head)}
    return attempt.AttemptGate()


def _model_diff(checkout, run: _Run, path: str) -> str:
    """The model's diff, as git computes it between the commit the Model Worker
    started from and the one its change reached the branch in."""
    proc = checkout._run("diff", "--no-color", "--no-ext-diff", run.start,
                         run.head_sha, "--", path, check=False)
    return proc.stdout.decode("utf-8", "replace")


def _model_manifest(manifest: dict, facts: _Facts) -> None:
    """What the Evidence Package holds of the Model Worker, when it was
    considered: the commit the model's change reached the branch in, as the role
    ``model`` — after the implementation commit — and, under ``model``, what it
    was given, what it did or why not, and the two normalised graphs with the
    sha256 of the texts they were parsed from, which ``verify`` compares."""
    found = getattr(facts, "model_worker", None)
    if not found:
        return
    if found.get("commit"):
        manifest["commits"]["model"] = found["commit"]
    manifest["model"] = {key: found[key] for key in
                         ("path", "uncovered", "dependencies", "added_files",
                          "attempt", "updated", "problem", "added", "base", "head",
                          "planned")}


def _model_top(facts: _Facts) -> list:
    """What the top of a green Task's pull request says of the model: that it
    was not updated, and why."""
    found = getattr(facts, "model_worker", None)
    if not found or found.get("updated"):
        return []
    reason = " ".join(textscan.scan(found.get("problem") or "")[0].split()) \
        or "the Model Worker did not finish"
    if len(reason) > MODEL_REASON_LIMIT:
        reason = reason[:MODEL_REASON_LIMIT - 1] + "…"
    # The reason can quote what the parser said of a model's text: it is data,
    # one code span it cannot end.
    return [f"**Architecture Model not updated:** `{found['path']}` stays as it was:"
            f" {_scanned_line(reason)}. The Findings below name what it does not"
            f" describe."]


#: The three lists of planned against built, as the pull request names them.
PLANNED_WORDS = {"planned_and_built": "planned and built",
                 "built_not_planned": "built but not planned",
                 "planned_not_built": "planned but not built"}


def _planned_top(facts: _Facts) -> list:
    """Planned against built, at the top of a green Task's pull request: what
    the Task stated it would add to the model beside what the Model Worker
    added, in three lists. Nothing when the Worker was not considered, or when
    the Task stated nothing and nothing was added."""
    found = getattr(facts, "model_worker", None)
    planned = (found or {}).get("planned")
    if not planned or not any(items for name in architecture.PLANNED_LISTS
                              for items in planned[name].values()):
        return []
    lines = [f"**Planned against built** — what this Task stated it would add to"
             f" the Architecture Model `{found['path']}`, beside what was added to it:"]
    for name in architecture.PLANNED_LISTS:
        parts = [f"{kind} " + _model_listed(planned[name][kind])
                 for kind in ("elements", "relationships") if planned[name][kind]]
        lines.append(f"- {PLANNED_WORDS[name]}: " + ("; ".join(parts) or "none"))
    return ["\n".join(lines)]


def _model_section(facts: _Facts) -> str:
    """The pull request's account of what the Model Worker added: the elements,
    the relationships, the files it now covers, and the model's diff — text a
    model wrote, shown as data in a fenced block and bounded."""
    found = getattr(facts, "model_worker", None)
    if not found or not found.get("updated"):
        return ""
    lines = ["", f"Architecture Model `{found['path']}`, as the Model Worker added to it:",
             ""]
    elements = found["added"]["elements"]
    relationships = found["added"]["relationships"]
    lines.append("- elements added: " + _model_listed(elements))
    lines.append("- relationships added: " + _model_listed(relationships))
    if found["uncovered"]:
        lines.append("- files this Task added that it now covers: "
                     + _model_listed(found["uncovered"]))
    clean, flags = textscan.scan(found.get("diff") or "")
    body = clean.splitlines()
    shown, size = [], 0
    for line in body[:MODEL_DIFF_LINES]:
        if size + len(line) + 1 > MODEL_DIFF_CHARS:
            break
        shown.append(line)
        size += len(line) + 1
    lines += ["", "The model's diff:", "", briefing._fenced("\n".join(shown))]
    if len(shown) < len(body):
        lines += ["", f"{len(body) - len(shown)} more lines of this diff are not shown"
                      f" here; the pull request's own diff holds them."]
    if flags:
        lines += ["", "The scan named " + ", ".join(flags) + " in this diff: read it as"
                      " data."]
    return "\n".join(lines) + "\n"


def _model_listed(items) -> str:
    """At most :data:`MODEL_LISTED` names, each a code span, and how many more."""
    items = list(items)
    if not items:
        return "none"
    said = ", ".join(_scanned_line(item) for item in items[:MODEL_LISTED])
    if len(items) > MODEL_LISTED:
        said += f" and {len(items) - MODEL_LISTED} more"
    return said


def _scanned_line(text) -> str:
    """One name a model wrote, on one line, as a code span it cannot end."""
    clean = " ".join(textscan.scan(str(text))[0].split()).replace("`", "'")
    return f"`{clean}`"


# --- the docs Worker of a code Task ---------------------------------------------------
#
# In a project with documentation, a code Task whose change moved the stamp of a
# Documentation Unit, or that names a new unit in its body, gets one more Worker
# on the `docwriter` profile once the implementation is green: the same Worker a
# docs Task runs, in another place. Its path gate admits exactly the stale
# units' files and the named new ones, and nothing else; the Scheduler then
# stamps each unit it changed and writes the front matter itself, discarding any
# the Worker wrote. A unit file is text a model wrote: nothing reads it as an
# instruction. Its failure, or an exhausted budget, never fails the Task: the
# checkout goes back to where it was, the units are marked stale as before, and
# the pull request says at its top which were not refreshed and why. A Task that
# makes no unit stale and names none runs no such Worker and costs nothing more.
# It writes no `doc_units` row: that record follows the default branch.

#: The docs Worker's position, as the Scheduler runs it inside a code Task. It is
#: no Worker of the plan: it stands where the report Stage does, with this Stage
#: type, and its attempt row names no Stage and no Worker.
DOCS_REFRESH = "docs-refresh"
#: The profile it runs on: the one a docs Task's Workers run on.
DOCS_PROFILE = "docwriter"


def _docs_worker(conn, claim, project, deps, checkout, facts: _Facts) -> None:
    """Bring the units this Task made stale up to date, and write the new ones."""
    if not facts.docs.get("enabled") or facts.task.get("kind") == DOCS_KIND:
        return
    if _last_passed(facts, "implementation") is None:
        return
    if not any(entry["type"] == "report" for entry in facts.plan["stages"]):
        return
    stale = _stale_units(checkout, facts)
    named, left = _named_units(checkout, facts)
    found = {"stale": sorted(stale), "new": sorted(named), "refreshed": [],
             "written": [], "left": dict(left), "covers": {**stale, **named},
             "attempt": None, "uncovered": []}
    facts.docs_worker = found
    if stale or named:
        stage, position = _docs_position(facts.plan, [*found["stale"], *found["new"]])
        against = checkout.head()
        try:
            _position(conn, claim, project, deps, checkout, facts, stage, position)
        except _Refused as refused:
            # Its own failure: the units stay as the implementation left them,
            # and the pass after the report Stage marks them stale.
            checkout.reset_to(against)
            run = refused.run
            problem = " ".join(f"{run.gate}: {run.detail}".strip(": ").split()) \
                or "did not finish"
            found["attempt"] = run.attempt_id
            for path in [*found["stale"], *found["new"]]:
                found["left"].setdefault(path, f"the docs Worker failed ({problem})")
            debuglog.emit(COMPONENT, "docs.worker_unfinished", **facts.correlation,
                          attempt=run.attempt_id, reason=problem)
        else:
            run = facts.runs[-1]
            done = run.refresh or {}
            found.update(attempt=run.attempt_id,
                         refreshed=sorted(done.get("refreshed") or ()),
                         written=sorted(done.get("written") or ()))
            for path in found["stale"]:
                if path not in found["refreshed"]:
                    found["left"].setdefault(path, "the docs Worker left it unchanged")
            for path in found["new"]:
                if path not in found["written"]:
                    found["left"].setdefault(path, "the docs Worker did not write it")
            debuglog.emit(COMPONENT, "docs.worker_finished", **facts.correlation,
                          attempt=run.attempt_id, refreshed=found["refreshed"],
                          written=found["written"], left=sorted(found["left"]))
    found["uncovered"] = _uncovered(checkout, facts)


def _stale_units(checkout, facts: _Facts) -> dict:
    """The units this Task's change made stale, each with the globs it covers.

    A unit whose covered paths the Task changed against its base commit and
    whose stamp, recomputed on the commit in hand, differs from the one its
    front matter carries — the rule the pass after the report Stage applies.
    The globs are the unit's own, read from the Scheduler's export and never
    from anything a Worker wrote.
    """
    changed = checkout.changes(facts.base)
    stale = {}
    with _tree(checkout, checkout.head()) as tree:
        for path, unit in sorted(pdocs.units(tree, facts.docs["directory"]).items()):
            if _covers_any(unit.covers, changed) \
                    and pdocs.stamp(tree, unit.covers) != unit.stamp:
                stale[path] = tuple(unit.covers)
    return stale


#: Where the pull request names a refusal of the Task's new units as a whole.
NAMED_UNITS = "the new units the Task's body names"


def _named_units(checkout, facts: _Facts) -> tuple:
    """The new units the Task's body names, and the ones it cannot write.

    Read from the body the owner approved. A path that is not a unit path of
    this project's docs directory, or a file the commit in hand already holds, is
    not written: a docs Worker creates a unit, never overwrites one.
    """
    try:
        named = stages.validate_new_units(stages.new_units_of(facts.task.get("body")),
                                          docs_dir=facts.docs["directory"])
    except stages.StagesError as error:
        return {}, {NAMED_UNITS: "; ".join(error.problems)}
    units, left = {}, {}
    with _tree(checkout, checkout.head()) as tree:
        for unit in named:
            if (Path(tree) / unit["path"]).exists():
                left[unit["path"]] = "it exists already on the Task's branch"
            else:
                units[unit["path"]] = tuple(unit["covers"])
    return units, left


def _docs_position(plan, paths) -> tuple:
    """The docs Worker's Stage and Worker, as the Scheduler runs them.

    Neither is a row of the plan: the Stage stands where the report Stage
    does, with this Stage type, and the Worker owns exactly the unit files.
    """
    reported = next(entry for entry in plan["stages"] if entry["type"] == "report")
    worker = {"id": None, "ordinal": 1, "profile": DOCS_PROFILE, "paths": list(paths)}
    return {**reported, "id": None, "type": DOCS_REFRESH, "workers": [worker]}, worker


def _docs_fact(run: _Run) -> dict:
    """What every attempt of the docs Worker keeps in its ``evidence``, passed
    or refused: the units it was given. Its row names no Stage and no Worker,
    so this is how the queue tells its attempts from every other's."""
    return {"units": list((run.worker or {}).get("paths") or ())}


def _uncovered(checkout, facts: _Facts) -> list:
    """Every file the Task added that no unit covers, on the commit in hand.

    Files under the docs directory are documentation themselves and are not
    listed. Advisory: the pull request names them, and nothing refuses.
    """
    prefix = facts.docs["directory"].rstrip("/") + "/"
    added = [path for status, path in checkout.changes(facts.base)
             if status == "A" and not path.startswith(prefix)]
    if not added:
        return []
    with _tree(checkout, checkout.head()) as tree:
        covers = [cover for unit in pdocs.units(tree, facts.docs["directory"]).values()
                  for cover in unit.covers]
    return sorted(path for path in added
                  if not any(gates.matches(path, cover) for cover in covers))


#: The one briefing the docs Worker of a code Task receives.
DOCS_REFRESH_BRIEFING = """# Task {task_id} — {task_title}

## The documentation of this Task's change — docs Worker

This Task's change is green. Bring each documentation unit listed under "Units
to bring up to date" in line with the files it covers as they are now, and write
each new unit listed under "New units to write" so that it describes the files
it covers. Write only the units' bodies: the Scheduler writes their front
matter — `covers`, `stamp`, `status` — itself, and discards any front matter
you write. A unit you leave unchanged stays marked stale. You have no
Acceptance Command; your only gate is that you changed the units below and
nothing else.

## Units to bring up to date

{stale}

## New units to write

{new}

## What the Task is for

{goal}

## You may change

{may_change}

## You may not change

- every other path: the code, the tests, every other unit and the changelog
  fragments

## Rules

{rules}{skills}{previous_attempt}
"""


def _refresh_briefing(task, found: dict, *, failure=None, skills=(),
                      record=None) -> str:
    """The briefing the docs Worker of a code Task receives."""
    def listed(paths) -> str:
        return "\n".join(
            f"- {path} — covers " + ", ".join(f"`{cover}`"
                                              for cover in found["covers"][path])
            for path in paths) or "(none)"
    previous = f"\n## Previous attempt\n\n{failure}\n" if failure else ""
    return DOCS_REFRESH_BRIEFING.format(
        task_id=task["id"], task_title=task["title"],
        stale=listed(found["stale"]), new=listed(found["new"]), goal=task["body"],
        may_change="\n".join(f"- {path}" for path in [*found["stale"], *found["new"]]),
        rules="\n".join(f"- {rule}" for rule in briefing.BINDING_RULES),
        skills=briefing._decisions_section(record) + briefing._skills_section(skills),
        previous_attempt=previous)


def _refresh_renderer(run: _Run, facts: _Facts, request) -> str:
    """The briefing for the docs Worker, from the request's own inputs."""
    return _refresh_briefing(
        facts.task, facts.docs_worker,
        failure=request.briefing_inputs.get("failure"), skills=request.skills,
        record=getattr(facts, "decisions", None))


def _judge_refresh(conn, checkout, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The docs Worker's gate; whatever goes wrong in it refuses the attempt
    and never the Task — the unit text it reads is a model's."""
    try:
        return _refresh_gate(conn, checkout, facts, run)
    except (gates.StageFailure, SandboxError, CheckoutError, _Abandoned,
            attempt.AttemptCancelled):
        raise
    except Exception as error:  # noqa: BLE001 — this Worker never fails the Task
        said = f"the gate could not judge the attempt: {type(error).__name__}: {error}"
        said = said[:REVIEW_FAILURE_LIMIT]
        debuglog.emit(COMPONENT, "scheduler.gate", **facts.correlation,
                      attempt=run.attempt_id, position=run.position,
                      gate=DOCS_KIND, passed=False, detail=said)
        raise gates.StageFailure(said, {"gate": DOCS_KIND, "detail": said}) from None


def _refresh_gate(conn, checkout, facts: _Facts, run: _Run) -> attempt.AttemptGate:
    """The docs Worker's gate, and the front matter only the Scheduler writes.

    The path gate admits exactly the unit files the Worker was given; a unit is
    rewritten or written, never removed. Every unit it changed is committed as
    it left it, then stamped on that commit — the globs the unit had, or the
    ones the Task named for a new unit — and its front matter is written by the
    Scheduler, ``status: fresh``, whatever the Worker wrote there.
    """
    found = facts.docs_worker
    task_id = facts.task["id"]
    # By exact path, and never a runner-configuration path the project protects.
    _check(facts, run, "paths",
           lambda: gates.check_named(run.changes, found["covers"],
                                     protected=_protected(facts.project)))
    removed = [f"{status} {path}" for status, path in run.changes
               if status not in ("A", "M")]
    if removed:
        def refuse():
            raise gates.StageFailure(
                f"{removed[0]}: a unit is rewritten, never removed",
                {"gate": DOCS_KIND, "detail": f"{', '.join(removed)}: the docs"
                                              f" Worker rewrites or writes a unit,"
                                              f" and removes none"})
        _check(facts, run, DOCS_KIND, refuse)
    run.refresh = {"refreshed": [], "written": []}
    if not run.changes:
        return attempt.AttemptGate()
    texts = {path: _checkout_text(checkout, path) or "" for _status, path in run.changes}
    run.head_sha = checkout.commit(f"Task {task_id}: documentation")
    with _tree(checkout, run.head_sha) as tree:
        stamps = {path: pdocs.stamp(tree, found["covers"][path]) for path in texts}
    for path, text in texts.items():
        _write_text(checkout, path, pdocs.mark_fresh(text, found["covers"][path],
                                                     stamps[path]))
    run.head_sha = checkout.commit(f"Task {task_id}: documentation front matter")
    run.refresh = {"refreshed": [path for path in texts if path in found["stale"]],
                   "written": [path for path in texts if path in found["new"]]}
    debuglog.emit(COMPONENT, "docs.stamped", **{**facts.correlation,
                                                "attempt": run.attempt_id},
                  paths=sorted(texts), stamps=stamps)
    return attempt.AttemptGate()


def _docs_manifest(manifest: dict, facts: _Facts) -> None:
    """What the Evidence Package holds of the docs Worker, when it was considered.

    The commit its stamped units reached the branch in, as the role ``docs`` —
    after the implementation commit, which stays the one the green run was made
    on — and what it was given and did, under ``docs``.
    """
    found = getattr(facts, "docs_worker", None)
    if not found:
        return
    done = next((run for run in reversed(facts.runs)
                 if run.stage["type"] == DOCS_REFRESH and run.changes), None)
    if done is not None:
        manifest["commits"]["docs"] = done.head_sha
    manifest["docs"] = {key: found[key] for key in
                        ("stale", "new", "refreshed", "written", "left", "uncovered",
                         "attempt")}
    manifest["docs"]["covers"] = {path: list(covers)
                                  for path, covers in found["covers"].items()}


def _docs_top(facts: _Facts) -> list:
    """What the top of a green Task's pull request says of its documentation.

    The units the docs Worker did not bring up to date, each with why, and the
    files the Task added that no unit covers — advisory, it refuses nothing.
    """
    found = getattr(facts, "docs_worker", None)
    if not found:
        return []
    lines = []
    if found["left"]:
        reasons = "; ".join(f"{path if path == NAMED_UNITS else f'`{path}`'}"
                            f" — {textscan.scan(reason)[0]}"
                            for path, reason in sorted(found["left"].items()))
        lines.append(f"**Documentation not refreshed:** these units were not brought"
                     f" up to date by this Task and are marked stale where they"
                     f" exist: {reasons}.")
    if found["uncovered"]:
        lines.append("**Files no documentation unit covers:** this Task added "
                     + ", ".join(f"`{path}`" for path in found["uncovered"])
                     + ", and no unit covers them. This list is advisory.")
    return lines


def _docs_worker_section(facts: _Facts) -> str:
    """The pull request's list of the units the docs Worker refreshed or wrote."""
    found = getattr(facts, "docs_worker", None)
    if not found or not (found["stale"] or found["new"]):
        return ""
    lines = ["", "Documentation units the docs Worker brought up to date:"]
    lines += [f"- {path}" for path in found["refreshed"]] or ["none"]
    if found["new"]:
        lines += ["", "New documentation units the docs Worker wrote:"]
        lines += [f"- {path}" for path in found["written"]] or ["none"]
    return "\n".join(lines) + "\n"


# --- the Workers that follow the implementation ---------------------------------------
#
# Once the implementation is green — after the cross-check and its extra round,
# where the Task has one, and after the measurements every implementation gate
# makes — these run, each once and in this order, before the report Stage's own
# Workers (the reviewer, then the Reporter). The order is written down here and
# nowhere else: a Worker that follows the implementation is added to this tuple.
# The Holdout Suite runs just before them: it is no Worker of this order — it
# commits nothing and changes no implementation, so it reads the same commit
# whether it runs before or after them.

#: Each is called with ``(conn, claim, project, deps, checkout, facts)``, decides
#: by itself whether it has anything to do, and leaves the checkout on a commit
#: every gate accepted: the Mutation Worker, the Model Worker, the docs Worker.
AFTER_IMPLEMENTATION = (_strengthen, _model_worker, _docs_worker)


def _after_implementation(conn, claim, project, deps, checkout, facts: _Facts) -> None:
    """Run the Workers that follow a green implementation, in their order."""
    for follow in AFTER_IMPLEMENTATION:
        follow(conn, claim, project, deps, checkout, facts)


# --- the holdout suite -----------------------------------------------------------
#
# A second suite, written from the specification by a Worker that never saw the
# implementation and whose tests the other Workers never see. It is not a
# position of the Task's plan: the Scheduler runs it once after the
# implementation Stage passed, spends no retry on it, and reads its result as a
# hint. Nothing it does or fails to do changes the Task's verdict.

HOLDOUT_PROFILE = "holdout"
HOLDOUT_DIRECTORY = ".tomsquad/holdout"
HOLDOUT_COMMAND = ("python3 -m pytest -q -p no:cacheprovider"
                   f" --junitxml=$TOMSQUAD_JUNIT {HOLDOUT_DIRECTORY}")
#: What is read back of a holdout suite: so many files, of so many bytes.
HOLDOUT_FILES = 20
HOLDOUT_BYTES = 200_000
_HOLDOUT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,100}$")

HOLDOUT_BRIEFING = """# Task {task_id} — {task_title} (holdout suite)

{body}

## Your work

Write a hidden check suite for this Task into `{directory}/`, and change no
other file. The workspace is the project as it stood before the implementation:
the implementation is not here and your tests cannot pass yet.

Your suite will be run against the finished implementation with:

    {command}

The project's own tests are run with `{acceptance}` — read them for how the
project's code is imported, not for what to test.
"""


def _read_holdout(tree) -> dict:
    """The suite a holdout Worker left: ``{name: bytes}``, bounded, flat.

    Regular files directly in the directory, with plain names; anything else —
    a link, a nested path, a name that is not one — is left where it is.
    """
    directory = Path(tree) / HOLDOUT_DIRECTORY
    found, total = {}, 0
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return found
    for path in entries:
        if (len(found) >= HOLDOUT_FILES or path.is_symlink() or not path.is_file()
                or not _HOLDOUT_NAME.match(path.name)):
            continue
        data = path.read_bytes()
        if total + len(data) > HOLDOUT_BYTES:
            continue
        found[path.name], total = data, total + len(data)
    return found


def _holdout(conn, claim, project, deps, checkout, facts: _Facts) -> None:
    """Run the holdout Worker and its suite, once; record what it showed.

    Called between the implementation Stage and the report Stage of a code
    Task whose project switched it on. The Worker starts from the **test
    commit** — the specification and the layout, without the implementation —
    and its attempt has a row of its own (no Stage, no Worker position), so
    what it spent is booked like any attempt. Every failure of its own — the
    model, the endpoint, the Sandbox, an empty suite — ends as a sentence in the
    result; only a lost lease leaves this function as an exception.
    """
    resolved = _settings_of(facts)
    test, implementation = (_last_passed(facts, "test"),
                            _last_passed(facts, "implementation"))
    if (resolved.get("proof.holdout.mode") == "off" or facts.matrix.get("holdout")
            or test is None or implementation is None):
        return
    task_id, epoch = facts.task["id"], claim.epoch
    head = checkout.head()
    command = resolved.get("proof.holdout.command") or HOLDOUT_COMMAND
    result = {"mode": "advisory", "command": command, "start": test.head_sha,
              "commit": implementation.head_sha, "files": [], "problem": ""}
    facts.matrix["holdout"] = result
    try:
        profile = resolved.profile(select_by_name(HOLDOUT_PROFILE))
    except Exception as error:  # noqa: BLE001 — a missing profile is a sentence
        result["problem"] = f"the profile {HOLDOUT_PROFILE} cannot be loaded: {error}"
        return
    # A Worker boundary like any other: the human's stop ends the execution
    # before the holdout Worker starts.
    request = _pending_stop(conn, facts)
    if request is not None:
        result["problem"] = "the Task was stopped before the holdout Worker"
        raise _stopped_attempt(
            conn, deps, facts, request,
            stage={"id": None, "type": HOLDOUT_PROFILE, "ordinal": 0},
            worker={"id": None, "ordinal": 0, "profile": HOLDOUT_PROFILE, "paths": []},
            profile=profile, start=test.head_sha, attempt_no=1,
            before="the holdout Worker")
    endpoint = _endpoint_now(deps, profile, resolved)
    attempt_id = queue.start_attempt(
        conn, task_id=task_id, epoch=epoch, stage_id=None, worker_id=None,
        attempt_no=1, base_sha=test.head_sha,
        model_id=endpoint.model if endpoint is not None else deps.model_id,
        profile=profile)
    correlation = {**facts.correlation, "attempt": attempt_id}
    result["attempt"] = attempt_id
    recorder = _recorder(facts)
    recorder.json(f"attempts/{attempt_id}/profile.json", profile)
    if endpoint is not None:
        recorder.json(f"attempts/{attempt_id}/endpoint.json",
                      endpoints.canonical(endpoint))
    suite: dict = {}
    spent = None
    outcome, reason = "fail", ""
    try:
        request = attempt.AttemptRequest(
            start_sha=test.head_sha, profile=profile, endpoint=endpoint,
            worker={"ordinal": 0, "profile": HOLDOUT_PROFILE, "paths": []},
            stage_type=HOLDOUT_PROFILE, briefing_inputs={},
            cancellation=partial(_check_lost_lease, deps, facts),
            deadline_s=profile["timeout"], image=_image(facts, project),
            labels=_labels(facts, "worker"), limits=_limits(facts),
            correlation=correlation)
        hooks = attempt.AttemptHooks(
            checkout=checkout, client=deps.model,
            endpoint_for=_endpoint_for(deps, profile, project, resolved),
            tiers=_price_tiers(), watchdog=deps.watchdog,
            # The project's Decision Record follows the holdout Worker's own
            # briefing, as it stands in every other Worker's: a hidden suite
            # written against other decisions than the code would test nothing.
            brief=lambda _request: HOLDOUT_BRIEFING.format(
                task_id=task_id, task_title=facts.task.get("title"),
                body=(facts.task.get("body") or "").strip(),
                directory=HOLDOUT_DIRECTORY, command=command,
                acceptance=facts.plan["acceptance"])
            + briefing._decisions_section(getattr(facts, "decisions", None)),
            output=lambda tree: suite.update(_read_holdout(tree)))
        spent = attempt.run_attempt(request, hooks=hooks)
        if spent.stop_reason != attempt.DONE:
            reason = f"the Worker stopped: {spent.stop_reason}"
        elif not suite:
            reason = f"the Worker left no file in {HOLDOUT_DIRECTORY}"
        else:
            outcome = "pass"
    except (ModelError, UnsafeOutput, gates.StageFailure) as error:
        spent = getattr(error, "partial", None)
        reason = f"{type(error).__name__}: {error}"
    except (InfraError, EndpointRefused, SandboxError, CheckoutError) as error:
        spent = getattr(error, "partial", None)
        outcome, reason = "infra_error", f"{type(error).__name__}: {error}"
    finally:
        # The Worker's tree was imported over the checkout to be looked at;
        # nothing of it stays.
        checkout.reset_to(head)
    tokens = {"tokens_in": getattr(spent, "tokens_in", 0) or 0,
              "tokens_out": getattr(spent, "tokens_out", 0) or 0,
              "turns": getattr(spent, "turns", 0) or 0}
    facts.tokens += tokens["tokens_in"] + tokens["tokens_out"]
    tests = {}
    if outcome == "pass":
        for name, data in suite.items():
            recorder.file(f"holdout/{name}", data, attempt=attempt_id)
        result["files"] = sorted(suite)
        try:
            with _tree(checkout, implementation.head_sha) as tree:
                target = Path(tree) / HOLDOUT_DIRECTORY
                target.mkdir(parents=True, exist_ok=True)
                for name, data in suite.items():
                    (target / name).write_bytes(data)
                ran = gates.run_acceptance(
                    tree, command, image=_image(facts, project),
                    labels=_labels(facts, "gate"),
                    timeout=resolved.get("limits.acceptance_timeout"),
                    **({} if _limits(facts) is None else {"limits": _limits(facts)}))
        except (SandboxError, CheckoutError) as error:
            outcome, reason = "infra_error", f"{type(error).__name__}: {error}"
        else:
            if ran.report is None:
                reason = "the suite wrote no JUnit report"
            else:
                recorder.file("junit/holdout.xml", ran.report, attempt=attempt_id)
                cases = junit.cases(ran.report)
                result["report"] = _report_fact("junit/holdout.xml", ran,
                                                implementation.head_sha)
                result["cases"] = cases
                tests = {"tests_total": ran.junit.tests, "tests_failed": ran.junit.failures,
                         "tests_errors": ran.junit.errors,
                         "tests_skipped": ran.junit.skipped}
            result["exit_code"] = ran.exit_code
    result["problem"] = reason
    queue.finish_attempt(conn, attempt_id, outcome=outcome,
                         reason=f"holdout: {reason}" if reason else None,
                         head_sha=head, model_usage=getattr(spent, "usage", None) or {},
                         # What tells this attempt from one that failed before it
                         # had a Stage: it has none because it is outside the plan.
                         skills=[], evidence={"holdout": True}, **tokens, **tests,
                         **({"missing_programs": list(spent.missing_programs)}
                            if getattr(spent, "missing_programs", None) else {}))
    failing = sorted(name for name, end in (result.get("cases") or {}).items()
                     if end in ("failure", "error"))
    debuglog.emit(COMPONENT, "scheduler.advisory", **correlation, position="holdout",
                  gate="holdout", passed=not reason and not failing,
                  detail=reason or f"{len(result.get('cases') or {})} hidden tests,"
                                   f" {len(failing)} failing",
                  problems=failing[:20])


def _holdout_section(facts: _Facts) -> str:
    """The hidden suite's result, as the pull request shows it."""
    held = facts.matrix.get("holdout")
    if not held:
        return ""
    head = "\n\nHoldout suite — advisory, written from the specification by a" \
           " Worker that did not see the implementation:\n\n"
    if held.get("cases") is None:
        return head + f"- not run: {held['problem'] or 'no result'}\n"
    cases = held["cases"]
    failing = sorted(name for name, end in cases.items() if end in ("failure", "error"))
    lines = [f"- {len(cases)} hidden tests, {len(cases) - len(failing)} not failing,"
             f" {len(failing)} failing"]
    lines += [f"  - failing: `{name}`" for name in failing[:20]]
    if len(failing) > 20:
        lines.append(f"  - … {len(failing) - 20} more")
    return head + "\n".join(lines) + "\n"


def _offline(facts: _Facts, run: _Run, acceptance) -> None:
    """The gate ``offline``, for a project that runs offline (``sandbox.offline``)."""
    if _settings_of(facts).get("sandbox.offline"):
        _check(facts, run, "offline", lambda: gates.check_offline(acceptance),
               detail="the run needed no network")


def _green_again(facts: _Facts, run: _Run, tree, first, gate: dict) -> None:
    """Repeat the green run and refuse a test that does not repeat itself.

    ``gates.green.repeat`` runs in all, the first being the one whose verdict
    just passed. Every run is a fresh Sandbox on the same export; every report
    is kept. Differing ends are the gate ``flaky`` — a failure reason of its
    own, because the fix is a different one: the test, not the implementation.
    """
    wanted = _settings_of(facts).get("gates.green.repeat")
    if wanted <= 1:
        _gate_skipped(facts, run, "flaky", "gates.green.repeat")
        return
    proof = getattr(facts, "proof", None)
    runs, kept = [junit.cases(first.report) if first.report else {}], []
    for number in range(2, wanted + 1):
        again = gates.run_acceptance(tree, facts.plan["acceptance"], **gate)
        runs.append(junit.cases(again.report) if again.report else {})
        if proof is not None and again.report is not None:
            name = f"junit/attempt-{run.attempt_id}-green-{number}.xml"
            proof.recorder.file(name, again.report, attempt=run.attempt_id)
            kept.append(_report_fact(name, again, run.head_sha))
    problems = matrix.flaky(runs)

    def judge():
        if problems:
            run.output = "\n".join(problems)
            said = "; ".join(problems[:3])
            raise gates.StageFailure(said, {"gate": "flaky", "detail": said})
    _check(facts, run, "flaky", judge, detail=f"{wanted} runs end the same")
    facts.matrix["repeats"] = {"runs": wanted, "reports": kept}


def _matrix_fact(facts: _Facts):
    """The matrix as the manifest holds it, or None when none was built."""
    rows = facts.matrix.get("rows")
    if rows is None:
        return None
    proof = getattr(facts, "proof", None)
    reports = proof.reports if proof is not None else {}
    return {"rows": rows, "summary": matrix.summary(facts.matrix.get("rows_read") or rows),
            "assertion": _assertion(facts),
            # The red rule the rows were read by: a crash of a collected test
            # is red. A package without the key was sealed when only an
            # assertion was, and `verify` reads it by that rule.
            "crash_is_red": True,
            "mode": _matrix_mode(facts),
            "stub_paths": facts.matrix.get("stub_paths"),
            "base": reports.get("base"),
            "stubbed": reports.get(f"stubbed-{facts.matrix.get('red_attempt')}"),
            # The run on the cross-check commit, where one was made: the red
            # run of the tests the cross-check added.
            "cross": reports.get((facts.matrix.get("cross") or {}).get("attempt"))
                     if (facts.matrix.get("cross") or {}).get("added") else None,
            # The runs the rows of the tests appended against surviving mutants
            # were read from: the run on the commit they were appended in —
            # their green run, and every other test's from then on — and the
            # runs against the mutants they kill, in the survivors' order, the
            # first of which a test fails in being its red run.
            "strengthen": _strengthen_runs(facts),
            # The rule the rows were read by: case by case, with no list of
            # the Specification, and a test retired only by a Task of type
            # `change` — which `retires` says this one is. A package without
            # `per_case` was sealed while the matrix was read per function
            # and by the list, and `verify` reads it by that rule.
            "per_case": True,
            "retires": bool((facts.matrix.get("told") or {}).get("retires")),
            # What the Task did to the tests that were there, read from git
            # (verify reads it again): the definitions it changed in the test
            # Stage, the cases of them it left as they were, and the
            # definitions changed after it. The base run stood in empty for
            # the files it names.
            "changed": (facts.matrix.get("told") or {}).get("changed") or [],
            "cases": (facts.matrix.get("told") or {}).get("cases") or {},
            "altered": facts.matrix.get("altered") or [],
            "absent_on_base": facts.matrix.get("absent_on_base") or []}


def _criteria_fact(facts: _Facts):
    """The criteria trace as the manifest holds it, or None when none was made.

    It names the reports it was read from — the red run of the attempt that
    made it, that attempt's stubbed run where the trace read one, and the base
    run whose tests were left out — so `verify` reads the same three, also in
    a package refused before any matrix was kept to name them.
    """
    traced = facts.matrix.get("criteria")
    if not traced:
        return None
    proof = getattr(facts, "proof", None)
    reports = proof.reports if proof is not None else {}
    attempt = facts.matrix.get("criteria_attempt")
    stubbed = (reports.get(f"stubbed-{attempt}")
               if facts.matrix.get("red_attempt") == attempt
               and facts.matrix.get("stubbed") is not None else None)
    return {**traced, "reports": {"red": reports.get(attempt), "stubbed": stubbed,
                                  "base": reports.get("base")}}


def _matrix_section(facts: _Facts) -> str:
    """The matrix as the pull request shows it; '' when none was built."""
    rows = facts.matrix.get("rows_read") or facts.matrix.get("rows")
    if not rows:
        return _old_tests_section(facts)
    counted = matrix.summary(rows)
    line = (f"{counted['new']} new tests, {counted['changed']} changed,"
            f" {counted['red_by_assertion']} red at an"
            f" assertion ({counted['red_by_stub']} of them with the implementation"
            f" stubbed) and {counted['red_by_crash']} red by a crash;"
            f" {counted['existing']} existing tests,"
            f" {counted['removed']} of them removed;"
            f" {counted['green']} of {len(rows)} green")
    return (f"\n\nRed/green matrix — {line}:\n\n{matrix.table(rows)}\n"
            + _old_tests_section(facts))


def _old_tests_section(facts: _Facts, proof_run=None) -> str:
    """The tests that were there and are not as they were — the tests the
    Task retired — apart from the table, where a reader would have to find
    them: the commit the test Stage left them in, each with how it ended on
    the base commit and in the proof run, and the text it had and has
    (``matrix.old_tests_section``). ``proof_run`` is the proof run of a refused
    attempt, where the section stands in a draft pull request."""
    return matrix.old_tests_section(facts.matrix.get("retired"),
                                    proof_run or facts.matrix.get("proof_run"))


# --- the message gate -----------------------------------------------------------
#
# A Worker has no tool that sends anything. It may leave a
# file in the exchange directory, and everything after that is the Scheduler's:
# read as hostile data, cut to a cap, scanned, recorded as an Agent Message and
# — for a note, from an attempt that passed, when the scan flagged nothing —
# quoted in the briefings of the Workers after it. A message is text and nothing
# else: no gate, verdict, budget, retry or state reads one.

#: The two files, in the exchange directory `.tomsquad/` — which is never
#: imported into the checkout, so neither can reach a commit or a gate.
MESSAGE_FILE = "message.md"
ATTENTION_FILE = "attention.md"
#: The cap, in characters, of a message a Worker leaves.
MESSAGE_LIMIT = 2000
#: How many of the human's notes on a Task a briefing carries, newest last.
HUMAN_NOTES = 3


def _read_exchange(tree, name: str) -> tuple[str, list]:
    """``(text, flags)`` of one exchange file, cut to its cap and scanned.

    The same reading ``_read_note`` gives the Worker's note: the scan removes
    the invisible characters and names the payloads it found, and decides
    nothing. A missing file is ``("", [])``.
    """
    path = Path(tree) / ".tomsquad" / name
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", []
    cleaned, flags = textscan.scan(raw)
    return cleaned.strip()[:MESSAGE_LIMIT].strip(), flags


def _sender(run: _Run) -> str:
    return (f"{run.stage['type']} Worker {run.worker['ordinal']}"
            f" ({run.profile.get('name', 'unnamed')})")


def _human_notes(conn, task_id, correlation) -> list:
    """The human's own notes on this Task, oldest first.

    Written by the panel through ``tomsquad_task_note`` and read here once,
    at the claim. A read that fails costs the notes and never the Task.
    """
    try:
        rows = conn.execute(
            "SELECT body FROM agent_messages WHERE owner_id = %s"
            " AND source_kind = 'human_note' ORDER BY id DESC LIMIT %s",
            (task_id, HUMAN_NOTES)).fetchall()
        conn.commit()
    except Exception as error:   # noqa: BLE001 — a note never costs an execution
        conn.rollback()
        debuglog.emit(COMPONENT, "scheduler.message_failed", **correlation,
                      reason=f"{type(error).__name__}: {error}")
        return []
    return [row[0] for row in reversed(rows)]


def _briefing_messages(facts: _Facts, stage_type: str):
    """What one Worker's briefing says about messages, or ``None`` for nothing.

    The human's notes reach every Worker. The Workers' own notes and the offer
    to leave one are the project's to switch (``messages.enabled``), and the
    offer is made only to a Worker that has a Worker after it: the report
    Stage's Workers end the Task and a docs Worker has its own briefing.
    """
    if stage_type == DOCS_KIND:
        return None
    enabled = bool(_settings_of(facts).get("messages.enabled"))
    incoming = [{"sender": "the human", "text": note}
                for note in getattr(facts, "human_notes", ())]
    if enabled:
        incoming.extend(getattr(facts, "messages", ()))
    outbox = enabled and stage_type in ("test", "implementation")
    if not incoming and not outbox:
        return None
    return {"incoming": incoming, "outbox": outbox}


def _record_messages(conn, facts: _Facts, run: _Run, *, passed: bool) -> None:
    """Pass what one attempt left through the message gate.

    An attention request is recorded whatever happened to the attempt — a
    Worker that could not finish is exactly who needs the human — and reaches
    no Worker. A note is recorded only from an attempt that passed its gates,
    and it joins ``facts.messages`` only when the scan flagged nothing: a
    flagged note is kept as evidence with the flags in its ``reason`` and is
    quoted to nobody. Nothing here can change the attempt's outcome: a failure
    to record is one event and the Task goes on.
    """
    sender = _sender(run)
    pending = []
    if run.attention:
        why = f"attention requested by {sender}"
        if run.attention_flags:
            why += f"; scan flags: {', '.join(run.attention_flags)}"
        pending.append(("attention_request", "worker_attention", run.attention,
                        run.attention_flags, False, why))
    if run.message and passed and _settings_of(facts).get("messages.enabled"):
        delivered = not run.message_flags
        why = (f"passed on to the later Workers, from {sender}" if delivered else
               f"refused by the message gate: {', '.join(run.message_flags)};"
               f" from {sender}")
        pending.append(("note", "worker_message", run.message, run.message_flags,
                        delivered, why))
    correlation = {**facts.correlation, "attempt": run.attempt_id}
    for kind, source_kind, text, flags, delivered, why in pending:
        digest = hashlib.sha256(
            f"{facts.task['id']}:{facts.correlation['epoch']}:{run.attempt_id}:"
            f"{kind}:{text}".encode("utf-8")).hexdigest()
        try:
            agent_messages.append(
                conn, kind=kind, owner_id=facts.task["id"], body=text,
                source_kind=source_kind, source_sha=digest, reason=why,
                source_ref=f"attempt:{run.attempt_id}")
        except Exception as error:   # noqa: BLE001 — a message never costs an attempt
            conn.rollback()
            debuglog.emit(COMPONENT, "scheduler.message_failed", **correlation,
                          message_kind=kind,
                          reason=f"{type(error).__name__}: {error}")
            continue
        debuglog.emit(COMPONENT, "scheduler.message", **correlation,
                      position=run.position, message_kind=kind,
                      delivered=delivered, flags=list(flags), chars=len(text))
        if delivered and isinstance(getattr(facts, "messages", None), list):
            facts.messages.append({"sender": sender, "text": text})


def _settings_of(facts):
    """The execution's resolved settings; the catalog's defaults when it holds none.

    ``carry`` resolves them at the claim. A caller that built its own facts
    without them — a test of one gate, a path that never claimed — runs under
    the defaults, exactly as every execution did before settings existed.
    """
    resolved = getattr(facts, "settings", None)
    return resolved if resolved is not None else _DEFAULT_SETTINGS


_DEFAULT_SETTINGS = settings.resolve()


def _limits(facts: _Facts) -> Limits | None:
    """This project's Sandbox limits, or ``None`` when it changed none of them.

    ``None`` is "say nothing": the Sandbox is then created exactly as it always
    was, with the contract's own defaults, and a caller that never knew about
    limits is handed no new argument.
    """
    limits = Limits(**_settings_of(facts).sandbox())
    return None if limits == Limits() else limits


def _gate_skipped(facts: _Facts, run: _Run, name: str, setting: str) -> None:
    """Record that a switchable gate did not run, and which setting said so.

    A gate that is off is a fact about the attempt, so it is an event of its own
    rather than a silence: the evidence of an execution shows every gate that
    judged it and every one its project switched off.
    """
    debuglog.emit(COMPONENT, "scheduler.gate_skipped", **facts.correlation,
                  attempt=run.attempt_id, position=run.position, gate=name,
                  setting=setting)


def _project_checks(facts: _Facts, run: _Run, tree, image, labels, limits) -> None:
    """Run the project's own gates for this Stage type, in the file's order.

    Each one is a command from the project file's ``gates.checks``, run by
    ``gates.run_check`` in a fresh Sandbox on the commit under judgment — the
    Scheduler's own run, with no model near it. The first that refuses ends the
    attempt exactly as an engine gate does: its gate is ``check:<name>``, the end
    of its output is the attempt's output, and the Failure Report the next
    attempt reads carries both.
    """
    for check in _settings_of(facts).checks(run.stage["type"]):
        def judge(check=check):
            try:
                gates.run_check(tree, check, image=image, labels=labels, **limits)
            except gates.StageFailure as failure:
                run.output = failure.facts.get("output", "")
                raise
        _check(facts, run, f"check:{check['name']}", judge, detail=check["command"])


def _scan_findings(checkout, facts: _Facts, run: _Run) -> None:
    """Record the advisory Findings of an accepted implementation attempt.

    The scan gets three of the Scheduler's own facts and nothing else: the
    change list it computed against the commit the Worker started from, a clean
    export of that commit and one of the commit the Worker produced. Both trees
    are needed — a status flag cannot tell a removed line from an untouched one,
    which is why ``scan`` demands the base tree.

    The two architecture rules join the diff's own Findings:
    ``findings.scan_architecture`` reads this execution's snapshot — the record
    stored on the facts, or None for a project that has not opted in — and
    the same change list, and its Findings follow the diff's in the attempt's
    evidence and the pull request body. They decide exactly as little.

    ``architecture-dependency`` follows them: :func:`_dependency_findings`
    reads the same snapshot and the code graphs of the same two exports.

    ``codegraph-dependents`` joins last:
    :func:`_codegraph_findings` compares this execution's Code-Graph Snapshot
    with an extraction of the same head export the diff rules just read.

    It runs only where the implementation gate accepted the attempt, so the
    Findings describe the diff that reaches the branch and the pull request body;
    the changes a refused attempt left are evidence and are not in that diff.
    Nothing here can change an outcome: a scan that raises is one event, the
    attempt keeps the empty record it had, and the position carries on exactly
    as it would have.
    """
    correlation = {**facts.correlation, "attempt": run.attempt_id}
    try:
        with _tree(checkout, run.start) as base_tree:
            with _tree(checkout, run.head_sha) as tree:
                scanned = list(findings.scan(
                    run.changes, tree, base_tree=base_tree,
                    frozen=sorted(_frozen(facts))))
                dependents = _codegraph_findings(facts, run, tree, correlation)
                dependencies = _dependency_findings(
                    facts, run, base_tree, tree, correlation)
        scanned += list(findings.scan_architecture(
            run.changes, getattr(facts, "snapshot", None)))
        scanned += dependencies
        scanned += list(findings.scan_decisions(
            run.changes, getattr(facts, "decisions", None)))
        scanned += dependents
    except Exception as error:
        debuglog.emit(COMPONENT, "scheduler.findings_error", **correlation,
                      error=f"{type(error).__name__}: {error}")
        return
    run.findings = tuple(scanned)
    run.scanned = True
    debuglog.emit("gates", "gates.findings", **correlation,
                  count=len(run.findings))


def _codegraph_findings(facts, run, tree, correlation) -> list:
    """The ``codegraph-dependents`` Findings of one accepted attempt.

    The base graph is this execution's own valid
    Code-Graph Snapshot, read through :func:`_codegraph_document` — the same
    read the briefing's block makes — and the head graph is extracted here from
    ``tree``, the Scheduler's clean export of the commit the attempt produced.
    That tree is a Worker's work, so it meets ``codegraph.prescreen`` before any
    reader: a head tree the pre-screen refuses gives no Finding at all, rather
    than a comparison against half a graph. So does an execution whose claim
    recorded no snapshot, or one that is not ``valid`` — and then nothing is
    read and nothing extracted.

    It decides nothing, and it cannot cost another rule its answer: any failure
    — an unreadable record, an extraction that raises — is one
    ``scheduler.findings_error`` event and an empty list, and the diff's and the
    architecture's Findings stand exactly as they were.
    """
    record = getattr(facts, "codegraph", None)
    if not isinstance(record, dict) or record.get("id") is None:
        return []
    try:
        base = _codegraph_document(facts)
        if base is None or codegraph.prescreen(tree) is not None:
            return []
        return list(findings.scan_codegraph(
            run.changes, base, codegraph.extract(tree)))
    except Exception as error:
        debuglog.emit(COMPONENT, "scheduler.findings_error", **correlation,
                      error=f"{type(error).__name__}: {error}")
        return []


def _dependency_findings(facts, run, base_tree, tree, correlation) -> list:
    """The ``architecture-dependency`` Findings of one accepted attempt.

    Only an execution whose Architecture Snapshot is ``valid`` reads anything:
    every other project — and that is most of them — costs no extraction at
    all. The two code graphs are extracted here from the Scheduler's clean
    exports of the commit the attempt started from and the one it produced, so
    "new" means new in this attempt's change, exactly the change list the other
    rules read. Both trees are a Worker's work and meet ``codegraph.prescreen``
    first; a tree it refuses gives no Finding rather than a comparison against
    half a graph.

    It decides nothing, and it cannot cost another rule its answer: a failure
    is one ``scheduler.findings_error`` event and an empty list.
    """
    snapshot = getattr(facts, "snapshot", None)
    if not isinstance(snapshot, dict) or snapshot.get("status") != "valid":
        return []
    try:
        if (codegraph.prescreen(base_tree) is not None
                or codegraph.prescreen(tree) is not None):
            return []
        return list(findings.scan_architecture_dependencies(
            run.changes, snapshot, codegraph.extract(base_tree),
            codegraph.extract(tree)))
    except Exception as error:
        debuglog.emit(COMPONENT, "scheduler.findings_error", **correlation,
                      error=f"{type(error).__name__}: {error}")
        return []


# --- the independent reviewer --------------------------------------------------
#
# A reviewer is a report-Stage Worker and nothing more: no fourth Stage, no
# second model, no second engine. What sets it apart is that it leaves nothing
# and decides nothing. Its presence is the plan's — nothing here, in the
# validator or anywhere else, inserts one — and every function below is a no-op
# for a Task whose plan names none.


def _is_reviewer(run: _Run) -> bool:
    """Whether this position is the independent reviewer.

    The mark is the profile, not the ordinal: the plan names a profile, the
    validator requires that profile to be the report Stage's first Worker when
    the Stage holds two, and the profile is what gives the position its own
    prompt, its own tools and its own deadline.
    """
    return (run.stage["type"] == "report"
            and run.profile["name"] == stages.REVIEWER_PROFILE)


def _review_changes(changes) -> None:
    """The reviewer's whole gate: it leaves nothing at all.

    ``gates.check_report`` allows a report Worker to add files, which is right
    for the Reporter — the note is an addition — and wrong for the reviewer,
    whose diff must be empty. A refusal here is a model failure of the
    reviewer's own attempt, so it names the report gate and the attempt is
    recorded like any other refused one.
    """
    if changes:
        status, path = changes[0]
        raise gates.StageFailure(
            f"the reviewer changed a file: {status} {path}",
            {"gate": "report",
             "detail": f"the independent reviewer changed {status} {path} — it"
                       f" changes no tracked file and adds none"})


def _review_event(run: _Run, correlation) -> None:
    """Record the bytes of a reviewer's note.

    ``(attempt, bytes)`` and the flags the scan raised on it, passed or
    failed: the note is model text that belongs in the pull request body as
    untrusted text, never in a log line, and a reviewer that left none is a fact
    the stream holds too. The flags are names, not text, and they decide nothing.
    The attempt is the correlation's own, as every other event
    of the position is.
    """
    debuglog.emit("gates", "gates.review", **correlation,
                  position=run.position,
                  bytes=len(run.review_note.encode("utf-8")),
                  flags=list(run.review_flags))


def _review_note(facts: _Facts) -> str:
    """The reviewer's note, if this plan held one — else the empty string.

    It is read from the reviewer's own position, never from the Reporter's,
    whose note is the Success Report's own section. ``facts.runs`` holds the
    positions that passed, so a reviewer that failed contributes no note: the
    section then reads ``Independent review: failed (<reason>)``, the
    Scheduler's own line, so a failed review never reads like a plan that held
    none. A reviewer that passed but whose Task failed later still contributes
    its note, because what it said is still true.

    A note the scan flagged carries one ``Reviewer note flags:`` line
    after it — the flags' names, in the scan's own order — so the human reading
    the reviewer's section sees what the scan named. The line
    is a report: it changes no verdict, no retry and no Task state, and a clean
    note renders exactly as it did.
    """
    for run in facts.runs:
        if _is_reviewer(run):
            if not run.review_flags:
                return run.review_note
            return (f"{run.review_note}\n\nReviewer note flags:"
                    f" {', '.join(run.review_flags)}")
    # A caller that built its own facts may hold no such field.
    failure = getattr(facts, "review_failure", "")
    if failure:
        return f"Independent review: failed ({failure})"
    return ""


def _left_a_note(run: _Run) -> bool:
    """Whether a reviewer that passed left a note: white space is none."""
    return bool(run.review_note.strip())


def _top_of_body(facts: _Facts, *, findings, regressions: int = 0,
                 green: bool = False) -> str:
    """The lines a Task's pull request body opens with, above the report.

    What the owner reads before anything else, assembled from the Scheduler's
    own facts and never from a model's words. Today that is one line, when the
    pull request carries something written for the person who merges it — an
    advisory Finding, an Independent Review with a note, a regression of the
    whole suite — which decides nothing by itself and is easy to merge past.
    ``findings`` are the Findings the body lists, ``regressions`` how many
    regressions it names. A green Task (``green``) adds the existing tests that
    failed on the base commit and that it repaired or changed; that its
    Architecture Model was not updated, and why, where the Model Worker was
    considered and did not update it; and what its documentation left undone:
    the units the docs Worker did not bring up to date, and the files it added
    that no unit covers. A later first line of the body joins
    the list here,
    so the body has one top. ``""`` when there is nothing to say, and the body
    opens as it always did.
    """
    lines = []
    reviewed = any(_is_reviewer(run) and _left_a_note(run) for run in facts.runs)
    carried = reports.read_first(findings=len(findings), review=reviewed,
                                 regressions=regressions)
    if carried:
        lines.append(f"**Read this first:** before you merge, read what this pull"
                     f" request carries in its sections below: {carried}."
                     f" No gate's verdict depends on any of it.")
    if green:
        # A green Task's tests that failed on the base commit: the ones it
        # repaired, and the ones its test Stage changed.
        lines.extend(_red_before_top(facts))
        # A green Task's Architecture Model, when the Model Worker did not
        # update it; then its documentation: the units the docs Worker did not
        # bring up to date, and the files no unit covers.
        lines.extend(_model_top(facts))
        lines.extend(_planned_top(facts))
        lines.extend(_docs_top(facts))
    return "".join(f"{line}\n\n" for line in lines)


#: How many tests a line at the top of a pull request names; the rest are
#: counted, and the matrix's table and the Evidence Package hold them all.
TOP_TESTS = 5


def _red_before_top(facts: _Facts) -> list:
    """The lines at the top of a green Task's pull request about existing
    tests that failed on the base commit: the ones the Task repaired — kept as
    they were, passing now — and the ones its test Stage changed, whose new
    form failed before the implementation and passes after it. Both decide
    nothing the gates did not; they are what an owner would otherwise have to
    find in the matrix. Where the matrix only reports, neither line claims
    what its findings say was not so."""
    rows = facts.matrix.get("rows_read")
    if not rows or not getattr(rows, "repairs", False):
        return []
    lines = []
    fixed = matrix.repaired(rows)
    if fixed:
        one = len(fixed) == 1
        lines.append(f"**Repaired tests:** {len(fixed)} existing test{'' if one else 's'}"
                     f" that failed on the base commit pass{'es' if one else ''} now,"
                     f" as {'it was' if one else 'they were'}:"
                     f" {matrix.listed(fixed, TOP_TESTS)}.")
    changed = matrix.changed_red(rows)
    if changed:
        one = len(changed) == 1
        by_name = {row["test"]: row for row in rows}
        # Under `required` each new form held to the rule, or the Task would
        # not be green; where the matrix only reports, the line claims it
        # only where it is so.
        if all(matrix.new_form_held(by_name[name], rows) for name in changed):
            held = (f"{'Its' if one else 'Each'} new form failed before the"
                    f" implementation and passes after it")
        else:
            held = (("Its new form did not both fail before the implementation and"
                     " pass after it" if one else
                     "Not every new form both failed before the implementation and"
                     " passes after it")
                    + ": the project's matrix only reports, and its findings say so")
        lines.append(f"**Changed tests that failed before:** the test Stage changed"
                     f" {len(changed)} existing test{'' if one else 's'} that failed on"
                     f" the base commit: {matrix.listed(changed, TOP_TESTS)}. {held};"
                     f" the section *Existing tests retired* shows the text before"
                     f" and after.")
    return lines


#: How much of a failed reviewer's reason the pull request carries.
REVIEW_FAILURE_LIMIT = 300


def _failed_review(run: _Run, correlation) -> str:
    """Why the reviewer failed, as one line: the gate and its detail, as the
    attempt's own ``reason`` holds them, with every run of white space one
    space, and cut at :data:`REVIEW_FAILURE_LIMIT` characters.

    The words are the Scheduler's — the gate's verdict on the attempt — but the
    detail can name what the reviewer did, such as a path it chose, so the line
    is scanned like every other text a model can shape before it is kept: its
    invisible characters are removed, and what the scan flags is one
    ``skills.text_flagged`` event with the attempt it belongs to. A flag changes
    nothing else.
    """
    reason, flags = textscan.scan(" ".join(f"{run.gate}: {run.detail}".split()))
    if flags:
        debuglog.emit("skills", "skills.text_flagged", **correlation, flags=flags)
    if len(reason) > REVIEW_FAILURE_LIMIT:
        reason = reason[:REVIEW_FAILURE_LIMIT - 1] + "…"
    return reason


def _check(facts, run: _Run, name: str, check, *, detail: str = "") -> None:
    """Run one gate and record its verdict as the Scheduler's own fact.

    The pure gate functions emit nothing; this is where their verdict reaches
    the event stream, with the attempt and position that produced it.
    """
    correlation = {**facts.correlation, "attempt": run.attempt_id}
    try:
        check()
    except gates.StageFailure as failure:
        debuglog.emit(COMPONENT, "scheduler.gate", **correlation,
                      position=run.position, gate=name, passed=False,
                      detail=failure.facts.get("detail") or str(failure))
        raise
    debuglog.emit(COMPONENT, "scheduler.gate", **correlation,
                  position=run.position, gate=name, passed=True, detail=detail)


# --- documentation in every Task -----------------------------------------------
#
# Everything below applies only to a code Task of a project that opted in; a
# project without `docs` gets no fragment, no protected path and no flag, and
# every briefing, gate and pull request body it produces is the one it always
# was. The opt-in is the project row's, which the bootstrap copied from the
# project file; the units are read from the Task's own trees, never
# from Git history.


def _docs_config(conn, project_id) -> dict:
    """The project's documentation opt-in, as its row in the queue holds it.

    A project that has not opted in answers ``{"enabled": False, ...}`` — the
    default the migration carries — and nothing is ever written into its
    repository.
    """
    row = conn.execute(
        "SELECT docs_enabled, docs_dir FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    conn.commit()
    if row is None:
        return {"enabled": False, "directory": projects.DEFAULT_DOCS_DIR}
    return {"enabled": bool(row[0]),
            "directory": row[1] or projects.DEFAULT_DOCS_DIR}


def _docs_protected(checkout, base: str, docs: dict) -> tuple:
    """The documentation paths no Worker of this Task may touch.

    Every unit of the Task's start tree, by its path, plus the changelog
    fragment directory: they are the Scheduler's own files, and the gate
    compares the path a Worker changed against this list. A project without
    docs gets the empty tuple, so its gates are exactly what they were.
    """
    if not docs.get("enabled"):
        return ()
    directory = docs["directory"]
    with _tree(checkout, base) as tree:
        units = sorted(pdocs.units(tree, directory))
    return tuple([*units, f"{directory}/changes/**"])


def _check_units(facts: _Facts, checkout, run: _Run) -> None:
    """No Worker of a code Task writes a documentation unit.

    A unit that existed when the Task started is protected by path, which the
    path gate refuses. This is the other half of the same rule: a file a Worker
    *adds* under the docs directory that ``pdocs.load_unit`` reads as a unit is
    a unit too, and no list written before the Worker ran could have named it.
    A project without docs is not checked at all, and a file under the docs
    directory that is not a unit — prose, a changelog fragment — is left to the
    path gate like any other file.
    """
    docs = facts.docs
    if not docs.get("enabled"):
        return
    prefix = docs["directory"].rstrip("/") + "/"
    for status, path in run.changes:
        if status not in ("A", "M") or not path.startswith(prefix):
            continue
        text = _checkout_text(checkout, path)
        if text is None or pdocs.load_unit(text) is None:
            continue
        _check(facts, run, "protected", lambda: _unit_failure(status, path))


def _unit_failure(status: str, path: str) -> None:
    """The protected-gate failure a Worker's documentation unit deserves."""
    raise gates.StageFailure(
        f"{status} {path}: a documentation unit",
        {"gate": "protected",
         "detail": f"{status} {path}: a documentation unit — only the Scheduler "
                   f"and a docs Task write one"})


def _write_docs(conn, checkout, facts: _Facts) -> list | None:
    """The Task's fragment and its stale flags.

    Runs on the success path, after the report Stage and before the Task's one
    pull request: the fragment is rendered from the Scheduler's own
    facts, and every unit whose covered paths this Task changed against its base
    commit has its stamp recomputed on the committed tree and is marked stale
    when the stamp moved — a unit the docs Worker brought up to date carries
    the stamp of this very tree, so it is not. Both are committed as the
    Scheduler, on the Task's branch. No ``doc_units`` row is written: the queue's
    record of the units follows the default branch and is read from its new
    head once a merge has moved it (``outline_refresh.record_docs``), so a pull
    request closed unmerged changes no row. The paths it flagged come back for
    the pull request body. No model is involved, nothing here can write a body,
    and a project that has not opted in returns None and writes nothing.
    """
    docs = facts.docs
    if not docs.get("enabled"):
        return None
    if facts.task.get("kind") == DOCS_KIND:
        # A docs Task writes no changelog fragment and flags nothing: its whole
        # product is the unit front matter it stamped itself.
        return None
    task_id = facts.task["id"]
    directory = docs["directory"]
    changed = checkout.changes(facts.base)

    read = checkout.head()
    stale: list = []
    with _tree(checkout, read) as tree:
        for path, unit in sorted(pdocs.units(tree, directory).items()):
            if not _covers_any(unit.covers, changed):
                continue
            fresh = pdocs.stamp(tree, unit.covers)
            if fresh == unit.stamp:
                continue          # the unit still describes what it covers
            text = _checkout_text(checkout, path)
            if text is None:
                continue
            # Only the front matter changes; the body and the stamp stay byte
            # for byte, because a stale unit still describes the revision it
            # was stamped against (``mark_stale``).
            _write_text(checkout, path, pdocs.mark_stale(text, task_id))
            stale.append((path, unit.stamp))

    fragment = (Path(directory) / "changes" / f"{task_id}.md").as_posix()
    _write_text(checkout, fragment, pdocs.changelog_fragment(
        _fragment_facts(facts, changed)))
    checkout.commit("docs: changelog fragment and stale units")

    debuglog.emit(COMPONENT, "docs.fragment", **facts.correlation, path=fragment)
    debuglog.emit(COMPONENT, "docs.flagged", **facts.correlation,
                  units=[path for path, _stamp in stale])
    return [path for path, _stamp in stale]


def _covers_any(covers, changes) -> bool:
    """Whether any path this Task changed matches one of a unit's globs."""
    return any(gates.matches(path, cover)
               for _status, path in changes for cover in covers)


def _fragment_facts(facts: _Facts, changes) -> dict:
    """The changelog fragment's facts, every one of them the Scheduler's own."""
    return {"task_id": facts.task["id"], "task_title": facts.task["title"],
            "stages": [{"type": run.stage["type"], "verdict": _stage_verdict(run)}
                       for run in facts.runs],
            "changes": changes, "note": _reporter_note(facts)}


# The verdict each Stage's own gate drew, as the fragment reports it: a test
# Stage that passed is the red run the implementation had to make green.
_STAGE_VERDICTS = {"test": "red", "implementation": "green", "report": "pass"}


def _stage_verdict(run: _Run) -> str:
    return _STAGE_VERDICTS.get(run.stage["type"], run.stage["type"])


def _stale_section(units) -> str:
    """The pull request's list of the units this Task made stale."""
    lines = ["", "Stale documentation units:"]
    lines += [f"- {path}" for path in units] or ["none"]
    return "\n".join(lines) + "\n"


def _checkout_text(checkout, path: str) -> str | None:
    """One file of the Scheduler's own checkout as text, or None."""
    try:
        return (Path(checkout.path) / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _write_text(checkout, path: str, text: str) -> None:
    """Write one file the Scheduler rendered into its own checkout."""
    target = Path(checkout.path) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


# --- docs Tasks ----------------------------------------------------------------
#
# A docs Task rewrites the documentation units it names and nothing else. Its
# Stages are `docs` and `report`, it has no test Stage and no Acceptance Command,
# and each of its `docwriter` Workers owns exactly one unit file. The only gate
# is the path gate; the front matter of every unit it touches is written here, by
# the Scheduler, and never by the model. Nothing below creates a docs Task.

# The one briefing a docs Worker receives. A docs Task has no test Stage and no
# Acceptance Command, so it is not the code Task briefing: the unit
# the Worker must describe and the globs that unit covers stand where the
# Acceptance Command and the frozen set stand there. The binding rules, the
# forbidden paths and the skills section are `briefing`'s own, so no rule is
# restated here and no skill is rendered in a second format.
DOCS_BRIEFING = """# Task {task_id} — {task_title}

## Stage {stage_no} of {stage_count}: docs — Worker {worker_no} of {worker_count}

Rewrite the documentation unit below so that it describes the files it covers as
they are now. Write only the unit's body: the Scheduler writes its front matter —
`covers`, `stamp`, `status` — itself, and discards any front matter you write.
This Task has no test Stage and no Acceptance Command; its only gate is that you
changed the one unit below and nothing else.

## Unit

- {unit}

## Covers

{covers}

## Goal

{goal}

## You may change

- {unit}

## You may not change

{may_not_change}

## Rules

{rules}{skills}{previous_attempt}
"""


def _docs_briefing(task, plan, stage, worker, unit, covers, *, forbidden=(),
                   failure=None, skills=(), record=None) -> str:
    """The briefing one docs Worker receives."""
    previous = ""
    if failure:
        previous = f"\n## Previous attempt\n\n{failure}\n"
    return DOCS_BRIEFING.format(
        task_id=task["id"],
        task_title=task["title"],
        stage_no=stage["ordinal"],
        stage_count=len(plan["stages"]),
        worker_no=worker["ordinal"],
        worker_count=len(stage["workers"]),
        unit=unit,
        covers="\n".join(f"- {cover}" for cover in covers)
               or "(none declared — the unit's own front matter must name them)",
        goal=task["body"],
        may_not_change="\n".join(f"- {path}" for path in forbidden)
                       or "(nothing else — every other path is refused)",
        rules="\n".join(f"- {rule}" for rule in briefing.BINDING_RULES),
        skills=(briefing._decisions_section(record)
                + briefing._skills_section(skills)),
        previous_attempt=previous,
    )


def _docs_forbidden(facts: _Facts, worker) -> list:
    """What a docs Worker may not change: every other unit, and the fragments.

    A docs Task's own units are its Workers' paths, so the forbidden list is the
    other Workers' paths — every unit but this one — plus the changelog-fragment
    directory, which is the Scheduler's own. The project's protected
    runner-configuration paths are deliberately absent: a docs Task's gate is the
    path gate alone, and a path it does not enforce has no business in a
    briefing.
    """
    directory = facts.docs.get("directory") or projects.DEFAULT_DOCS_DIR
    return [*briefing._others(facts.plan["stages"], worker),
            f"{directory}/changes/**"]


def _docs_unit(worker) -> str:
    """The one unit a docs Worker names — its whole ``paths``."""
    paths = list(worker.get("paths") or ())
    if len(paths) != 1:
        raise gates.StageFailure(
            f"a docs Worker names exactly one unit, not {len(paths)}",
            {"gate": DOCS_KIND,
             "detail": f"worker {worker.get('ordinal')} names {len(paths)} paths"})
    return paths[0]


def _docs_covers(conn, checkout, task_id, unit, start) -> tuple:
    """What one unit covers: the Task's declaration, else the unit's own.

    ``task_doc_units`` is the Task's own word for it and wins. A NULL there means
    the unit keeps the globs its front matter already declares, which are read
    from the commit the position started from — never from the Worker's output,
    whose front matter the Scheduler discards. A unit with neither is refused by
    the ``docs`` gate: nothing would say which files it documents.
    """
    declared = _declared_covers(conn, task_id, unit)
    if declared:
        return declared
    return _covers_at(checkout, start, unit)


def _declared_covers(conn, task_id, unit) -> tuple:
    """The globs this Task declared for one unit, or () when it declared none."""
    row = conn.execute(
        "SELECT covers FROM task_doc_units WHERE task_id = %s AND path = %s",
        (task_id, unit)).fetchone()
    conn.commit()
    return tuple(row[0]) if row is not None and row[0] is not None else ()


def _covers_at(checkout, ref: str, unit: str) -> tuple:
    """The globs a unit's own front matter declares at ``ref``, or ()."""
    with _tree(checkout, ref) as tree:
        try:
            text = (Path(tree) / unit).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ()
    loaded = pdocs.load_unit(text)
    return tuple(loaded.covers) if loaded is not None else ()


def _no_covers(unit: str) -> None:
    """The ``docs`` gate's refusal: nothing says what this unit covers."""
    raise gates.StageFailure(
        f"{unit}: no covers",
        {"gate": DOCS_KIND,
         "detail": f"{unit} declares no covers and its Task named none — nothing"
                   f" says which files it documents"})


def _judge_docs(conn, checkout, facts: _Facts, run: _Run) -> None:
    """A docs Worker's one gate, and the front matter only the Scheduler writes.

    The gate is the path gate and nothing else: the change must stay inside the
    one unit this Worker was given, so a docs Task cannot change code.
    There is no Acceptance Command and no red or green verdict. After
    the gate the Scheduler writes the unit's front matter itself — the globs the
    Task declared or the unit already had, a stamp recomputed on the committed
    tree, ``status: fresh`` — discarding any front matter the Worker wrote. The
    row the panel lists is written once the merge has moved the default
    branch, as every unit's is.
    """
    task_id = facts.task["id"]
    unit = run.unit

    _check(facts, run, "paths",
           lambda: gates.check_paths(run.changes, run.worker["paths"]))
    if not run.covers:
        _check(facts, run, DOCS_KIND, lambda: _no_covers(unit))
        return

    # The Worker's own text: its body, and whatever front matter it wrote, which
    # `mark_fresh` below replaces.
    text = _checkout_text(checkout, unit) or ""
    # The Worker's unit is committed first, and the stamp is computed on that
    # commit — never on the working directory, where an ignored file the change
    # list never saw could still move a stamp.
    run.head_sha = checkout.commit(f"Task {task_id}: docs {unit}")
    with _tree(checkout, run.head_sha) as tree:
        fresh = pdocs.stamp(tree, run.covers)
    _write_text(checkout, unit, pdocs.mark_fresh(text, run.covers, fresh))
    run.head_sha = checkout.commit(f"Task {task_id}: docs {unit} front matter")
    # No `doc_units` row is written here: the record follows the default
    # branch, and this unit reaches it only through the owner's merge.

    debuglog.emit(COMPONENT, "docs.stamped", **{**facts.correlation,
                                                "attempt": run.attempt_id},
                  path=unit, covers=list(run.covers), stamp=fresh)


# --- the frozen record ---------------------------------------------------------


def _frozen(facts: _Facts) -> dict:
    """The execution's frozen record, read fresh from the queue every time.

    The queue's ``frozen_files`` rows for (task, epoch) are the only frozen set
    — never a list held in memory across attempts or positions, a file, or a
    pull request body — and a reclaimed or requeued Task is a new execution with
    its own empty record.
    """
    return queue.frozen(facts.connection, facts.task["id"],
                        facts.correlation["epoch"])


def _frozen_detail(frozen) -> str:
    """The frozen files with their hashes, as the gate's own verdict records them."""
    return ", ".join(f"{path} {digest}"
                     for path, digest in sorted(dict(frozen).items())) or "(none)"


def _frozen_now(checkout, facts: _Facts, run: _Run) -> None:
    """``check_frozen`` on a clean export of the commit in hand.

    The record is read fresh and the tree is exported from the commit about to
    be judged, pushed or proposed — never the Scheduler's working directory.
    """
    frozen = _frozen(facts)
    with _tree(checkout, checkout.head()) as tree:
        _check(facts, run, "frozen", lambda: gates.check_frozen(tree, frozen),
               detail=_frozen_detail(frozen))


def _guard_frozen(checkout, facts: _Facts, run: _Run, where: str) -> None:
    """The same check, immediately before a push or a pull request.

    Every position has already judged the commit it produced, so this is the
    last look at the commit the Scheduler is about to make public. A commit that
    no longer holds the frozen hashes is a commit that may not be pushed, and
    there is no other commit to push or propose in its place: the Scheduler
    abandons the Task rather than publish a change the record refuses. No
    position is left to retry, so this is deliberately not a ``StageFailure``:
    the Task stays claimed, its lease expires, and the reaper makes it a new
    execution with its own frozen record.
    """
    try:
        _frozen_now(checkout, facts, run)
    except gates.StageFailure as failure:
        raise _Abandoned(f"frozen at {where}: "
                         f"{failure.facts.get('detail') or failure}") from None


# --- the Task's two ends -------------------------------------------------------


def _succeed(conn, claim, project, deps, checkout, facts, branch) -> str:
    """Green: the Success Report, one pull request, and `reviewing`."""
    task = facts.task
    task_id = task["id"]
    epoch = claim.epoch
    claimant = task["claimed_by"]

    # The Scheduler's own documentation work, after the report Stage and
    # before its one pull request. None for a project without docs,
    # in which case the body is the report it always was.
    stale = _write_docs(conn, checkout, facts)
    report = _success_facts(facts)
    held = facts.matrix.get("regression") or {}
    body = _top_of_body(facts, findings=report["findings"],
                        regressions=len(held.get("regressions") or ()), green=True)
    body += reports.success_report(report)
    body += _model_section(facts)
    if stale is not None:
        body += _stale_section(stale)
        body += _docs_worker_section(facts)
    body += _decisions_pull_section(facts)
    body += _criteria_section(facts)
    body += _matrix_section(facts)
    body += _type_section(facts, checkout)
    body += _proofs_section(facts)
    body += _crosscheck_section(facts)
    body += _holdout_section(facts)
    body += regression.section(facts.matrix.get("regression"))

    if not queue.heartbeat(conn, task_id, claimant, epoch, deps.engine.lease_seconds):
        raise _Abandoned("heartbeat")
    _guard_frozen(checkout, facts, facts.runs[-1], "push")
    try:
        checkout.push()
    except PushRejected as rejected:
        raise _Abandoned(f"push: {rejected}") from None

    head = checkout.head()
    _guard_frozen(checkout, facts, facts.runs[-1], "pull request")
    # The package is sealed here, with everything up to the last guard in it,
    # so the body it travels in can name its root.
    body += _evidence_section(facts.proof, facts.correlation, "green")
    number, url = _open_pull(deps, project, branch,
                             title=f"Task {task_id} — {task['title']}", body=body)
    if not queue.set_pr(conn, task_id, claimant, epoch, number, url, head):
        raise _Abandoned("set_pr")
    if not queue.transition(conn, task_id, REVIEWING, claimant=claimant, epoch=epoch):
        raise _Abandoned("transition building->reviewing")
    debuglog.emit(COMPONENT, "scheduler.reviewing", **facts.correlation,
                  pull=number, url=url)
    return REVIEWING


def _fail(conn, claim, project, deps, checkout, facts, refusal) -> str:
    """Refused: the Failure Report on the last passing commit, a draft pull
    request, and `failed` — there is no second channel."""
    task = facts.task
    task_id = task["id"]
    epoch = claim.epoch
    claimant = task["claimed_by"]
    run = refusal.run
    reason = f"{run.gate}: {run.detail}"
    # Read before anything is written, from the position's own attempt rows.
    hint = _specification_hint(conn, facts, run)
    failure = {**_failure_facts(facts, run),
               "specification_hint": hint["text"] if hint else ""}
    body = _top_of_body(facts, findings=failure["findings"])
    body += reports.failure_report(failure)
    if run.gate == matrix.PROOF_GATE:
        # The tests the Task retired, each with how it ended in the proof run
        # that refused it: every test retired without need, and every removed
        # test that failed on the base commit, by name.
        body += _old_tests_section(facts, run.proof_run)
    body += _decisions_pull_section(facts)

    debuglog.emit(COMPONENT, "scheduler.refused", **facts.correlation,
                  attempt=run.attempt_id, position=run.position, gate=run.gate,
                  detail=run.detail)

    # The failed attempt's changes were evidence and are already discarded, so
    # this lands on the last commit that passed a gate.
    path = Path(checkout.path) / "sorry" / "reports" / f"{task_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    head = checkout.commit(f"Task {task_id}: failure report")

    if not queue.heartbeat(conn, task_id, claimant, epoch, deps.engine.lease_seconds):
        raise _Abandoned("heartbeat")
    _guard_frozen(checkout, facts, run, "push")
    try:
        checkout.push()
    except PushRejected as rejected:
        raise _Abandoned(f"push: {rejected}") from None

    _guard_frozen(checkout, facts, run, "pull request")
    # A refused Task's package is sealed like a green one's: the draft names
    # its root, and the committed report above is one of its commits.
    body += _evidence_section(facts.proof, facts.correlation, "refused")
    number, url = _open_pull(deps, project, checkout.branch,
                             title=f"WIP: Task {task_id} — {task['title']}", body=body)
    if not queue.set_pr(conn, task_id, claimant, epoch, number, url, head):
        raise _Abandoned("set_pr")
    # The hint, or None, which clears the one an earlier execution left.
    if not queue.set_specification_hint(conn, task_id, claimant, epoch, hint):
        raise _Abandoned("set_specification_hint")
    if not queue.transition(conn, task_id, FAILED, claimant=claimant, epoch=epoch,
                            reason=reason):
        raise _Abandoned("transition building->failed")
    debuglog.emit(COMPONENT, "scheduler.failed", **facts.correlation,
                  pull=number, url=url, reason=reason)
    return FAILED


def _open_pull(deps, project, branch, *, title, body) -> tuple:
    """The Task's one pull request: reuse the branch's open one, else open it."""
    found = deps.forge.find_open_pull(project.owner, project.repo, branch)
    if found is not None:
        pull = deps.forge.edit_pull(project.owner, project.repo, found["number"],
                                    title=title, body=body)
    else:
        pull = deps.forge.create_pull(project.owner, project.repo,
                                      base=project.default_branch, head=branch,
                                      title=title, body=body)
    return pull["number"], pull.get("html_url")


# --- attempt bookkeeping -------------------------------------------------------


def _tests_facts(run: _Run) -> dict:
    if run.tests is None:
        return {}
    return {"tests_total": run.tests[0], "tests_failed": run.tests[1],
            "tests_errors": run.tests[2], "tests_skipped": run.tests[3]}


def _missing_facts(run: _Run) -> dict:
    """The programs the attempt did not find, when it missed any.

    An attempt that missed none keeps the empty list the column's default
    gives it.
    """
    return ({"missing_programs": list(run.missing_programs)}
            if run.missing_programs else {})


def _finish(conn, run: _Run, *, head: str) -> None:
    """Close a passing attempt with the facts the Scheduler holds."""
    queue.finish_attempt(conn, run.attempt_id, outcome="pass", head_sha=head,
                         exit_code=run.exit_code, tokens_in=run.tokens_in,
                         tokens_out=run.tokens_out, turns=run.turns,
                         skills=_skills_fact(run), **_evidence_facts(run),
                         model_usage=run.usage, **_missing_facts(run),
                         **_tests_facts(run))


def _evidence_facts(run: _Run) -> dict:
    """What an accepted attempt adds to its ``evidence`` column.

    The advisory Findings of an implementation attempt are recorded, so the
    queue holds what the Scheduler found and the panel can show it. An attempt
    no rule was run against — a test Worker, a Reporter, a docs Task's Worker —
    keeps the ``NULL`` it always had rather than an empty object that would read
    like a clean scan. The independent reviewer's attempt records whether it
    left a note; the Workers a code Task runs outside the plan, whose attempts
    name no Stage and no Worker, record whose they are.
    """
    if _is_reviewer(run):
        # Whether the reviewer left a note, and the flags the scan raised on
        # it — never the note itself, which is model text for the pull request
        # alone. The panel's list of pull requests to merge reads it.
        return {"evidence": {"review": {"note": _left_a_note(run),
                                        "flags": list(run.review_flags)}}}
    if run.strengthen is not None:
        # The Mutation Worker's attempt: the score it started from and, where
        # it appended tests, the score they leave, the tests and how many
        # mutants they kill and leave. What the cost of this Worker is read by.
        return {"evidence": {STRENGTHEN: _strengthen_fact(run.strengthen)}}
    if run.model is not None:
        # The Model Worker's attempt: whether it changed the model, and planned
        # against built as its gate left it — what the lesson detector and the
        # benchmark's report read.
        return {"evidence": {"model": {"updated": bool(run.model.get("head")),
                                       "planned": run.model.get("planned")}}}
    if run.stage["type"] == DOCS_REFRESH:
        # The docs Worker's attempt: the units it was given and what it
        # refreshed and wrote. What the cost of this Worker is read by.
        return {"evidence": {"docs": {**_docs_fact(run), **(run.refresh or {})}}}
    if not run.scanned:
        # A test attempt that retired existing tests keeps which, with the
        # text each had on the base commit: the queue's record of what this
        # Task did to the tests that were there. An implementation attempt
        # whose Findings scan did not run still keeps its proof run.
        kept = {**({"retired": run.retired} if run.retired else {}),
                **({"proof_run": _proof_fact(run)} if run.proof_run is not None else {})}
        return {"evidence": kept} if kept else {}
    kept = {"findings": _findings_fact(run)}
    if run.regression is not None:
        # What ``regression.reported`` reads.
        kept["regression"] = run.regression
    if run.proof_run is not None:
        kept["proof_run"] = _proof_fact(run)
    return {"evidence": kept}


def _proof_fact(run: _Run) -> dict:
    """The proof run as an attempt's ``evidence`` keeps it: how each retired
    test ended, and the sentences of a refusal — what the next execution's
    test Workers are told, and what a count of these refusals reads."""
    return {"tests": run.proof_run["tests"], "problems": run.proof_run["problems"],
            "told": run.proof_run["told"]}


def _findings_fact(run: _Run) -> list:
    """This attempt's Findings, as ``evidence`` and a report hold them."""
    return [finding.as_dict() for finding in run.findings]


def _findings_of(runs) -> list:
    """Every Finding of a Task execution, in the order its attempts ran.

    The Findings of the whole execution reach both reports: they describe the
    diffs the pull request proposes, so the human reading it sees the one list,
    whichever report they are reading.
    """
    return [finding for run in runs for finding in _findings_fact(run)]


def _record_failure(conn, checkout, run: _Run, correlation, *, outcome: str,
                    facts=None) -> None:
    """Close a refused attempt, then discard everything it left.

    The Failure Report is scanned before this call stores it: the row
    keeps the cleaned text, the flags the scan named are added to the attempt's
    ``evidence``, and a non-empty flag list is emitted with the attempt. The
    outcome written here is the one the gate that refused the attempt chose;
    nothing the scan finds changes it.
    """
    report, flags = _scan_report(run, correlation)
    diff = _diff(checkout, run.start)
    # The change's shape, read before the reset below discards its commit: a
    # compact retry's briefing names it in place of the whole report. Its paths
    # are the Worker's choice, so it is scanned like the report it stands for.
    run.diff_stat, stat_flags = textscan.scan(_diff_stat(checkout, run.start))
    if stat_flags:
        debuglog.emit("skills", "skills.text_flagged", **correlation,
                      flags=stat_flags)
    kept = {"changes": [f"{status} {path}" for status, path in run.changes],
            "diff": diff[:FACTS_LIMIT]}
    if run.endpoint:
        kept["endpoint"] = run.endpoint
    if flags:
        # An attempt the scan found nothing in keeps the evidence it always had:
        # an empty list would read like a scan that was never run.
        kept["flags"] = flags
    if run.proof_run is not None:
        kept["proof_run"] = _proof_fact(run)
    kept.update(_hint_evidence(run))
    if run.strengthen is not None:
        # A Mutation Worker's attempt that appended nothing is still told
        # apart from every other attempt, with the score it started from.
        kept[STRENGTHEN] = {"before": run.strengthen.get("before")}
    found = getattr(facts, "model_worker", None) if facts is not None else None
    if found and (run.stage or {}).get("type") == MODEL_KIND:
        # A refused Model Worker added nothing: what the Task stated is planned
        # and not built, and its attempt says so like a passing one would.
        kept["model"] = {"updated": False, "planned": found.get("planned")}
    if (run.stage or {}).get("type") == DOCS_REFRESH:
        # A refused docs Worker is still told apart from every other attempt,
        # with the units it was given.
        kept["docs"] = _docs_fact(run)
    if facts is not None:
        # The refused change never reaches the branch, so the package is the
        # only place it survives whole — the row above keeps its first bytes.
        _recorder(facts).entry("scheduler.refused_diff",
                               {"position": run.position, "gate": run.gate,
                                "outcome": outcome},
                               content=diff, name="diff", component=COMPONENT,
                               attempt=run.attempt_id)
        _record_attempt(facts, run, outcome)
    queue.finish_attempt(conn, run.attempt_id, outcome=outcome,
                         reason=f"{run.gate}: {run.detail}",
                         head_sha=checkout.head(), exit_code=run.exit_code,
                         tokens_in=run.tokens_in, tokens_out=run.tokens_out,
                         turns=run.turns, failure_report=report,
                         evidence=kept, skills=_skills_fact(run),
                         model_usage=run.usage, **_missing_facts(run),
                         **_tests_facts(run))
    checkout.reset_to(run.start)


def _scan_report(run: _Run, correlation) -> tuple[str, list]:
    """Scan an attempt's Failure Report before the queue stores it.

    The report is model-authored text — the refused Worker's note and the
    Acceptance Command's output — and the next attempt's briefing reads it back,
    so it is scanned on the way in, not on the way out. The cleaned
    text is kept on the run, where the retry's ``previous`` reads it, and a
    non-empty flag list reaches the event stream with the attempt it belongs to.
    This is a pure transformation of text: it changes no verdict, no
    budget and no Task state, and ``textscan.scan`` cannot raise.
    """
    cleaned, flags = textscan.scan(_failure_text(run))
    run.failure_text = cleaned
    if flags:
        debuglog.emit("skills", "skills.text_flagged", **correlation, flags=flags)
    return cleaned, flags


def _skills_fact(run: _Run) -> list:
    """What this attempt's briefing carried, as ``attempts.skills`` holds it.

    Every attempt records its own versions, passing or refused: the
    row is the record of what the Worker was given, and an attempt that carried
    none says so with an empty list rather than with nothing.
    """
    return [{"skill": name, "version": version} for name, version, _body in run.skills]


#: Why no implementation can change a refusal of the proof run, by what it
#: refused: a retired test that did not fail there was retired without need; a
#: removed test that failed on the base commit was not — the run proved nothing
#: of it — and the frozen test files cannot bring it back.
_NEEDLESS = "mend a test that was retired without need"
_PUT_BACK = "put back a removed test that failed on the base commit"


def _unmendable(proof) -> str:
    """What no implementation can do about the proof run that refused this
    attempt, in the words of what it refused: one of the two, or both. A run
    with no record of its tests says what it always said."""
    proof = proof or {}
    needless, removed = matrix.proof_refused(proof.get("tests"),
                                             repairs=bool(proof.get("repairs")))
    if not removed:
        return _NEEDLESS
    return f"{_NEEDLESS} or {_PUT_BACK}" if needless else _PUT_BACK


def _budget_status(run: _Run) -> str:
    """The statement the Failure Report's ``Attempt`` line carries.

    Which budget ran out, how many attempts of each kind were made, and which
    attempt this was; ``""`` while no budget has run out, so an attempt that
    simply failed says nothing about a budget. The same string reaches the
    attempt row and the pull request body. The counts are the position's own
    attempt series and the budget comes from ``EngineSettings``.
    """
    if not run.budget:
        return str(run.attempt_no)
    if run.gate == matrix.PROOF_GATE and run.final:
        return (f"{run.attempt_no} — no further attempt was made: the test files"
                f" are frozen, and no implementation can {_unmendable(run.proof_run)}")
    counts = run.counts or {}
    if run.budget == "tokens":
        return (f"{run.attempt_no} — the project's token ceiling was reached"
                f" ({counts.get('tokens', 0)} tokens spent, ceiling"
                f" {counts.get('ceiling', 0)})")
    budget = "model" if run.budget == "model" else "infrastructure"
    return (f"{run.attempt_no} — the {budget} budget ran out (attempts: model "
            f"{counts.get('model', 0)}, infra {counts.get('infra', 0)})")


def _failure_text(run: _Run) -> str:
    """The attempt's Failure Report, rendered from the Scheduler's facts.

    This is the report *before* the scan: what the queue stores and what the
    next attempt's briefing reads is ``_scan_report``'s cleaned form of it,
    and this function renders the text that scan is applied to.
    """
    lines = [f"gate: {run.gate}", f"detail: {run.detail}",
             *reports.same_failure_lines(run.failing_alike),
             *_endpoint_lines(run),
             f"stage: {run.stage['type']}", f"worker: {run.worker['ordinal']}",
             f"attempt: {_budget_status(run)}", f"note: {run.note or '(none)'}",
             f"output:\n{run.output[-OUTPUT_LIMIT:]}"]
    return "\n".join(lines)


def _attempt_counts(conn, task_id, epoch, worker_id) -> dict:
    """How many attempts of each kind this position made, as the queue holds it.

    The attempt row has no ``kind`` column: the kind is its ``outcome``
    (``pass``, ``fail``, ``infra_error``), and ``attempt_no`` counts every
    attempt of one position. ``total`` is every attempt of the
    position, so a Worker that passed on its fourth try reads as four attempts
    in the Success Report, not as one.
    """
    counts = {"model": 0, "infra": 0, "pass": 0, "total": 0}
    for row in queue.attempts_for(conn, task_id, epoch, worker_id):
        counts["total"] += 1
        outcome = row.get("outcome")
        if outcome == "fail":
            counts["model"] += 1
        elif outcome == "infra_error":
            counts["infra"] += 1
        elif outcome == "pass":
            counts["pass"] += 1
    return counts


# --- the reports ---------------------------------------------------------------


def _worker_row(run: _Run, attempts: int) -> dict:
    tests = "—" if run.tests is None else reports.tests_cell(*run.tests[:3])
    return {"stage": f"{run.stage['ordinal']} {run.stage['type']}",
            "worker": f"{run.worker['ordinal']} of {len(run.stage['workers'])}",
            "profile": run.profile["name"], "attempts": attempts, "tests": tests,
            "tokens_in": run.tokens_in, "tokens_out": run.tokens_out,
            "duration": run.duration}


def _reporter_note(facts: _Facts) -> str:
    for run in reversed(facts.runs):
        if run.stage["type"] == "report":
            return run.note
    return ""


def _authors(runs) -> dict | None:
    """Which model wrote the tests and which the implementation, or None.

    Read from the attempts that passed, each by the model id its row records:
    the test Stage's Workers and the cross-check when it appended tests on one
    side, the implementation Stage's Workers — the round after the cross-check
    included — on the other. A refused attempt left nothing on the branch, so
    an endpoint switched between attempts names the model of the one that
    passed. A Task with no test Stage, or none that reached its
    implementation, has no such fact. The Success Report carries ``line``; the
    Evidence Package's manifest holds the whole.
    """
    def entry(run):
        return {"attempt": run.attempt_id, "position": run.position,
                "model": run.model_id}

    tests = [entry(run) for run in runs if run.stage["type"] == "test"
             or (run.stage["type"] == CROSSCHECK and run.changes)]
    built = [entry(run) for run in runs if run.stage["type"] == "implementation"]
    if not tests or not built:
        return None
    test_models = [item["model"] for item in tests]
    built_models = [item["model"] for item in built]
    return {"tests": tests, "implementation": built,
            "same": reports.same_model(test_models, built_models),
            "line": reports.authors_line(test_models, built_models)}


def _success_facts(facts: _Facts) -> dict:
    epoch = facts.correlation["epoch"]
    return {"task_id": facts.task["id"], "task_title": facts.task["title"],
            "acceptance": facts.plan["acceptance"],
            # Which model wrote the tests and which the implementation
            "authors": _authors(facts.runs),
            # A Worker outside the plan — the Mutation Worker — has no
            # position to count attempts of: it is run once.
            "workers": [_worker_row(run, 1 if run.worker.get("id") is None
                                    else _attempt_counts(
                facts.connection, facts.task["id"], epoch,
                run.worker["id"])["total"]) for run in facts.runs],
            # the frozen files with their hashes, from the queue
            "frozen": _frozen(facts), "note": _reporter_note(facts),
            # Every Finding of this execution, advisory only
            "findings": _findings_of(facts.runs),
            # The reviewer's own note, the line that says it failed, or ""
            # for its `(none)`
            "review": _review_note(facts)}


def _failure_facts(facts: _Facts, run: _Run) -> dict:
    tests = run.tests or (None, None, None, None)
    # A size refusal recorded its own facts: the cap, the count and the
    # first ten changed paths. The Failure Report is rendered from them, so the
    # draft pull request states the cap the attempt exceeded and the files the
    # Scheduler saw when it refused — the requeue-or-cancel question itself.
    size = run.gate_facts if run.gate == "size" else {}
    paths = size.get("paths")
    return {"task_id": facts.task["id"], "task_title": facts.task["title"],
            "stage": run.stage["ordinal"], "stage_type": run.stage["type"],
            "worker": run.worker["ordinal"],
            "worker_count": len(run.stage["workers"]),
            "profile": run.profile["name"], "attempt": _budget_status(run),
            "attempt_no": run.attempt_no,
            "gate": run.gate, "detail": run.detail, "exit_code": run.exit_code,
            "endpoint": "\n".join(_endpoint_lines(run)),
            "tests_total": tests[0], "tests_failed": tests[1],
            "tests_errors": tests[2], "duration": run.duration,
            "acceptance": facts.plan["acceptance"], "output": run.output,
            "changes": run.changes if paths is None else paths,
            "limit": size.get("limit"), "changed": size.get("changed"),
            # The Task's tests that fail the same way with and without the
            # implementation, from the Scheduler's own reports.
            "failing_alike": run.failing_alike,
            # the frozen files with their hashes, from the queue
            "frozen": _frozen(facts), "note": run.note,
            # The Findings of the attempts that reached the branch, and of
            # this refused one — which is none — advisory only
            "findings": _findings_of([*facts.runs, run]),
            # The reviewer's own note, the line that says it failed, or ""
            # for its `(none)`
            "review": _review_note(facts)}


# --- small helpers -------------------------------------------------------------


def _protected(project) -> list:
    """The project's protected paths, through the one definition."""
    return projects.protected_paths(
        {"protected_paths": list(getattr(project, "protected_paths", ()) or ())})


def _labels(facts: _Facts, role: str) -> dict:
    """Every Sandbox carries the Task execution it belongs to."""
    return {"tomsquad.role": role, "tomsquad.db": facts.database,
            "tomsquad.task": str(facts.task["id"]),
            "tomsquad.epoch": str(facts.correlation["epoch"])}


def _label(run: _Run) -> str:
    return f"{run.stage['type']} {run.worker['ordinal']}"


def _summarise(run) -> tuple:
    summary = run.junit
    tests = None if summary is None else (summary.tests, summary.failures,
                                          summary.errors, summary.skipped)
    return run.exit_code, tests, run.output


def _tests_detail(tests) -> str:
    if tests is None:
        return "no report"
    return f"{tests[0]} tests, {tests[1]} failed, {tests[2]} errors"


def _read_note(tree) -> tuple[str, list]:
    """``(note, flags)``: the Worker's note, scanned before anything keeps it.

    The note is the one piece of free text a model contributes, and two of them
    re-enter a later prompt — the Reporter's as the Success Report's section and
    the reviewer's as the reviewer section — so ``textscan.scan`` runs
    here, on the way in. What comes back has lost its
    invisible characters and nothing else; ``flags`` names the payloads the scan
    found, in its fixed order, and is a report rather than a decision. A note
    with no file is ``("", [])``.
    """
    path = Path(tree) / ".tomsquad" / "note.md"
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")[:NOTE_LIMIT]
    except OSError:
        return "", []
    return textscan.scan(raw)


class _tree:
    """A clean export of one commit, tracked files only, removed afterwards."""

    def __init__(self, checkout, ref: str):
        self.checkout = checkout
        self.ref = ref
        self.directory = None

    def __enter__(self) -> Path:
        self.directory = tempfile.TemporaryDirectory(prefix="tsq-tree-")
        path = Path(self.directory.name)
        self.checkout.export_tree(path, self.ref)
        return path

    def __exit__(self, *exc) -> None:
        self.directory.cleanup()


def _diff(checkout, base: str) -> str:
    """The attempt's diff, in the Scheduler's own checkout.

    It runs through the Checkout's own runner so the hooks and fsmonitor
    discipline and the credential handling stay in the one place that defines
    them. This is the Scheduler's checkout; no Worker ever sees it.
    """
    return checkout._run("diff", base, check=False).stdout.decode("utf-8", "replace")


def _diff_stat(checkout, base: str) -> str:
    """The shape of the Task's change — what the Reporter is given, not the text."""
    return checkout._run("diff", "--stat", base,
                         check=False).stdout.decode("utf-8", "replace")


#: What the report Stage is told about a test Stage that passed with errors.
#: The test gate wants a red run, and a test that imports code the
#: implementation Stage has not written yet cannot even be collected: that is
#: an error, and it is the expected one. Reporters kept flagging it.
RED_ERRORS_NOTE = (
    "Note: the test Stage passed with errors. That is the expected red run — "
    "its tests import code the implementation Stage had not written yet, so "
    "they could not be collected. It is not an anomaly and needs no remark.")


def _write_facts(tree: Path, facts: _Facts, checkout, *,
                 diff_text: bool = False) -> None:
    """`.tomsquad/facts.md` — the report Stage's facts, from the Scheduler alone.

    The Task's diff against its base and the attempt table, capped. The exchange
    directory is never imported, so this is never committed.

    The reviewer is given the change in full, because reading the diff is
    its whole job. The Reporter keeps the shape it always had — the
    diff's own stat — so a Task with no reviewer writes byte for byte the same
    file this function has always written.
    """
    task = facts.task
    change = (_diff(checkout, facts.base) if diff_text
              else _diff_stat(checkout, facts.base))
    lines = [f"# Task {task['id']} — {task['title']}", "",
             f"Acceptance command: {facts.plan['acceptance']}", "",
             "## Diff against the base", "", "```",
             change.rstrip() or "(no changes)", "```", "",
             "## Attempts", "",
             "| Stage | Worker | Attempt | Outcome | Reason | Tests | In | Out |",
             "|---|---|---|---|---|---|---|---|"]
    for row in _attempt_rows(facts):
        lines.append(
            "| {stage_no} {stage} | {worker} | {attempt_no} | {outcome} | {reason} |"
            " {tests} | {tokens_in} | {tokens_out} |".format(
                tests=reports.tests_cell(row["tests_total"], row["tests_failed"],
                                         row["tests_errors"]),
                reason=row["reason"] or "—",
                **{key: (row[key] if row[key] is not None else "—")
                   for key in ("stage_no", "stage", "worker", "attempt_no",
                               "outcome", "tokens_in", "tokens_out")}))
    if any(row["stage"] == "test" and row["outcome"] == "pass"
           and (row["tests_errors"] or 0) > 0 for row in _attempt_rows(facts)):
        lines.extend(["", RED_ERRORS_NOTE])
    directory = tree / ".tomsquad"
    directory.mkdir(parents=True, exist_ok=True)
    text = ("\n".join(lines) + "\n")[:FACTS_LIMIT]
    (directory / "facts.md").write_text(text, encoding="utf-8")


def _attempt_rows(facts: _Facts) -> list:
    """The attempt table for this Task execution, as the queue holds it."""
    rows = facts.connection.execute(
        "SELECT s.ordinal, s.type, w.ordinal, a.attempt_no, a.outcome, a.reason,"
        " a.tests_total, a.tests_failed, a.tests_errors, a.tokens_in, a.tokens_out"
        " FROM attempts a LEFT JOIN task_stages s ON s.id = a.stage_id"
        " LEFT JOIN task_workers w ON w.id = a.worker_id"
        # A Worker position's attempts: the holdout Worker has no position,
        # and what it found is not the Reporter's to read.
        " WHERE a.task_id = %s AND a.epoch = %s AND a.stage_id IS NOT NULL"
        " ORDER BY a.id",
        (facts.task["id"], facts.correlation["epoch"])).fetchall()
    names = ("stage_no", "stage", "worker", "attempt_no", "outcome", "reason",
             "tests_total", "tests_failed", "tests_errors", "tokens_in",
             "tokens_out")
    return [dict(zip(names, row)) for row in rows]
