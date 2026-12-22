# Proofs — what "green" has to mean

A Task's pull request says *the specification is met*. The gates are what
makes that sentence worth reading, and this document is the list of what they
ask for beyond "the tests failed, then passed". Each proof is a setting of the
project (`settings:` in the project file, or the panel's project settings);
what each one found is in the Task's Evidence Package
([`docs/EVIDENCE.md`](EVIDENCE.md)) and in its pull request.

A proof is `required` (a problem refuses the attempt, like any gate),
`advisory` (the same sentence is recorded and shown, and refuses nothing) or
`off`.

## The specification — a draft, approved, then frozen

What a Task is held to is its **specification**: the title, the body (the goal
and the acceptance criteria with their ids), the kind and the type, the
Acceptance Command, the skills and every Stage's Workers with their paths.

1. **Draft.** The Planner or a person writes it; a parked Task may be changed.
2. **Approved.** The owner approves it — *Approve* on the board, or `agentctl
   approve <task>`. The approval stores the specification whole and its sha256
   as one numbered **version** (`task_specs`, insert-only). What is approved is
   the text the owner was shown: the approval names its hash, and a
   specification that moved in between is refused.
3. **Frozen.** Only the version in force is released, and only while it is still
   exactly the specification the queue holds. A Task that left `parked` cannot
   be changed at all.

A change after the approval makes the Task a draft again; approving it is the
next version, and the earlier ones stay on record. *Revise* (`agentctl revise
<task>`) brings a queued, failed or needs-rebase Task back to `parked` as a
draft — to be changed, approved as the next version and released again. A Task
that is claimed or building is not revised: its attempts run against the
version they started with, and every attempt row and every Evidence Package
names that version.

**The Planner's questions.** A question the Planner asked in the session that
filed the Task (`ask_user_question`) and that nobody answered refuses the
approval, in the queue's own words, until it is answered. An archived session
is closed, and so are its questions.

`verify` confirms the approval: the package stores the specification and the
approval it ran under, and a package whose approval is missing or is of another
text is refuted (`approval`).

## Task types — what each must prove

A Task's `type` is part of its specification and decides its plan.

| Type | Plan | Must prove |
|---|---|---|
| `feature` (default) | test, implementation, report | everything below this section: new tests red — at an assertion or by a crash — then green. It may add tests to a file that exists; every existing test stays as it is |
| `change` | test, implementation, report | what a `feature` proves. It replaces a rule, so it is the one type that may retire an existing test — change it or remove it; a changed test must be red, then green, like a new one, and every retired test must fail, unchanged, on the new implementation (the proof run, below) |
| `refactor` | implementation, report | no test file changes; the whole suite is green before and after; the public interface of the changed files stays the same; the mutation score does not fall |
| `protected` | implementation, report — with a test Stage first when it names `test_paths` | the owner allowed exactly the Protected Paths it names; the whole suite is green before and after; the pull request shows their diff on its own |

**The whole suite.** `gates.suite.command`, or the Task's own Acceptance
Command when the project names none — so a refactor's `acceptance` runs the
whole existing suite. It is run on the base commit **before any model is
asked**: a suite that is red there ends the Task at once, with no request made.
Afterwards every test of that run must still be there and end as well as it
did (the gate `suite`). A Task of these types that changes no file is refused
too (the gate `change`, which has nothing to do with the type of that name): no
new test forces it to do anything.

**A Task that replaces a rule is of type `change`.** A rule the owner replaces
makes existing tests wrong, and the test Stage is where they are put right. But
a request can also contradict an existing test by accident, and then the right
end is a Task that is not green and names the test. The two look alike in the
tests; what tells them apart is the owner's word, and the type is where it is
given: it is part of the Specification the owner approves, and the panel says in
words, at the Approval, that a `change` Task may change or remove existing
tests. In a Task of any other type the test gate refuses an existing test that
was changed or removed, by name, before any implementation runs, and the
refusal says which type a Task that replaces a rule is filed with. The type is
not guessed from the request, and it is not changed after the release.

**The owner's word is quoted, and checked when the Task is filed.** A `change`
Task's goal carries a section `## Rule it replaces` with three lines: the rule
as it is, the rule as it shall be, and where the owner said so, in a quotation
of the owner's own words. A filing call from a Planner session — `create_task`,
`create_plan`, `update_parked_task`, and `preview_task` with them — checks the
quotation, with no model, against what the owner said or wrote
(`agentctl/owner_words.py`): the owner's messages and answers in that session,
not the message the system writes for a re-plan and not the Planner's own
questions, also where an answer repeats any question asked before it, as the
panel does before the owner's choice, and a file only the owner changes that
the session read with `read_file` — a path of the project's own Protected
Paths, and never the Architecture Model, which the Model Worker adds to, nor
the Decision Record, whose entries the Planner proposes. A quotation stands
between quotation marks of any style, also where a list item's line wraps
inside it, or in a Markdown block quote; what stands between backticks is a
name or code. Word for word means the same words in the same order: quotation
marks, line breaks and other white space, Markdown emphasis, the `>` marks of a
block quote, dashes and case do not count, but a number or a mark that begins
any other line of the owner's text does, a list item's too, and a refusal says
so when a quotation leaves one out. A quotation is looked for whole first; only
when it is not found does an omission mark cut it into parts, which must stand
in one message, answer or file in their order, and only then is a block quote
judged by the quotations it holds. A quotation of nothing but omission marks,
such as „[…]“, quotes no word of the owner and is never found. A quotation of
fewer than three words —
counted as a person counts them, so a path or a date is one word — counts only
when it is a whole message or answer of the owner, such as a bare "Ja". Every
quotation of the section must be found, and the section must hold one; if not,
the filing is refused with what was not found, where it was looked for and what
the Planner can do — quote the owner, ask the owner, or file the Task as the
type it is. A Task that replaces a failed Task of another type is a `change`
only when a message or an answer of the owner stands in the session after the
re-plan: the re-plan's message is the system's, and only the owner says that a
rule is replaced. A call through the board's MCP door has no session and so no
owner's words: it is held to the three lines alone, and its answer warns that
the quotation was not checked. An update checks what it changes: a section it
rewrites, a type it makes `change`, a `replaces` it names.

**A refactor changes no test file** (`tests`): no changed path matches
`gates.refactor.tests`, and none of its `impl_paths` may either.

**The public interface** (`interface`). The procedure: every changed Python
file is read with `ast` on the base commit and on the commit under judgment —
nothing is imported, nothing runs — and the two readings are compared
(`agentctl/interface.py`). What counts: the public names (`__all__` when it is a
literal, otherwise every top-level name without a leading underscore); of a
function its parameters — names, order, kind, which have a default and the
default's text — and whether it is `async`; of a class its bases, its public
methods and class-level names. What does not: annotations, docstrings, bodies,
private names, a constant's value. A name that is gone or reads differently
refuses the attempt; a new public name is reported. A file that moved is a file
that is gone and one that is new. Another language brings its own listing:
`gates.interface.command` prints one line per public symbol, and the lines are
compared. Because it only reads git, `verify` makes the comparison again.

**The mutation score does not fall** (`mutation`). The files the refactor
changed are mutated as they were on the base commit and as they are now, under
the bounds of `proof.mutation.*`, and the second score may not be lower. A side
with no mutant to run cannot be compared, and is said so. Both runs sample at
most `proof.mutation.max_mutants` mutants, so on a large file the comparison is
of two samples.

**A protected Task.** Its `impl_paths` name at least one Protected Path, and its
approval must say those paths back — a checkbox of its own in the panel,
`--allow-protected` on the command line. The `protected` gate lets exactly
those through for this Task and refuses every other protected file as it
always did. The pull request carries a section *Protected paths changed* with
that diff alone, and `verify` checks the changed protected files against the
**approval** — never against what the execution said it was allowed.

| Setting | Default | |
|---|---|---|
| `gates.suite.command` | empty (the Acceptance Command) | the project's whole suite, writing JUnit to `$TOMSQUAD_JUNIT` |
| `gates.refactor.tests` | `tests/`, `test_*.py`, `*_test.py`, `*.test.*`, `*.spec.*`, `conftest.py` | the regular expression a test file's path matches |
| `gates.interface.mode` | `required` | `advisory`, `off` |
| `gates.interface.command` | empty (the Python reading) | a command printing one line per public symbol |
| `proof.refactor.mutation` | `required` | `advisory` reports both scores; `off` does not measure |

The merge queue renews these proofs too: the suite on today's default branch
and on the replayed branch, the interface between the two replayed commits,
the protected paths against the approval. The mutation comparison is not made
again.

## The whole suite against the base commit — `gates.regression.mode`

A Task runs its own Acceptance Command and nothing else, so a change that
breaks a test the Task never named is green. In the bmd comparison of
2026-12-13 Task 110 (malformed XML is refused) broke two tests of Task 109
(`tests/test_waehrung.py`, the `4p3` cases), reached `reviewing`, and the
default branch stayed red until the Planner ran the whole folder by hand a
wave later (1122 tests, 2 failures).

The whole suite is the project's **Acceptance convention without its
selector** — the `{selector}` of `acceptance.command` left empty, the command
every Task's own Acceptance Command is cut from, narrowed to nothing. A
project that declares no convention has no suite: the pull request says
*not run*, and nothing is refused.

- On the **base commit** it runs once per execution, in a fresh Sandbox from
  the Task's image, with the project's limits and `limits.acceptance_timeout`
  — after the first green implementation, never before a model is asked.
- On every **green implementation** — the implementation gate, last Worker of
  the Stage, after green and its repetitions and before the measurements — it
  runs once more on the commit under judgment, also in a fresh Sandbox. The
  round after a cross-check is judged again.
- When the suite *is* the Task's Acceptance Command, the gate's own base and
  green runs are read and nothing more is run.

What it costs is one run of the suite per green implementation attempt and
one per execution on the base commit. The bmd suite of that run (1122 tests)
took 3.96 s inside the Sandbox and 7.4 s from request to answer; a suite of
minutes adds minutes to every implementation gate.

A test that **passed** on the base commit and does not pass now — it fails,
errors, is skipped or is gone — is a **regression**. A test that was already
red on the base commit is not one; a test the Task added is its own Acceptance
Command's business.

| `gates.regression.mode` | |
|---|---|
| `advisory` (default) | the regressions are named in the pull request (*Whole suite against the base commit*, and counted in its first line, *Read this first*), in the Evidence Package (`tests.regression`, with both reports) and in `verify` (`regression`); the attempt passes |
| `required` | the implementation attempt is refused by the gate `regression`, with the names; the next attempt is told them |
| `off` | the suite is not run; the execution is the one it was before |

Advisory is the default because a suite can be red for reasons that are not
the Task's (a test that reads the clock, a host it cannot reach): the human
reads the names before merging.
`required` is for a project whose suite is known to be stable.

The merge queue does not run the suite again: the regression a proof
reported stays reported for that execution.

## The red/green matrix — `gates.matrix.*`

The red and green verdicts count: at least one failure, then none. The matrix
names. It is one row per test:

| | |
|---|---|
| `kind` | `new` when the base commit's run did not have the test; `retired` when it did and the Task changed it or removed it; else `existing` |
| `base` | how it ended on the base commit |
| `red` | how it ended in the red run: `assertion`, `crashed` (any other failure or error), `passed`, `skipped`, `missing` |
| `stubbed` | the same for the stubbed red run, when one was made |
| `green` | how it ended in the green run |

and it is read by four rules:

1. **A new test, and a retired test in its new form, must be red.** It is red when the plain red run
   or the stubbed one collected it and it ended there in a failure or an
   error. The matrix keeps the kind: `assertion` when the failure's message
   matches the assertion pattern (`gates.matrix.assertion`), else `crashed`;
   a test that crashed in the plain run and fails an assertion under the stub
   is `assertion`. Still refused, each in its own sentence: a test that passed
   before the implementation exists; one that passes in the stubbed run,
   whatever the plain run said — it asserts nothing the implementation has to
   provide; one that was skipped; and a file no run collected, one that still
   does not import under the stub.
2. **A new test, and a retired test in its new form, must be green** after the
   implementation — and a test is changed in the test Stage only: one whose
   definition moved after its red run was never red as it now stands, and is
   refused.
3. **An existing test must be green after the implementation** — and before
   it, unless it failed on the base commit already: kept as it was, such a
   test is repaired when it passes after (below, *A test that was red before
   the Task*). It needs no red: it is not this Task's.
4. **Only a Task of type `change` retires a test.** In every other Task an
   existing test that was changed, or that the red run no longer holds — in
   the plain run or the stubbed one — is refused at the test gate by name,
   in a sentence that ends: *an existing test stays as it is in this Task; a
   Task that replaces a rule is filed with `type: "change"`*. No list in a
   Specification permits it.

**Why a crash is red.** In the benchmark runs read on 2026-12-16, 12 of the
46 test attempts the matrix refused were tests that crashed instead of failing an
assertion, and about ten of them were ordinary tests: the stub used as a value
before the assertion (`AttributeError: __name__`), existing code without the
new parameter yet (`Journal.balance() got an unexpected keyword argument
'currency'`), a file the implementation was to write. The briefing answered
with advice to catch the error and call `pytest.fail`, which the blind review
of 2026-12-09 marked down. Whether a crash comes from the code under test or
from the test itself cannot be decided — a wrong argument raises at the test's
own line — so it is not asked. The price is that a broken test now passes the
test gate and is found at the green gate: where a test of the Task ends the
green run with the very text it failed with in its red run, the Failure Report
says in one sentence that it fails the same way with and without the
implementation and may itself be wrong. That sentence changes no verdict.

A package sealed before a crash was red holds `error` where `crashed` stands
now, and no word of its rule; `verify` rebuilds and reads its matrix by the
rule it was judged by. A package sealed since says so (`crash_is_red`), and is
read by the rule it names.

**A test that was red before the Task.** An owner's commit can turn existing
tests red before any Task begins. In the benchmark runs of 2026-12-20 the
commit that started a Wave replaced the examples a data-driven test of the
Wave before reads, and the matrix refused every attempt of the Task that was
to build the new rule, because that test "was not green before the Task" —
whatever the Task was about. So an existing test that failed on the base
commit needs no green before the Task. It is **repaired** when it keeps its
text, still fails in the red run — what repairs it is the implementation, and
one the test Stage made pass is refused at the test gate — and passes after
the implementation. The red run that reads it is the plain one, the test
commit as the test Stage left it: the stubbed run is made for the Task's new
tests and stubs every name the implementation has yet to write, which an
owner's test may ask for, so it reads such a test only where the plain run
could not collect its file; one that passed or was skipped there is refused
with what the test Worker can do: keep the file collectable without the
implementation, so that the plain red run reads it, and put a new test that
imports what does not exist yet — the test briefing asks for such imports at
the top of the file — into a file of its own. The matrix accepts a repaired
test in every Task it
reads: the Evidence Package lists the repaired tests (`tests.repaired`), and
the pull request names them at its top. A Task of type `refactor` or
`protected` is still refused by the gate `suite`, which asks for a whole suite
that was green on the base commit (*The whole suite*, above): a test that
failed there ends such a Task, as it did before. Where the matrix only
reports, a test that ends green without holding to all of this is not listed:
the matrix's findings report it.

One that still fails after the implementation is refused at the green gate,
and the refusal says which tests failed on the base commit already and how to
get past them: such a test must pass after the implementation; where it
cannot, its file is left out of the Acceptance Command. Some cannot: a test
that pins one of the owner's files by its hash fails for good once the owner
changes the file, and no implementation mends that. The way out stands in the
refused attempt's reason before the names of the tests, so the Failure Report,
the draft pull request and the message a re-plan hands the Planner — which
quotes each reason bounded — carry it: ``green: exit code 1; 1 test that
failed on the base commit still fails: it must pass after the implementation,
or its file is left out of the Acceptance Command — `tests/test_readme.py`
(`test_k6_vertrag_unveraendert`)``. One the green run skipped or lost is
refused by the matrix in the same words.

Such a test is **never removed where the matrix is read** — while the
project's matrix is not `off`, and in a Task of type `change` always: the test
gate refuses it by name, and the proof run, which proves nothing of a test
that failed before — it fails there whatever the Task changed — refuses it too
where the matrix only reports. A Task of another type in a project whose
matrix is `off` reads no matrix and makes no proof run, as before. Both
refusals say what to do and the way out before the test's name: `a test that failed on the base commit is never removed: it must
pass after the implementation, or its file is left out of the Acceptance
Command — <test> is not in the red run`. A `feature` that removed such a test
gets no hint that it may belong to type `change`: that type may not remove it
either. A file the base run could not collect is no such test: its one
pseudo-test there, `::<module>`, is no test, the proof run reads it as none,
and so does the test gate — a Task of type `change` may remove or rename such
a file, and a `feature` that does is refused as before, with the hint. A Task
of type `change` may change a test that failed on the base commit: its new form must
fail before the implementation and pass after it, as every changed test, and
the pull request names it at its top beside the repaired ones.

A package sealed before this rule names no repaired tests: every existing test
had to be green before the Task then, and a Task of type `change` could remove
one that was not, on the proof run alone. `verify` and the merge queue read
such a package by the rule before, and the merge queue's renewed package says
the same rule. A package sealed since lists `tests.repaired`, be it empty, and
its proof run says `repairs`; `verify` refutes a package whose proof run says
`repairs` while its test results do not name their repaired tests, or the
other way round. A package that retired no test holds no proof run, and its
`tests.repaired` alone names the rule.

**What a refusal says, and how the stubbed run names a test.** A file no run
could collect is quoted by the last line of the exception its report ends in
(`AttributeError: __file__`),
not by the report's one-word `message`, so the next attempt of the test Worker
reads the reason it can fix. In the stubbed red run every stand-in carries the
name it was asked for (`__name__`, `__qualname__`, `__module__`), a name a
Worker's path names as its own file is a module, and a stubbed module has a
`__file__` where the implementation will write it; so a test parametrized over
missing functions gets the green run's ids. Where the ids still differ — a
parameter that is a value the implementation computes, `add(1, 2)` named
`total0` under the stub and `3` when green — the refusal says so in one
sentence, *the same tests under other names*, and asks for fixed ids. A test
that only checks that something exists passes on the stub and is refused as
passing on an implementation that does nothing; the test briefing says so.

**The tests that were there.** A Task may extend a test file that exists, and
a Task of type `change` may retire the tests in it that ask for the rule it
replaces. Whether a test of the base run is still the same test is read from
its definition, not its name: both commits' Python test files are read with
`ast` — nothing is imported — and a test is *changed* when its own text, its
class's, or a module-level name it uses (followed through the names that one
uses, fixtures it takes by name, an autouse fixture, `pytestmark`) reads
differently. One more name in an existing `from … import` line changes no test
that does not use it. A test under a new name whose text is an existing test's
is refused in one sentence, `<new> is <old> renamed — an existing test keeps
its name`. In another language a test that kept its name is the test it was.

**A parametrized test is read case by case.** One function with a list of
parameters is as many tests as the list has entries, and a rule the owner
replaces usually changes one of them. A case is the existing test it was when
the function around the list reads as it did and its own entry does; the case
whose entry was edited is retired, and where its id changes with the entry —
`test_zinsen[1000-360-50]` becomes `test_zinsen[1000-360-60]` — the old id is a
retired test that is gone and the new id a new test that must be red. In the
benchmark run of 2026-12-14 one edited expected value made every case of the
function a changed test, the edited case was gone under its old name, and the
only way through the gate lost the cases nobody had touched. Which entry a
report's case is, is pytest's naming; the matrix computes the ids from the
text and believes them only where the base run and a red run show exactly
those ids.

Read case by case:

- one `parametrize` decorator on the function, its entries written out in the
  decorator;
- the same with the entries in a list the file binds once at module level
  (`CASES = [...]`, `parametrize("a, b", CASES)`), written out there and read
  by nothing but `parametrize`. Two tests that share the list are each read by
  their own cases.

An entry may be a tuple, a `pytest.param(…)`, a constant, a name the file
binds, a call; an id comes from the entry's constants, from `ids=[…]` or
`id=…` given as constants, or — for a value that has none, like
`Decimal("1")` — from the argument's name and the entry's place in the list.

Not read case by case — the function stays one definition, and an edit to its
list changes every case:

- more than one `parametrize` on the function, a class's or `pytestmark`'s
  parameters, a parametrized fixture;
- a list that is built (a call, a comprehension, `+`), bound more than once,
  extended or changed after it was written, imported, or mentioned anywhere in
  the file besides `parametrize` — a function that reads it could change it;
- ids that are made rather than written (`ids=str`, a name), an entry behind a
  name where the list has several arguments, two entries with one id;
- cases the runs name otherwise than the text does: an enum member, a hook.

What a Task can do with such a test. A `feature` leaves the test and its list
as they were and puts a new case into a test of its own; the refusal says so.
A `change` Task cannot retire one case of it: edited, every case counts as
changed and the untouched ones are not red; left as it was, the case the new
rule contradicts stays an existing test and fails after the implementation;
replaced by a new test, the untouched cases are retired tests that still pass.
The refusal says that the gate cannot tell the cases apart, why, and that the
owner has to give the test a shape that is read case by case, in a commit of
his own. Where it was the test Worker that made the list unreadable, the
refusal asks for the list as it was written.

A case named by its place moves when an entry before it is taken out or put
in: the entry that reads as it did then runs under another id. Read by name
that is a changed or a new test that is not red, and it is refused — with a
sentence that says which case now runs what, and how the list has to be left:
every entry at its place, a new or changed entry in the place of the one it
replaces, further ones at the end. An entry that is not the last cannot be
taken out of such a list without another in its place; the matrix does not
follow an entry to its new id, because one name would then stand for a
retired test and an existing one at once.

**A test changed through a helper stays a changed test.** A test whose own
text is untouched reads differently when a helper, a fixture, an autouse
fixture, a constant, `pytestmark` or a bare statement at the top of its file
does, and one edit there — a wider tolerance — would otherwise weaken every
test behind it unseen. So the rule stays, and the refusal says what caused it,
in one sentence per helper instead of one per test: `` `_buchung` was changed,
and 10 existing tests use it (`test_a`, `test_b`, `test_c` and 7 more) — leave
it as it was and add a new helper beside it``. The helper named is the one
whose text differs, not one that merely uses it; where the Task added it — an
autouse fixture, a statement at the top of the file — the sentence says so
and asks for it to be taken out. The test briefing says the
same before the Worker starts: a helper, fixture or constant that existing
tests use is left as it is, and a new test that needs it differently gets its
own. In a `change` Task such a test is a retired test in a new form: it must
be red, and the sentence names the ones that were not.

**What is kept of a retired test.** With the passed test attempt, in the queue
(`attempts.evidence`, key `retired`) and in the Evidence Package
(`tests.retired` of the manifest): each retired case by name, whether it was
changed or removed, and for its definition the file, the text it had on the
base commit, the text it has on the test commit and what changed it. `verify`
reads the changed definitions and the cases again from git (the point `test
changes`), and the retired tests with their texts (the point `retired tests`);
the merge queue reads all of it again on the replayed commits. Where the
matrix is off at a replay no rows are read: the renewed package then lists the
retired tests of the package it renews, with their texts read again, so that it
never says less about what was retired.

**The proof run — a retired test must fail, unchanged, on the new
implementation** (the gate `proof-run`). The test gate cannot tell a test the
new rule contradicts from a test the Worker would rather not see fail: both
are changed or removed, and what is left is red and then green. One more run
tells them apart, and it uses no model. After every implementation gate that
passed — so again in the round that follows a cross-check — the Scheduler
exports the green commit, puts the base commit's version of every test file
the Acceptance Command ran on the base commit over it, runs the Acceptance
Command in a fresh Sandbox and reads the JUnit report. The files are the ones
the base run's report names its tests by, and the files the test Stage changed
or removed that the base commit holds. A file the test Stage added is not the
base commit's and stays as the Task has it — a new `conftest.py` or helper
module among them: a Retired Test that fails only because of such a file counts
as contradicted, and the commit the pull request names shows every file the
test Stage added. Each retired test is then read from that report:

1. **It failed — at an assertion or by a crash.** That is the proof: the test
   as it was is contradicted by the change. The kind is kept as the red run
   keeps it, `assertion` where the message matches `gates.matrix.assertion`,
   else `crashed`.
2. **It passed, or was skipped.** No proof. The change does not contradict the
   test, so it was retired without need, and the Task is refused with its name:
   `<test> still passes unchanged on the new implementation — keep it as it
   was`.
3. **It was not collected** — its file is one pseudo-test, or the test is not
   in the report. No proof yet: the test's file, as it was, may import a name the new
   implementation no longer has. When `gates.matrix.stub` is `python`, the
   proof run is made once more with the stub hook, the way the stubbed red run
   is made, and a retired test that run collects is read by rules 1 and 2 —
   the plain run's reading stands for every test the plain run did collect.
   One that is in neither run is refused in a sentence that quotes the
   collection error. Files and data the retired tests read are not stubbed.

Where a retired test that still passes is a case of a parametrized test the
gate could not read case by case, it was retired with the cases beside it, and
"keep it as it was" is nothing its test Worker can do while it changes one of
them. The refusal then says what the test gate says of that test, in one
sentence for all its cases: that the owner has to give it a shape that is read
case by case, in a commit of his own — or, where the test Worker made the list
unreadable, that the list is to stay written out as it was.

The refusal is a gate of its own and **final for the execution**: the test
files are frozen, no implementation can mend a test that was retired without
need or put back a removed test that failed on the base commit (*What a retired
test's end on the base commit says*, below), and there is no way back to the
test Stage inside one execution. So no further implementation attempt is
made — one implementation is lost, and no more. The Task ends `failed` in its
draft pull request; the Failure Report names every such test, its line
`attempt:` says which of the two the run refused, and the pull request's
section for the tests that were there shows how each
retired test ended, with the gate's sentences, one per test, however many. The
owner requeues, which is a human action as always, and the test Workers of the
next execution read those sentences under *The execution before this one*, in
the full and the compact briefing — and of every execution after it, also when
one in between ended some other way. The full briefing carries the first
twenty of them and the compact one as many whole sentences as fit its bound;
each then says how many more there are, and that the Failure Report holds
them all.

What a run printed is not among them. The proof run executes the refused
execution's implementation and every file its test Stage added, so a
collection error is a Worker's text. The Failure Report and the draft pull
request, which the owner reads, quote its first line and say whose words they
are — `(the run said: …)`; the sentence a later briefing carries says that the
test was not collected and that what the run said of its file stands in the
Failure Report. Every other sentence is the same in both places: a test's
name, and what the Scheduler found. A proof run that wrote no JUnit report
proves nothing either: the Failure Report then quotes the end of what it
printed. A test that is true under both rules is not a `change` Task's to
remove: left as it was, it stays green.

A test Worker is told all of this before it starts, in every Task that may
retire a test: *the Scheduler runs every test you change or remove once more,
as it was before this Task, against the finished implementation: it must fail
there.*

**The gate has no mode.** Whatever the Scheduler knows to be retired is held
to the proof run, and its refusal is never advisory. What a Task does under
each value of `gates.matrix.mode`:

| `gates.matrix.mode` | a Task of type `change` | a Task of any other type |
|---|---|---|
| `required` | the matrix refuses what it refuses; the retired tests are recorded; the proof run is made, and its refusal is final | a changed or removed existing test is refused at the test gate, so nothing is retired and no proof run is made |
| `advisory` | the matrix's sentences are a report; the retired tests are recorded; the proof run is made, and its refusal is final | the test gate only reports that an existing test was changed or removed, so it is retired all the same: it is recorded, the test Worker is told of the proof run, the proof run is made, and its refusal is final |
| `off` | read as `advisory`: which tests the Task retired is read from the matrix, so the matrix is built and kept, its sentences are a report, and the proof run is made, its refusal final | nothing is read: no matrix, no record of retired tests, no proof run |

**What a retired test's end on the base commit says.** The proof run asks
that a retired test does not pass on the new implementation; a test that was
already failing on the base commit does not pass there whatever the Task
changed. So the run proves nothing of such a test, and does not retire it
alone: one that was removed is refused, however it ended, in the test gate's
words — `a test that failed on the base commit is never removed: it must pass
after the implementation, or its file is left out of the Acceptance Command —
<test> was removed`; the test Worker of the next execution, which reads them,
starts from the default branch, where the test is there — and one
that was changed is held by its new form, red before the implementation and
green after it; where its text as it was passes on the new implementation,
the Task repaired it, and it is asked back as it was like any other. The
record keeps how each retired test ended on the base commit, and the pull
request shows it beside the proof run's end and points out every retired test
that did not pass before the Task. The pseudo-test of a file the base run
could not collect is no test and has nothing to prove.

**What the pull request shows.** A section *Existing tests retired*, apart
from the matrix's table: the commit the test Stage left the tests in; a row
per retired test with how it was retired, how it ended on the base commit and
how it ended in the proof run — a failed assertion or a crash, and whether
that was read from the stubbed run; and per definition the text it had on the
base commit and the text it has now, or that it is removed. The text is the
function's, with its decorators: for one edited case of a parametrized test it
is the function before and after. A test that was changed only through a
helper has the text it had, so the section names the helper instead of showing
the same text twice. The draft pull request of a Task the proof run refused
carries the same section, with the tests that did not fail and the removed
ones that failed on the base commit.

**What is kept, and what `verify` does with it.** The proof run's report, and
the stubbed proof run's where one was made, are stored beside the other JUnit
reports (`junit/attempt-<id>-proof-run.xml`, `…-proof-run-stubbed.xml`), also for an
attempt the gate refused. The manifest holds, under `tests.proof_run`, the commit
the run was made on, the base commit, the files that were put over the export,
the two reports and each retired test with its end on the base commit and in
the proof run; the queue keeps the tests and the gate's sentences with the
attempt (`attempts.evidence`, key `proof_run`). `verify` rebuilds the verdict from
the stored reports (the point `proof-run`), by the rule the proof run names —
one that does not say `repairs` was read when a removed test that failed on
the base commit was proven by failing there — and refutes a package recorded as
green whose retired test did not fail, one that retired tests and holds no
proof run, one of type `change` that holds no matrix to say which tests it
retired, and one whose proof run was not made on the implementation commit;
it reads the files that were put over the export again from git (`proof-run
files`); and it makes both runs again in the recorded image (`proof run`,
`stubbed proof run`). The merge queue makes the proof run again on the
replayed commits, with the tests as they are on today's default branch — for a
Task of type `change`, and for any Task whose package holds a proof run: a
Task built while the matrix read nothing was told of no such run, and is not
refused by it at a replay. Where the project has switched the matrix on since,
the replay reads it and its package holds it, but of retired tests that
package says what the one it renews said: it lists none and holds no proof
run, also where its matrix calls a test retired. `verify` accepts that of the
merge queue's package of a Task that is not of type `change`, and of no other
package; it reads the package that one renews, beside it, holds it to the root
the renewed one names, and accepts only where that package, too, lists no
retired test and holds no proof run.

It costs one more Sandbox run per implementation gate that passed, and a
second one only when the file of a retired test no longer imports.

**No list permits removing a test.** Until a Task had to be of type `change`
to retire a test, any Task could change an existing test that was red first,
and remove one its Specification named in a section `## Tests it may remove`.
In every measured run that section was unused, unreadable, read too narrowly
or read too widely, and it is gone: the Scheduler does not read it, a Task
filed with it is told that it has no effect, and a test that still passes on
the new code is removed by the owner's own commit, not by a Task. What was
recorded then keeps verifying: a package sealed under that rule does not say
`per_case`, and `verify` and the merge queue read it per function and with the
list its stored Specification holds, as it was judged. A package sealed since
says `per_case` and whether its Task may retire a test, which must be what its
stored Specification's type says; its rows call a test the Task changed or
removed `retired` where the rule before said `changed` or `existing`, so
neither kind of package can be read as the other where the rule made a
difference.

**A pure repair of tests is refused when it is filed.** A feature or a change whose
`impl_paths` name a test module its Acceptance Command runs is refused: a test
the implementation changes is never red first, and the implementation would be
judged by a test it wrote. A broken test helper is repaired like code: a new
test of the helper, in a new file under `test_paths`, fails while the helper
is wrong; the helper's file is under `impl_paths`; the Acceptance Command runs
the new file only (Task 118 of the comparison of 2026-12-13 did exactly that,
after Task 116 had failed twice the other way).

**The base run stands in for a file the Task adds.** It is the Acceptance
Command on the base commit, and a Task that adds a test file names it there
before it exists; pytest collects nothing at all when one path it is given is
missing. So each Python file the command names that the base commit does not
hold stands there empty for that run. Without it, Task 116's base report held
no test, every test of the file that was there looked new, and 91 of them were
refused as "passed before the implementation exists".

**Why a stubbed run.** A test written first usually cannot import what it
tests, and the plain red run then reports an import error for every test. Two
ways out were on the table: check each test again after green against the base
commit — which only repeats the import error, because the base has no
implementation either — or run red with the implementation stubbed. The second
one answers the question that matters: *would this test fail if the
implementation were there and did nothing?* So when the plain red run leaves a
new test uncollected or `crashed`, the Scheduler runs the Acceptance Command once
more on the test commit with an import hook (`agentctl/redstub.py`): a module
an implementation path could hold becomes importable as a stub, and a missing
name of an existing module under those paths resolves to one. The stub absorbs
every use and equals nothing, so `assert total(cart) == 3` fails at the
assertion; a name that reads like an exception class is a real exception
class, so `pytest.raises(PriceError)` fails with *did not raise*. Any other
name in class spelling (`Rules`, `LineItem`) is a class nothing is an instance
of, a dataclass with no fields, so `isinstance(load(path), Rules)` and
`dataclasses.fields(Record)` fail at the assertion too. A test that
still passes on the stub asserts nothing the implementation has to provide —
`assert not is_valid("")` is the usual one — and is refused, whatever the
plain run said.

**What a refusal says.** A test file the stubbed run could not collect either
is refused in that run's words: `<file> failed in the stubbed run, but not at
an assertion (<its first line>)`. The plain run's "could not import" is not the
reason once the stubbed run reached the file, and "is not in the red run" is
kept for a test neither run held. In the bmd comparison of 2026-12-09 five of
fifteen test attempts were refused while the stubbed run held the cause — a
`TypeError` from `isinstance` and `dataclasses.fields` against a class that did
not exist yet, a `FileNotFoundError` for a data file the implementation was to
write — and one Task needed a diagnosis from outside. Such a test is red by a
crash now. A file is not stubbed: a test that opens one the implementation will
write crashes there, which is red.

The stubbed run proves red and never green: the red verdict is the plain
run's, and the green run has no hook.

**A file that could not be collected.** A test file whose top-level import
names a module that does not exist yet is not collected by the plain red run;
pytest reports the file as one pseudo-test, `::tests.test_x`. When another run
— the stubbed run, the green run — holds the real tests of that module, the
pseudo-test is no row of the matrix: those tests are read one by one there. A
file no run could collect keeps its row and is refused.

**What the test Worker is told.** Write each test as for finished code: it
must fail now, and one that passes or is skipped now is refused. With
`gates.matrix.stub: python` and a pytest Acceptance Command, the briefing adds
what the gate accepts: plain pytest, imports at the top of the file,
`pytest.raises` for an error case, and that a collection error in its own run
before the implementation is expected — no `importlib` wrappers around an
import. Told only "fail at an assertion", 12 of 21 test Workers in the
comparison of 2026-12-09 built exactly those wrappers
(`bench-results/compare-2026-12-09/REPORT.md`). Nothing tells a Worker to catch
an error and call `pytest.fail` any more: a crash is red. The criteria trace
reads the stubbed run's tests too, so a file only that run could collect still
names its criteria. Without the stub a test file must be collected by the plain
run on its own.

It costs two more Sandbox runs per Task: the base commit's (once per
execution) and the stubbed one (only when needed).

| Setting | Default | |
|---|---|---|
| `gates.matrix.mode` | `required` | `advisory` reports the same sentences and refuses nothing; `off` builds no matrix — except for a Task of type `change`, which is read as under `advisory`. The proof run follows none of the three: see above |
| `gates.matrix.assertion` | pytest's and unittest's wording | the regular expression a failure's message matches when it is an assertion — for another runner, e.g. `expect\(` |
| `gates.matrix.stub` | `python` | `off` for a project in another language: its tests are read by the plain red run alone, so a test file must load in that run without help — one it cannot collect is refused |

What the stub cannot do: it knows Python imports only; a directory pattern
such as `src/` tells it nothing about the package names beneath it (name the
files, or the package directory); and a test file that does not import even
under the stub is not proven. The refusal names the file and what it said, and
the next attempt reads it.

## Flaky tests — `gates.green.repeat`

The green run is made `gates.green.repeat` times (default 3), each in a fresh
Sandbox on the same commit. A test that does not end the same way every time —
or a suite that changes its own size between runs — refuses the attempt with
the gate `flaky`, a failure reason of its own: the Failure Report names the
test and how it ended in each run, because the fix is the test, not the
implementation. Every run's report is in the Evidence Package. `1` is the one
green run there always was.

It multiplies the green run's time by the number of repetitions.

## Criteria and their tests — `gates.criteria.*`

Every acceptance criterion of a Task has an id — `K1`, `K2`, … — given when
the Task is filed and written into its body (`- K1: …`). `preview_task` shows
the ids a Task would get; an update keeps the id of a criterion that is sent
back with it or word for word, and numbers a new one past every id the Task
ever had, so a removed criterion's id is never handed to another.

A test says which criterion it proves by carrying the id in its name —
`test_k1_adds_two_numbers`, `TestK2`, `it("K3 rounds half up")` — because a
name is what every runner writes into its JUnit report. After the red run the
Scheduler reads the names:

1. **every criterion has at least one test**;
2. **no test names a criterion the Task does not have**.

Both rules read the tests the Task added. A test the base commit already held
is another Task's: its `k10` names that Task's tenth criterion, so it neither
proves one of this Task's nor is it refused. (Before this, a project whose
Acceptance Command ran the whole suite had every later Task refused by the
ids of the Tasks before it.)

A test that names none is listed (`untraced`) and is no problem. The trace is
in the pull request, criterion by criterion, and in the Evidence Package,
which names the reports it was read from — the red run, its stubbed run, the
base run — so `verify` makes it again from the stored specification and those
same reports, also in a package refused before a matrix was kept.

So a criterion has to be something a test can assert. "No file outside the two
paths is changed" is not one — that is the path gate's — and the Planner is
told so.

| Setting | Default | |
|---|---|---|
| `gates.criteria.mode` | `required` | `advisory`, `off` |
| `gates.criteria.pattern` | `k1`/`K1` standing on its own | a regular expression whose first group is the criterion's number, for a project that names its tests otherwise — `\[AC-(\d+)\]` |

A Task whose body carries no ids — filed before this, or written by hand — is
not traced, and its Evidence Package says so.

## Coverage and mutation of the changed lines — `proof.*`

Green does not say the tests *look at* the change: a suite can be green over
code it never runs, and over code it runs without asserting anything about.
After the green run the Scheduler measures both, on the implementation commit
and on **the changed lines only** — the lines the implementation Stage added
or rewrote in files its Workers' paths name, read from git.

**Coverage.** The Acceptance Command runs once more with a `sitecustomize`
hook (`sys.settrace`; nothing is installed into the Worker image) that records
which lines of the changed files execute and which are executable at all, so a
comment or a docstring is not counted. The result is a percentage and, per
file, the changed lines no test executed. A changed file no test even loads is
uncovered.

**Mutation.** For each small change to a changed line — `==` to `!=`, `<` to
`>=`, `+` to `-`, `and` to `or`, a constant, a returned value — the Acceptance
Command runs again. A mutant the suite still passes on *survived*: the tests
did not care what that line does. The mutants come from the file's syntax
tree, one change each, and run one after another in one Sandbox. The result
is the score (killed of run) and the survivors by file, line and change. Some
survivors are equivalent mutants and no fault of the tests; the list is there
to be read, which is why this is a hint first.

Both are bounded: only the changed lines, at most `proof.mutation.max_mutants`
mutants (an even sample when there are more — the report says so), each under
`proof.mutation.timeout`, all inside `proof.mutation.budget`.

| Setting | Default | |
|---|---|---|
| `proof.coverage.mode` | `advisory` | `off` |
| `proof.coverage.min` | empty | a percentage: below it the attempt is refused with the gate `coverage` |
| `proof.coverage.command` | empty (the Python hook) | another language: a command that reads `$TOMSQUAD_COVER_FILES` (`:`-separated) and appends `{"<file>": {"executed": [...], "executable": [...]}}` lines to `$TOMSQUAD_COVERAGE` |
| `proof.mutation.mode` | `advisory` | `off` |
| `proof.mutation.min_score` | empty | a percentage: below it the attempt is refused with the gate `mutation` |
| `proof.mutation.max_mutants` | 40 | |
| `proof.mutation.timeout` | 60 | seconds per mutant; a timeout counts as killed |
| `proof.mutation.budget` | 600 | seconds for the whole measurement |
| `proof.mutation.command` | empty (the Python mutator) | another language: a command that reads `$TOMSQUAD_MUTATION_LINES` (`file:1,2;file:…`) and writes `{"killed": n, "survivors": [{"file", "line", "mutation"}]}` to `$TOMSQUAD_MUTATION` |
| `proof.mutation.strengthen` | `true` | `false`: the survivors go to no Mutation Worker (below), and no tokens are spent on one |

Why an own mutator and not mutmut: it needs nothing in the Worker image and no
network, it mutates exactly the changed lines without a cache of its own, and
one file is easier to trust than a tool's configuration. A project that wants
mutmut, Stryker or cargo-mutants names it as `proof.mutation.command`.

`verify` does not run these two again: they are measurements, not verdicts,
and the Evidence Package carries their whole result.

## The cross-check — `crosscheck`, `stages.crosscheck`

Tests and implementation come from one specification, and the implementation
is held to its tests: what the test Worker did not show, nobody is asked for.
In the bmd comparison of 2026-12-09 that cost every lost point. The contract
said amounts stand "optionally with `€` or `EUR`"; the criterion said the same;
the test Worker showed the sign behind the amount, as the one example did; the
implementation read exactly that; every gate was green and four hidden
documents were not read. Measured again, the same Task read 8, 12 and 9 of 12
hidden documents — narrow somewhere else each time, and never a test that
noticed (`bench-results/compare-bmd-2026-12-09/pruefstand/PRUEFSTAND.md`).

A Task that asks for a cross-check gets one more Worker (`profiles/crosscheck.yaml`,
`prompts/crosscheck.md`) once its implementation is green:

- it starts from the **implementation commit** and may change the test Stage's
  own files and nothing else;
- it tries inputs the specification allows against the running code and
  **appends** what the implementation gets wrong, as tests, to those files.
  The gate `append` holds it to that: every changed file is a frozen test file,
  the file as it was frozen is a prefix of the file as it now stands, and — for
  Python — the appended part defines no name the file already held (a later
  `def test_x` would replace the earlier one);
- the Acceptance Command runs on that commit, and the gate `crosscheck` reads
  the run test by test: it added a test; every test it added **fails** on the
  implementation as it is, at an assertion or by a crash — a crash on an input
  the specification allows is exactly what a cross-check is for, and one that
  passes or is skipped shows nothing — and every test that was green before is
  still there and green. Each added
  test names the criterion it rests on (`criteria`);
- the files **freeze as they stand** (a second record beside the test gate's;
  every reader takes the newer one), and the implementation Stage's Workers run
  **once more**, told that the frozen files now hold tests that fail.

In the matrix a cross-check test has its red run on the cross-check commit and
its green run where every test has it. The Evidence Package holds that run
(`tests.matrix.cross`), the commit (`commits.crosscheck`) and what was added
(`tests.crosscheck`); `verify` checks the append against the repository,
rebuilds the matrix with the run and makes the run again; the merge queue
replays the four commits and makes both the red and the cross-check run again.
The pull request lists each added test with the sentence the Worker quoted
above it — model text, and the place where a human sees a test that asks for
more than the specification says.

It is **one round**, and two failures are kept apart:

- the cross-check's own — it wrote a test that passes, changed a line above the
  end, ran out of attempts — refuses nothing: the branch is the implementation
  its own tests accepted, and the pull request says the cross-check did not
  finish;
- the round after it is the implementation's: tests it cannot make pass refuse
  the Task like any red green gate.

Measured as a prompt before it was built: against the reader of that
comparison, three of three cross-checks found the gap and wrote it as tests
red at an assertion, each also found two faults nobody knew of, and the round
after them read 12 of 12 documents each time, for about 0.60 $ and three
minutes a Task. Two of the three also wrote one test the contract does not
carry.

| Where | | |
|---|---|---|
| a Task | `crosscheck: true` in `create_task` / `create_plan` | puts the Worker first in the report Stage; only for a Task with a test Stage |
| a project | `stages.crosscheck` (default off) | what a Task that does not say gets |

A replay runs no cross-check. The round after a cross-check is the
implementation position's next attempt (`attempt_no` 2), so a count that calls
a Task green on the first try only when no Worker needed a second attempt —
the benchmark's — does not count one whose cross-check found something.

## The Mutation Worker — `proof.mutation.strengthen`

The mutation score is measured for every green implementation, and only
reported: over the measured runs a fifth of the mutants survived in the
median, in suites every gate had accepted. A minimum score as a gate comes too
late — the tests are frozen by then, so a weak suite would fail the Task after
the implementation was paid for. The survivors are therefore handed to a
Worker as targets.

When the implementation is green — after a cross-check and its round, and
after the mutation measurement — the Scheduler runs one more attempt, outside
the plan, when the setting is on, the measurement was made by the built-in
mutator and it left survivors. A project's own `proof.mutation.command`,
`proof.mutation.mode` `off`, no survivor (also a measurement whose budget ran
out before it listed one), a refactor (its measurement is over whole files and
compared with the one before), a protected Task and a Task with no test Stage
all mean no attempt.

- It runs on the profile of the **Task's first test writer**, with that
  profile's endpoint and limits, and with every test writer's paths. It is
  never the Worker that wrote the implementation: where a project's test and
  implementation profiles are one profile it is still another attempt, with a
  Sandbox of its own and a conversation that begins with its own briefing and
  holds no message of the implementation attempt's. The notes Workers pass on
  reach it as they reach the Cross-check, except the implementation Workers'
  notes: it judges the tests against the implementation, and hears nothing from
  who wrote it.
- It starts from the green commit and reads what a cross-check reads: the
  whole tree, the implementation included. Its briefing lists at most 15
  survivors, each with its file, its line, the change, and the statement as
  it is and as the mutant has it — the project's own source, shown as data in
  code blocks, each text cut to 300 characters. It is told to append tests that
  would notice them, and that a mutant it judges to change no behaviour may be
  left.
- Its gate uses no model, and it is the cross-check's where the two agree:
  the path gate, the gate `append` (every changed file is a frozen test file,
  what was frozen is a prefix of it, and no name is defined again), the frozen
  hashes of every other file and the parse gate; the project's own checks of
  the test Stage (`gates.checks` with `stage: test`) run on its commit, and its
  briefing names them. Then three parts:
  1. **what was green is still green** (`strengthen`, `green`): the Acceptance
     Command runs on the new commit; every test that passed in the
     implementation's green run is still there and passes, and the green
     verdict is drawn as on every implementation. The run is made
     `gates.green.repeat` times in all, as the implementation's is, and a test
     that does not end the same every time is refused (`flaky`);
  2. **every appended test passes on the implementation as it is**
     (`strengthen`): an appended test is one the new run holds and the
     implementation's green run did not. (A cross-check reads its own tests
     apart that way only where the matrix is not read; where it is, they are
     the tests no earlier run of the Task held — the base, red and stubbed
     runs.) One that fails, crashes or is skipped is refused;
  3. **every appended test fails against at least one surviving mutant**
     (`mutants`): the Acceptance Command runs again against each survivor —
     the same mutant generated again from the commit, its file put in place,
     in a fresh Sandbox of its own as the green run had — with the new tests,
     and the report is read test by test by the red rule:
     a collected test that ended in a failure or an error, at an assertion or
     by a crash, noticed the mutant; one that passed, was skipped, or sits in a
     file the run could not collect did not, and a run that timed out or wrote
     no report noticed nothing. A mutant's file is written from its syntax
     tree, so comments go and lines move: first, once per file the survivors
     change, a **control run** is made with the file only rewritten that way,
     unmutated, and a test counts as noticing a mutant only where it passed the
     control run of the mutant's file — one that fails there notices how the
     file is written, not what it does, and is refused as noticing nothing. At
     most one run per such file and one per survivor, each under
     `proof.mutation.timeout`, all inside `proof.mutation.budget`; a survivor
     the budget left unrun is one no test failed against. A test that reads the
     file's own bytes is beyond what a gate with no model can tell apart.
- The matrix reads each appended test as new: its red run is the run against
  the first mutant it fails on, its green run the run on the new commit,
  which is from then on every test's green run.
- The files then **freeze as they stand** — a record beside the test gate's,
  and the newer one is what every later gate and the merge guard read. The
  implementation Stage does not run again.

It is **one round** and it **never fails the Task**. A Worker that does not
finish, runs out of turns or time, or whose tests a gate refuses appends
nothing: the checkout goes back to the green commit and the Task goes on as it
was. A Worker that changes nothing has left every survivor.

The pull request shows, below the mutation score, the score before and after,
the mutants now killed with the test that kills each, and the mutants left —
or, when nothing was appended, why. The attempt's `evidence` (`strengthen`)
holds the score before, and where tests were appended the score after, the
tests, the files and how many mutants were killed and left; it counts in the
Task's cost like any attempt. The Evidence Package holds the same
(`tests.strengthen`), each run against a killed mutant
(`junit/attempt-<id>-mutant-<n>.xml`), each control run
(`junit/attempt-<id>-control-<n>.xml`), the repeated green runs and the commit
(`commits.strengthen`). The mutants now killed and the score after count only
tests that passed the control run. The score after counts the measurement's
own mutants: no mutant is added.

`verify` reads all three parts again from the stored reports — the green run
against the run on the new commit, each killed mutant's run and the control run
of its file — and holds
the numbers to them: the score before and the survivors are the measurement's
in the same package (a package that holds none is refuted, unless the merge
queue renewed it, and then they must be the ones of the package it renews,
which must lie beside it under the root it names), the mutants killed are the ones whose runs show it, and
the score after follows from them. It checks the append and the frozen hashes
against git (at the implementation commit the earlier record, at the head the
newer one), and it makes the run on the new commit, the run against every
killed mutant and the control run of each of their files again in a Sandbox,
the mutant and the rewritten file generated again from the commit. It does not
make the repeated green runs again, for this Worker as for the implementation.
The mutants left are not run again: no appended test needs them. The mutation
measurement itself is not made again, as for every package.

The merge queue makes the three parts again on the replayed commits: the path
gate and the frozen hashes (the replayed commits are the same changes, so the
hashes hold what the gate `append` held), the run on the replayed commit and
its repetitions, the control runs, and the run against every survivor the
proven package records, each generated again from the replayed implementation.
The project's own checks are not made again there, for any Stage. The survivors and the score before are the proven
package's — the measurement is not made again — and which of them the tests
kill on today's default branch is what the new package says. The proof run is
made on the implementation commit, which holds no appended test, so what is
appended after it cannot unsettle it.

`proof.mutation.min_score` stays as it was: an optional gate a project may set,
judged on the measurement before this Worker.

## The Model Worker — the Architecture Model inside a Task

In a project with an Architecture Model (`architecture.enabled`), the model on
the default branch holds only what was merged, and a Task's own pull request
is where it grows. When the implementation is green — after the Mutation
Worker, before the docs Worker — the Scheduler reads the change against the
base commit and the Task's valid Architecture Snapshot: a file the Task added
that no element covers, or an import it added that the model has no
relationship for (the facts behind the Findings `architecture-unmapped` and
`architecture-dependency`), or a Task that states an Intended Architecture,
runs one Worker outside the plan on the `modelwriter` profile. A Task whose
change the model already describes and that states nothing, a project without
a model or with a snapshot that is not valid, and a protected Task run none.
Neither does a Task of a new project whose starter pull request is not merged:
until the default branch holds the empty workspace that pull request adds, the
claim takes no snapshot, so the Task has no excerpt, no Model Worker and no
architecture Finding — and, for the docs directory it adds, no changelog
fragment and no docs Worker.

- It is never the Worker that wrote the implementation: another attempt, with
  a Sandbox of its own and a conversation that begins with its own briefing,
  which names the model's file, the files no element covers, the imports
  without a relationship and the identifiers of the Intended Architecture the
  Task states, so it uses them for what was built. The notes Workers pass on
  reach it except the implementation Workers'.
- Its path gate admits the model's file and nothing else, rewritten and never
  removed; every other Protected Path stays refused. For every other Worker
  the file stays a Protected Path.
- Its gate uses no model, in three parts: the text passes the pre-screen
  (`model-prescreen`) and parses through the sealed service (`model-parse`);
  the change only adds (`model-additive`) — every element, path glob and
  declared relationship of the model it started from is in the new one
  unchanged, an element known by its kind and name and those of what contains
  it, never by the number the parser gave it, so an element written above
  another is an addition and a glob added to an element is one too; and every
  file the Task added is covered (`model-covers`). An Implied Relationship of
  the model it started from is not held: it follows from the declared ones, so
  when a relationship the Worker declares changes it or takes it away — a
  person's new relationship written above the person's first one gives the
  implied `person -> system` that one's description — nothing was removed or
  altered. A declared relationship is looked for among everything the new
  model holds and is refused, removed or changed, as before; an Architecture
  Snapshot recorded before the mark existed holds every relationship as
  declared. Changing or removing anything that exists stays the owner's own
  commit. A service that cannot be reached judges nothing: that is an
  infrastructure failure, not the Worker's.

It **never fails the Task**. A Worker that does not finish, runs out of its
budget, or whose change the gate refuses leaves the model as it was: the
checkout goes back to the green commit, the Findings are reported as they
always were, and the pull request says at its top that the model was not
updated and why. When it passes, its commit reaches the branch after the
implementation commit, and the pull request shows what it added — the
elements, the relationships, the files it now covers — and the model's diff,
in a fenced block, at most 200 lines.

**Planned against built** is computed with no model from the statement in the
Task's body — the Specification the owner approved — and the model before and
after the Worker, in three lists: planned and built, built but not planned,
planned but not built. An element is matched by its identifier, its name in
the model; a relationship by its two ends. A Task that states nothing planned
nothing, so everything added is built but not planned; a model the Worker did
not update built nothing of what was stated. The lists stand at the top of the
pull request, above the model's diff, and are kept in the `evidence` of the
Worker's attempt, where the lesson detector reads the Task's last ones: built
but not planned and planned but not built are each a Lesson, with the Task, the
Planner's model and the Worker's model as evidence. They decide nothing.

What was built is what the model's text declares beyond what the text before
it declared. The parser adds Implied Relationships between what contains
either end of a declared relationship — `person -> container` gives
`person -> system`, `container -> person` gives `system -> person` — each
linked to the declared one, and the normalised graph marks each. A marked
relationship is in none of the three lists and never among what the pull
request names as added, so no Lesson names it either; the Finding
`architecture-dependency` still counts it, as a use the model allows. A
relationship the Task planned that the model holds only as an implied one was
not built. A relationship the model before held only as an implied one and the
Worker now declares was built: the Worker wrote it. A graph stored before the
mark existed carries none and reads every relationship as declared: an
Architecture Snapshot recorded then still serves as the model before a Task,
and `verify` makes the lists of a package sealed then again as they were
sealed. The merge queue parses both versions anew, so the package it renews
holds the marks.

The Evidence Package holds what it was given and did (`model`): the files and
imports, whether the model was updated and why not, what was added, and the
normalised graph of the model before and after with the sha256 of each text,
beside the commit (`commits.model`). `verify` makes again, from git, the path
gate on its commit, the order of the commits and the files the Task added; it
reads the two graphs — the parse needs the sealed service, which `verify` does
not run — each bound by its sha256 to the text git holds, and makes the
comparison and the coverage again on them, and planned against built from
them and the statement of the Specification the package stores. The merge queue carries the commit
as it was written and makes its whole gate again on the replayed commits: the
path gate, the pre-screen and the parse of both versions through the sealed
service, the comparison against the model today's default branch holds, and
the coverage of every file the Task added on top of it, and planned against
built from the two parsed versions. A service it cannot reach ends the proof in
an error and leaves the Task as it was.

## The holdout suite — `proof.holdout.*`

Tests and implementation come from the same briefing, and often from the same
model: what the test Worker did not think of, the implementation Worker is not
asked for. The holdout suite is a second set of tests, written **from the
specification** by a Worker of its own (`profiles/holdout.yaml`,
`prompts/holdout.md`):

- it starts from the **test commit** — the specification, the project's layout
  and the existing tests, which show how the code is imported — and never sees
  the implementation;
- it writes into `.tomsquad/holdout/`, the exchange directory: nothing of it is
  ever committed, and the test Worker, the implementation Worker and the
  Reporter never see it;
- the Scheduler runs it against the implementation commit in a sealed Sandbox
  (`proof.holdout.command`, by default pytest on that directory) and reads the
  JUnit report.

It runs once, after the implementation Stage passed and before the report
Stage, outside the Task's plan: no retry, no budget. Its attempt has a row of
its own with no Stage and no Worker position, so its tokens are booked like
any attempt's. Its result — the suite's files, the report, every hidden test
and how it ended — is in the Evidence Package and the pull request, and it is
**a hint**: a failing hidden test refuses nothing. A hidden test can be wrong
about the specification; a human reads which one it is.

Give it another model than the testwriter's: its Endpoint Settings are its
own (Settings → `holdout`), and a second opinion from the same model is worth
less.

Whether the holdout suite runs or not, the pull request of a Task with a test
Stage that ended green (the Success Report) names, in one line read from the
attempt rows that passed, the model that wrote the tests and the model that
wrote the implementation, and says "the same model wrote both" when one
recorded model did; the Evidence Package holds the same fact (`authors`).

| Setting | Default | |
|---|---|---|
| `proof.holdout.mode` | `off` | `advisory` switches it on. It is off by default because it spends tokens on every Task and needs an endpoint of its own: the panel refuses to switch it on while the profile `holdout` has no Endpoint Settings |
| `proof.holdout.command` | pytest on `.tomsquad/holdout` | the command for another language; it writes JUnit to `$TOMSQUAD_JUNIT` |

## The merge queue — a proof is for one base commit

Everything above proves a Task's branch **on the commit it started from**.
When another pull request is merged first, the default branch is no longer
that commit, and what would actually be merged — this branch on top of the new
default branch — is something nobody ran. Three Tasks that each change
`shop/pricing.py` can all be green and still not fit together.

**Prove on main** (the Task's drawer, a reviewing Task; `POST
/api/tasks/<id>/prove`) asks the merge queue. The builder answers the requests
one at a time, oldest first, so no two proofs race for the same default
branch. For one request it

1. takes the Task's last green Evidence Package — the proof being renewed;
2. replays the Task's commits, in order, onto the default branch's head;
3. runs every gate again on the replayed commits, **with no model**: paths and
   protected paths on each position's new diff, the frozen hashes, the base
   run, red on the test commit with the matrix and the criteria trace, green on
   the implementation commit with its repetitions, the proof run of the
   tests the Task retired, the gate of the tests a Mutation Worker
   appended (above), the Model Worker's whole gate (above), and the docs
   Worker's path gate — its commits are carried
   as they were written, never written again, and each unit it brought up to
   date whose covered files the default branch has moved meanwhile is named in
   the new package (`docs.moved`) and in an advisory event: it refuses nothing,
   and once merged the record read from the default branch says it is stale;
4. seals a new Evidence Package beside the old one (`t<task>-e<epoch>-p<n>`)
   whose `previous` names the root it renews.

| Answer | What happened |
|---|---|
| `proven` | the replayed branch was pushed (compare-and-set against the head that was proven before), the pull request's body names the new root beside the old, and the Task stays `reviewing` with its new base and head |
| `current` | the branch already starts from today's default branch; nothing to do |
| `needs_rebase` | a commit did not apply, or a gate refused on the new default branch. Nothing was pushed. The Task is in the state **Needs rebase** with the reason (`rebase: conflict in shop/pricing.py`, `green: …`), the pull request says so, and the failed proof's package is kept |
| `error` | the queue could not ask — the branch moved, the forge or Docker did not answer. The Task is as it was |

From **Needs rebase** the human requeues the Task — a new execution from
today's default branch, with the model — or cancels it; if the default branch
moves again, asking once more is allowed too. A pull request merged or closed
in that state settles the Task as it does from `reviewing`.

The queue **merges nothing**. It shows that the pull request is proven on the
default branch as it is now, and the panel shows which commit each proof is
for: merge something else first, and the next pull request wants asking again.
The two measurements and the holdout suite are not made again — they are hints
about the change, and the change is the same.
