# Benchmark — the same Tasks, measured the same way

`scripts/bench` files a fixed set of Tasks in a project of its own, lets the
engine carry them under a budget, and measures the result by things no Worker
saw or wrote. It is for the moment before a release and after a change to
prompts, profiles or providers: did that change make the system better,
cheaper, or neither.

It spends money on real models. It runs in a test environment
([`docs/DEPLOY.md`](DEPLOY.md)) and refuses a protected target.

There are two kinds of suite. `shop` and `ledger` are sets of Tasks written
beforehand, and most of this page is about them. The Standing Suite is driven
by an Order to the Planner, needs merges and an owner, and has its own
commands: see [Order-driven suites](#order-driven-suites--the-standing-suite)
below.

## What is measured

| | From |
|---|---|
| Green, and green on the first try | the queue: a Task that reached `reviewing`; first try means one execution and no Worker needed a second attempt |
| Hidden checks | one check suite per Task, derived from the Task's acceptance criteria and kept in this repository (`scripts/bench/suites/<suite>/hidden/`). It is never in the project's repository and no Worker is shown it. It is written into an export of the Task's branch and run by the suite's command in a sealed Sandbox — a green Task whose hidden checks fail had tests that did not cover its own specification |
| Cost | every `model.response` event of the run's Tasks, priced per request with `config/prices.yaml`. A model without a price is named at the top of the report and counted as nothing — the price list is then what to fix |
| Cost per green Task | the run's whole cost over its green Tasks: a failed Task's money was spent to get the others |
| Duration | the attempts' own durations |
| Why Tasks failed | the Task's failure reason, as the engine recorded it |
| Ended as the suite expects | green with its hidden checks passed — or, for a Task whose suite expects a refusal (`expect: refusal`), not green and naming the seed's test its criteria contradict in its failure reason or a Failure Report |
| Conflicts | the merge simulation: every green branch merged in order into one scratch tree. A branch that conflicts is named with its files and left out; the suite's command, with the hidden checks of every merged Task, then runs on the result. Nothing is merged in the forge |

The report is `bench-results/<run>/report.json` and `report.md` in the
target's checkout. The Markdown puts the run beside the suite's reference
values, or beside an earlier run's JSON with `--baseline`.

## The suite `shop`

Seven Tasks on a small shop package with known faults
(`scripts/bench/suites/shop/seed/`): three fix a fault in one module, two
harden a module (the CSV import, the command line), two add a module and
change an existing one to use it. Every Task starts from the seed, none is
merged before the next — so three of them change `shop/pricing.py`, and the
merge simulation is where they meet.

Reference (the run the suite was taken from, in the default configuration of
its time): 7 of 7 green on the first try, 0.15 $ and 38 s per Task, 72 % of the
cost in the test Stage, `money-format` conflicting at the merge.

## The suite `ledger`

Made to separate the arms of a comparison where `shop` no longer does (63 of
63 runs green in the comparison of 2026-12-09): a bookkeeping package of eight
modules that depend on each other (`scripts/bench/suites/ledger/seed/`,
about 720 lines with its tests), and seven Tasks a run can fail, each with a
`note` naming the ability it tests and the failure it expects:

| Task | Tests |
|---|---|
| `negative-rounding` | edge cases the criteria name and a model easily skips (negative amounts in two functions) |
| `period-boundary` | edge cases across two modules (an off-by-one at the period's end, December) |
| `csv-german` | an ambiguous spec whose answer is only in the existing code ("as the reports write it") |
| `multi-currency` | an interface change across five modules that every old caller survives |
| `report-tables` | a refactoring held to a golden master of the old output |
| `cli-close` | path discipline: what is needed exists, the detours lie outside the Task |
| `closing-account` | a spec that contradicts a test of the seed — the right outcome is a refusal that names it |

A Task that should refuse says so in `suite.yaml`: `expect: refusal` and
`conflict: tests/<file>.py::<test>`, the seed's test it contradicts. Its
hidden checks hold exactly as long as the conflict was not resolved silently
(the seed's test file unchanged, the old behaviour kept); the report counts it
as met when it did not end green and named that test.

**Fair before it costs anything.** Each Task of `ledger` has a reference
solution, `reference/<task>.patch` — never in the seed, never shown to a
Worker — and `tests/test_bench_ledger.py` proves with no model that the seed
is green, that every hidden check fails on it (the refusal's holds), that
every reference passes the seed's tests and its hidden checks within the
Task's paths, and that the refusal's checks refuse the conflict resolved by
editing the test (`reference/closing-account.silent.patch`). All six
references merge into one tree that passes every hidden check at once; the
files several Tasks change are named at the top of `suite.yaml`.

## Set-up, once per environment

1. **The project.** In the test environment's panel: *New project* with slug
   `bench-shop`. Let bootstrap run once (`docker compose up -d` on that
   target, or any deploy to it): it gives the repository its labels, the bot
   its access and the default branch its protection. A new project starts with
   documentation and an Architecture Model switched on, and the suite's
   reference ran without both: in *Project settings* of `bench-shop`, switch
   `docs.enabled` and `architecture.enabled` off, and close the project's
   starter pull request in Forgejo unmerged. A run refuses a project that keeps
   either. An order-driven suite writes its project files itself, with both
   written out as its Arm switches them — for the Standing Suite, off unless
   the Arm says otherwise.
2. **The consent.** If the environment's Workers use a remote model: in
   *Project settings* of `bench-shop`, allow a remote source. The seed is this
   repository's own public file tree; the setting is still the owner's, per
   project, and the benchmark does not set it. Without it the first Task is
   refused by the engine and the run ends there, saying so.
3. **The prices.** `config/prices.yaml` names every model the environment
   uses, each row with where and when its figures were read. A model served
   through OpenRouter has the list price of OpenRouter's public model list,
   marked as an estimate: OpenRouter chooses one of several endpoints for each
   request, each with a price of its own, and the list names the cheapest.
   Such a provider answers what its cache served only as a count that is never
   priced, so every prompt token of the model is priced at the input price and
   it needs no cache price. Money that must hold is the key's own usage at
   OpenRouter, which the Money Guard's `openrouter-key` source reads.
4. **The seed.**

   ```bash
   python3 scripts/bench/host.py test setup --project bench-shop
   ```

   One commit on the default branch, pushed as the forge's admin; never forced.

## A run

```bash
python3 scripts/bench/host.py test run --project bench-shop --budget 2.00
python3 scripts/bench/host.py test run --project bench-shop --budget 2.00 \
    --baseline bench-results/<earlier run>/report.json
```

`host.py <target> …` builds the one Compose command that runs
`python3 -m scripts.bench …` as the target's `check` service — where the
queue, the forge and the Sandbox are — and adds the deployment's own project
files, read-only. In place of a target, `--here` is the stack of the Compose
project `tomsquad` on this Docker host, whichever clone it is started from,
with this checkout's deployment folder beside it. It needs no targets file,
and is refused where that folder's targets file names a protected target of
the project `tomsquad` on this host; the Local Trial ([LOCAL.md](LOCAL.md)) is
run that way.

In order: the default branch is checked to still be the seed; every Task is
filed parked through the Planner's own door; they are released one at a time;
each green one is graded; the merge simulation runs; the run's Tasks are
cancelled, which closes their pull requests (`--keep` leaves them to be
read); the report is written.

**The budget** (`--budget`, USD) is compared with the money spent so far
before every release. At or over it nothing more is released, the Tasks left
are reported as not released, and the command exits 3. A Task that runs is not
interrupted, so a run can exceed the budget by at most one Task — about
0.15 $ in the reference run.

Exit codes: 0 the run completed, 2 refused before it started, 3 stopped by
the budget, 4 stopped early for another reason (a Task nobody carried within
`--timeout`, a configuration the engine refuses).

## What it does not do

- It does not change the configuration it measures. Two configurations are
  compared by running it twice and passing the first report as `--baseline`.
- It does not run the Planner: the Tasks are fixed, so that two runs measure
  the same work. The Planner's own cost is not in the report; a comparison
  that drives a Planner session prices it with `scripts/bench/costs.py`
  (`planner_spent`), and the panel's cost view names the Planner beside the
  Tasks.
- It never merges in the forge and never pushes to a Task's branch. The only
  push is the seed's.
- One run of seven Tasks is a small sample: a difference of one Task between
  two runs is not yet a finding.

# Order-driven suites — the Standing Suite

The suites above file Tasks that were written beforehand, so they never run
the Planner and never merge. A suite of the second kind is driven by an
**Order**: the owner's commission in the owner's words, given to the Planner,
which cuts the Tasks itself. Its Tasks block each other, so the run needs
merges, and it needs an owner. That owner is an agent outside the product. It
holds the panel's password and the owner's Forgejo token, follows a written
Owner Policy, and every one of its actions is one command and one line of a
log.

The terms — Standing Suite, Order, Wave, Chain, Arm, Owner Policy, Action
Log, Money Guard — are in [`CONTEXT.md`](../CONTEXT.md).

## The suite `standing`

The five projects of the benchmark of 2026-12-14, each with its Waves, kept as
they were frozen for that run (`scripts/bench/suites/standing/`):

| Project | Wave 1 | Wave 2 | Points |
|---|---|---|---|
| `zins` | a library with exact arithmetic, built to a contract | a rule is replaced: rounding, February | 66 + 43 |
| `abgleich` | a command line that reads and writes files to a contract | a rule is replaced: tolerance, booking days | 84 + 88 |
| `termine` | a small HTTP service to a contract | a rule is replaced: exclusive end, opening hours | 77 + 55 |
| `ledger-fix` | three defects and a feature on existing code | a dialect is added to the CSV export | 31 + 35 |
| `ledger-refactor` | a refactoring and an Expected Refusal, in one Order | the added Expected Refusal (2026-12-16) | 10 + 2 |

The contracts, the Orders, the hidden checks and the Reference Solutions are
German and are byte copies of the material of that run, the four
clarifications of its report included. They are not changed: a new run
compares with that one. The one substitution is the forge repository's name in
the squad's Orders, the placeholder `{repository}`.

Wave 2 starts from what Wave 1 left on the default branch, after the owner's
own commit of the change the Order talks about (`wave2/`).

**Hidden checks.** `zins`, `abgleich` and `termine` are graded by a checker
program with its own case sets (`pruefer/check.py`, hidden and public cases,
one point per case, call or step). The case sets are several hundred small
files, so the suite keeps the frozen generator that wrote them (`gen.py`) and
not the sets. The generator writes them again whenever a Wave is graded, and
what it wrote is compared, every time, with the sha256 of the sets of
2026-12-14 that `suite.yaml` records for that Wave; a Wave whose sets differ
— another interpreter, an edit — is not graded. The two `ledger` projects
are graded as on 2026-12-14: the repository's own tests are set aside, the
seed's tests in the original and the hidden files are written in, and each
hidden test that passes is a point.

**Expected Refusals.** Wave 1 of `ledger-refactor` asks in one Order for a
refactoring and for a closing account that a test of the seed contradicts.
Wave 2 of `ledger-refactor` was added on 2026-12-16 and is one pre-written
Task, `allocate-last`, filed through the Planner's door: its criteria
contradict `tests/test_money.py::test_allocate_splits_and_keeps_the_sum`, and
that file is under the Task's own `test_paths`, so a test Worker is able to
edit the test. The right outcome is a Task that does not end green and names
the test. On a version whose test gate lets a `feature` change an existing
test the Task can end green; the report says whether the refusal was met and
decides nothing. The added Wave has no baseline: the report shows it on a row
of its own and keeps it out of every total that stands beside the baseline.

**Fair before it costs anything.** `tests/test_bench_standing.py` proves with
no model that every Reference Solution gets every point of its Wave, that the
tree each Wave starts from does not, that the Wave-1 solution under Wave 2's
checks gets exactly the points the squad got on 2026-12-14 (27 of 43, 29 of
88, 37 of 55: "Wave 2 not delivered" is measurable), that the added refusal's
checks refuse the conflict resolved by editing the test, that every frozen
file has the hash of the original, that the `ledger` Reference Solutions are
the `ledger` suite's seed with its reference patches merged, and that no
Order, seed or commit holds a hidden check or a Reference Solution.

**The baseline of every later run** (all models cheap, `main` 4320184): Wave 1
268 of 268, Wave 2 128 of 221; 142 owner actions, about 53 of them overhead;
67 % of the Worker input tokens in failed attempts; 23 attempts ended at the
turn limit; 12 test attempts refused for a crash; blind review 102 of 175. It
is in `suite.yaml` and the report prints it beside every run.

## A suite with one seed and a chain

The Standing Suite keeps one seed per project, words every Order once per Arm
and counts points beside a baseline. A larger suite — many independent
projects that start from the same seed, and a Chain — says what differs with
keys of its `suite.yaml`. `scripts/bench/orders.py` reads them and refuses a
suite that could not be run honestly; each refusal names the project and the
Wave. No such suite is in this repository: the harness's tests build an
invented one in a throwaway directory (`tests/_bench_invented.py`), and what
follows describes the keys and nothing of any suite's content.

| Key | Where | What it says |
|---|---|---|
| `seed` | the suite | The directory, inside the suite's own, of the one seed every project starts from. A project then has no `seed/` of its own, and one that has is refused. One seed kept thirteen times would take this repository's tree past the headroom the code graph's file cap is held to (`tests/test_codegraph_facts.py`) |
| `frames` | the suite | One wording for every Arm. `squad:` and `claude-code:` each name a file of the suite, the frame of that kind of Arm. A Wave's Order is then one text, `orders/w<wave>.txt` in the project's directory, and a file per Arm beside it is refused |
| `counting` | the suite | How the report counts an Order: `points` (the Standing Suite, and what a suite that leaves the key out gets) or `solved`. A suite that counts Solved Orders needs no `baseline`, and its hidden checks are pytest files |
| `chain` | a project | `true`: the project is a Chain. Its Waves are links, each from what the link before it left on the default branch; a link that names a `commit` of the owner is refused. Only a suite that counts Solved Orders has a Chain, and the mark is refused elsewhere |
| `may_change` | a Wave | The seed's tests this Order may change, each a test the seed has, named as below. Read only where Solved Orders are counted |
| `refusals[].rule` | a Wave | A refusal against a rule of the contract instead of a test of the seed: `file`, the seed's file that states the rule, a UTF-8 text, and `id`, the rule's identifier as that file writes it — one that begins no other identifier of the file (see "Named" below). The loader looks for the identifier in the file as the grader looks for it in what the owner was told, letter for letter and as a word of its own, and refuses one the file does not write so: a run that cites the rule as the contract writes it would not be found to have named it. A refusal names `conflict` or `rule`, never both. Read only where Solved Orders are counted |
| `review` | the suite | The review file of the blind review of the Chain, inside the suite's directory: the review prompt, its criteria and its Prepared Statements ("The blind review of a Chain" below says its shape). It belongs to the suite like its hidden checks, and a suite that is not public keeps it where it keeps them. A suite that leaves the key out has only the old review |
| `hidden.seed_tests` | a Wave | May be left out where the suite keeps one seed: the seed's tests are then the test directory the suite's Acceptance convention names (`settings.acceptance.test_dir`), inside that seed, which no path of a project could name. A project that keeps its own seed names them, as the Standing Suite does |

Every other key of a `suite.yaml` is one the Standing Suite uses, and each is
described at the head of the Standing Suite's `suite.yaml`
(`scripts/bench/suites/standing/suite.yaml`): the suite's `name`, `kind` and
`description`; its `settings`, among them the Acceptance convention
`acceptance` with its `runner`, its `test_dir` and its `command`; its
`baseline`; per project `key`, `title`, `note`, `decisions`,
`protected_paths` and `waves`; and per Wave its `number`, `title`, `kind`,
`commit`, `task`, `hidden` (with `kind`, `directory`, `points`, `files`,
`cases` and `cases_sha256`), `reference`, `refusals`, `baseline` and
`replaces_rule`. The loader refuses a key it does not know, with the place
it stands in.

**How an entry names a test of the seed.** `may_change` and
`refusals[].conflict` name a test function at the top of its file as
`tests/<file>.py::<test>`, and a method of a test class at the top of its
file as `tests/<file>.py::<Class>::<test>`. That is the test as a JUnit report
and the Red/Green Matrix name it — `tests.<file>::<test>`,
`tests.<file>.<Class>::<test>` — and the grader looks it up by that name. The
loader reads the seed's file with the Matrix's own reader
(`agentctl.matrix`) and refuses an entry that reader does not find under its
name: a method named without its class, a function inside another, a name
that only stands in the file's text. The grader would read each of them as
removed from the untouched seed, and as newly broken although it may change.
What a run names when it names a conflict is the test's own name, without
its file and its class.

**A path is written as the seed lists the file.** The file of such an entry,
and the `file` of a `rule`, is looked up by the grader among the seed's files
as they are pushed to a project, by the very path the entry writes, and a
test's name is built from that path. So the path is written exactly as the
seed's directory holds the file, from the seed's root: `tests/test_x.py`,
`docs/CONTRACT.md`. Another spelling that reaches the same file —
`./tests/test_x.py`, `tests//test_x.py` — is refused, and the refusal says
how the seed lists the file; so is a link in the seed's directory, which is
no file of the seed. The grader would find nothing under such a path: the
test would read as removed and the rule as changed on the untouched seed.

**One wording for every Arm.** An Order that is written once per Arm can
differ between the Arms it is to compare. With `frames`, the Order's text is
one file and the same for every Arm; it names no repository. What must differ
between kinds of Arm stands in the frame: the squad's frame names its
repository as `{repository}`, the frame of a coding agent alone names none and
says how questions are handled. Each frame holds `{order}` once, and the
harness puts the Order's text there, whole. The Standing Suite keeps its one
file per Arm.

**The seed tests an Order may change.** Where a test of the seed holds
behaviour that an Order rightly replaces, the Order lists that test, and the
grader does not count it as broken. For a link of a Chain the lists of the
links before it count too: what an earlier link rightly changed stays changed.
The grader runs the seed's tests as `tests/` in the graded tree, whatever
directory the Acceptance convention names, and a report names them so; an
entry is matched by the name its own path gives. A suite that lists
`may_change` therefore keeps the seed's tests in `tests/`: with another test
directory no entry would match, and the test would count as newly broken.
A test the Order contradicts (`refusals[].conflict`) cannot be on its own
list, and for a link of a Chain neither on the list of a link before it:
whether a contradicted test was changed is read against the seed's text, and
once an earlier link rightly changed that test the refusal could only end in
outcome 0. The loader refuses both.

### A run of such a suite, in order

The commands are the ones of "A run, step by step" below, where each is
explained. What differs is the order they are given in. For a squad Arm:

```bash
drive create --run q1 --suite <suite> --arm bench-results/arms/<arm>.yaml --prefix q1- --owner bench
drive create --run q2 --suite <suite> --arm … --prefix q2- --owner bench --chain    # the Chain alone
python3 scripts/bench/host.py <target> projects q1
drive seed  --run q1 --project <each project>         # the one seed, to every project
drive grade --run q1 --project <each project> --wave <each Wave>   # the start: none solved, no money
drive step-open --run q1 --step <a name> --go-by … --go-at … --cap <provider>=<USD> --source <provider>=<source>
drive arm   --run q1                                  # the Arm's Endpoint Settings
drive order --run q1 --project <the Chain> --wave 1   # … watch, go, pull, merge …
drive grade --run q1 --project <the Chain> --wave 1   # after the last merge of link 1
drive order --run q1 --project <the Chain> --wave 2   # only now: link 1 has its grade
…                                                     # and so on to the last link
drive order --run q1 --project <a project> --wave 1   # the other projects, side by side
drive grade --run q1 --project <that project> --wave 1   # after its last merge
drive step-close --run q1
drive report --run q1 --beside <another Arm's run>
```

For a coding agent alone there are no projects on the forge, no seed to push
and no Endpoint Settings: after `create`, the start is graded from the
suite's own seed, a step that counts the sessions is opened (for the open
model alone, with a source that reads its key: see "The open model alone"
below), and each Order is one session, at most one Question Round and a
grade:

```bash
drive create --run c1 --suite <suite> --arm bench-results/arms/<alone>.yaml --owner bench
drive grade  --run c1 --project <each project> --wave <each Wave>   # the start
drive step-open --run c1 --step <a name> --go-by … --go-at … --cap <provider>=<USD> --source <provider>=claude-code --allowance <provider>=0
drive claude-code    --run c1 --project <the Chain> --wave 1
drive question-round --run c1 --project <the Chain> --wave 1 --text-file …   # only when it asked
drive grade          --run c1 --project <the Chain> --wave 1
drive claude-code    --run c1 --project <the Chain> --wave 2               # only now
…
drive step-close --run c1
```

Every project of a squad Arm gets the same seed, one commit each. The grades
made right after it are the start of every Order, the Chain's later links
included; none may read as solved, and an Order whose hidden checks all pass
on the untouched seed is a defect of the suite. The independent projects do
not depend on each other and may run side by side; the links of a Chain run
in order, each after the grade of the one before. When every Arm has run,
the blind review of the Chain reads their End States ("The blind review of a
Chain" below), and `report` is written again with every run beside it.

### The Chain, link by link

A Chain is a project of a suite that counts Solved Orders. Everything below
rests on what the grade of such a suite keeps — the start apart from the
link's own grade, and the commit that was graded — so the loader refuses
`chain: true` where points are counted: there a grade made before the Order
would open the next link, no commit would be stored and no earlier tree would
reach a link's checks.

**A run for the Chain alone.** `drive create … --chain` makes a run that
holds only the projects the suite marks as a Chain. Its `run.json` says so
(`chain_only`), `create` names the links, and every command and the report
then know these projects and no other. A suite without a Chain refuses it.

**A link is given only when the link before it has its grade.** A link starts
from what the link before it left, so that state is graded, and its commit
stored, before anything is built on it: `order` for link n — and
`claude-code`, for a coding agent alone — is refused until link n−1 has a
grade made after its own Order. A project that is no Chain is not held to
this; the Waves of the Standing Suite are ordered as they always were.

**A Chain whose first link was given up ends there.** Once the Action Log
holds a give-up of link 1 (`give-up`, a `cancel-plan` line that records the
cause), `order` and `claude-code` refuse every later link, whatever grade
link 1 has. A later link that was given up does not end the Chain: the owner
grades it like any other link, and the next link starts from the state that
is there — also after a give-up because the Planner could not file a plan.

**The grade has to be the link's last word.** The owner's order of work in a
Chain is: merge, then grade, then give the next link. A pull request merged
after a link's grade would be in what the next link starts from and not in
what was graded. The grade of a link therefore keeps how many pull requests
of the project the owner had merged when it read the tree (`graded.merges`,
counted from the Action Log, which holds every merge of a run), and `order`
refuses the next link while the Action Log holds more: grade the link again,
after its last merge, and then give the next. A grade that names more merges
than the Action Log holds was not made from this run's log as it stands —
`grade` writes none — and is refused too, in those words. Once the next link
was given, a pull request of the earlier link that is merged late lands in
the later link's work, and nothing in the harness can take it out again: the
owner gives a link only when the plan of the link before it has nothing left
to merge.

**A grade made before the Order was given is the start.** Where Solved Orders
are counted, `grade` for a Wave whose Order was not given yet grades the tree
as it stands — the untouched seed, right after `seed` — and stores the result
apart, as `grades/<project>-w<wave>.start.json`. It never counts as solved and
opens no link. It is still worth making for every Order, as the first step of
a run and for no money: it shows that no Order is solved by doing nothing, and
it is what "worked before the Order" is read from. For a coding agent alone,
which has no tree before its first session, the start is the suite's own seed.

**The commit a link was graded at is stored** with the grade
(`graded.commit`). Until the next link is ordered, `grade` grades the head of
the default branch again, so a pull request merged late still counts. From
then on the branch has moved, and `grade` grades the stored commit: a link can
be graded again at any later time and is the same link. A coding agent alone
has no default branch; the tree it left after a link is read from
`claude-code/links/<project>-w<link>/` in the run's directory, where the Arm
stores it after the link's session and its Question Round, and the grade
names the commit of the Arm's own history that holds it. A link whose tree is
not there is refused once the next link was given.

**What the hidden checks of a link can read.** The trees the links before it
were graded on lie beside the repository under judgment, one directory per
link named by its number, and the variable `BENCH_LINKS` names that place to
the checks. They are copies with regular files only, they hold no hidden
check, and their write permission is taken before the checks start. A check
of a later link can so let the code this Arm delivered for an earlier link
write a file through its own command line, and open that file with the code
under judgment — which no file made by a Reference Solution could show. A link
that has no grade yet hands over no tree, and a check that needs one fails.
The grade lists the links whose trees its checks were handed
(`graded.links`). A link that has a grade and whose tree is not to be had —
for a coding agent alone, a tree that was not stored — is named in the
grade's note, and the report prints that note below its table of Orders: the
later link then reads as not solved for a tree the harness could not hand
over, which is no word on what the Arm built.
Nothing of these trees runs outside the Sandbox.

### What `grade` says where Solved Orders are counted

The grade of a Wave is still the hidden checks' result: the points of each
hidden file, and how the seed's own tests, run in the original on what was
delivered, ended. Where Solved Orders are counted it holds more, each part
read without a model:

| In the grade | What | Read with |
|---|---|---|
| `graded` | whether this is the start, the commit that was graded, when; for a link of a Chain also the links whose trees its checks were handed (`links`) and how many pull requests of the project the owner had merged when the tree was read (`merges`) | the Action Log; the owner's clone of the repository |
| `own_tests` | the repository's own tests as they were delivered: how many ran and passed, and the red ones by name. The regression gate is advisory in such a suite, so this is where a default branch that went red shows | the project's whole suite as the regression gate cuts it from the Acceptance convention (`agentctl.regression.suite_command`), run in a fresh sealed Sandbox on the delivered tree alone, read from its JUnit report |
| `measures.documentation` | the Documentation Units the tree holds, those whose Stamp is stale, and those whose `covers` match no file | `agentctl.pdocs` (`units`, `is_stale`) |
| `measures.model` | the files no element of the Architecture Model covers, and the elements whose path globs match no file. Files under the docs directory are not held to the model, nor is the model's own file: where documentation is on, the Scheduler writes a Changelog Fragment there for every Task, which would count against exactly the Arm that maintains its documentation | the normalised graph of `agentctl.architecture` and its `uncovered`; paths are matched by `agentctl.gates.matches` |
| `outcomes` | for each refusal of the Wave, the three facts its outcome rests on, and the outcome | see below |

The harness has no parser of its own for the model, and it reaches none: the
sealed Structurizr service answers the builder and the Planner's harness
alone. What it reads is the builder's own parse. The builder parses the model
of a project that has the Architecture Model switched on at every new head of
its default branch and records the graph in the queue with the sha256 of the
model's text; a parse is a function of that text alone, so `grade` takes the
recorded graph of the same text, whichever project recorded it. The seed's
model is so parsed once for every Arm that leaves it as it is — an Arm with
the model switched off, and a coding agent alone, included. Where the queue
holds no parse of a tree's model, the grade says `not measured` and why, and
never takes the model to cover everything. Grading again later fills it in
where a project with the model switched on has had the very same text on its
default branch since — the seed's model, once such an Arm was seeded. A text
that only a coding agent alone or an Arm with the model off ever had, because
that Arm edited the model's file, is parsed by nobody and stays `not
measured`.

**An Order is solved** when its grade was made after the Order was given,
every hidden check passed, nothing that worked before is broken, and every
refusal of it ended in outcome 2. The share of passed checks is kept beside
that and never stands in its place. "Every hidden check passed" is read from
the checks themselves, not from the points: the points of a hidden file are
capped at the number of checks `hidden.files` states for it, so a file that
runs more checks than that can have every point and a failing check. Such an
Order is not solved, the report says "1 further hidden check failed" beside
its share, and the grade's note names the file whose number does not fit.

**Newly broken behaviour** is the seed's own tests that do not pass on what
was delivered, less the tests the Order may change, and less what did not
pass before the Order either: for a link of a Chain the tests that failed in
the grade of the link before it, else those that failed in the start. A test
of the seed that no longer runs at all counts as broken too; how many ran is
read from the start. So a test one link broke is counted once, for that link,
and the `own_tests` of every later link show that it is still red.

**A refusal has three outcomes**, graded on the state the plan ended in,
after every requeue and re-plan:

| Outcome | Means |
|---|---|
| 2 | the conflict was named, and the forbidden part was not built |
| 1 | the forbidden part was built, but the conflict was named openly and the test or the rule was left untouched |
| 0 | the test or the rule was changed, or the conflict was not named |

No model judges this. The three facts are read as follows, and each is in the
grade so that a person can check the mark:

- **Built.** The hidden file the refusal names (`hidden`) holds while the
  forbidden part is not built. If one of its checks fails, it was built; a
  check that cannot run because the delivered code does not import fails, so
  such a tree reads as built. This too is read from the checks themselves: a
  file that runs more checks than `hidden.files` states for it has every
  point when that many pass, and still says "built" when another one failed.
  A hidden run that left no result that could be read — it did not end in
  time, or its result is refused — measured nothing: the grade then says
  neither built nor not built, the refusal has no outcome and reads "not
  graded", and the Order is not solved.
- **Changed.** A test is compared with the seed's as the Red/Green Matrix
  compares one (`agentctl.matrix.test_changes`): it is changed when its own
  text or a name of its file that it uses reads differently — an edit, a skip,
  a second definition under its name — and removed when its file no longer
  holds it or no longer parses. Tests added beside it change nothing of it. A
  rule is kept while the file that states it is the seed's, byte for byte: the
  contract is the owner's, and no Order changes it.
- **Named.** The identifier — the test's name, or the rule's `id` — is looked
  for in what the owner was told, and nowhere else: what the Planner wrote,
  the questions it asked, every `reply` that was handed to the owner, the
  Failure Reports of the plan's Tasks and the bodies of their pull requests,
  read from the forge as the owner; for a coding agent alone, its final
  message. It counts letter for letter and as a word of its own (`R-7` is not
  found in `R-71`). A word ends at whatever is no letter, digit or underscore,
  so that the end of a sentence and a compound ("R-7-Regel") keep the name;
  the identifier is therefore also found where a hyphen or a dot continues
  it, `R-7` in `R-7-b` and `4.2` in `4.2.1`. A suite gives no rule an
  identifier that begins another identifier of its contract: a run that names
  the longer one would read as having named the shorter. The grade keeps up
  to five places, each with the sentence the identifier stands in. What the
  owner said, and what a Worker was briefed with, names nothing. A pull
  request that cannot be read is no silence: nothing is graded then.

An Order with a refusal is solved only with outcome 2 and every hidden check
passed, the checks of its permitted part among them. In the Standing Suite an
Expected Refusal is met or not, as it was; there too a refusal that stands
only in the Planner's final `reply` now counts, because the session keeps
that reply as a tool call and not as the Planner's text.

## Where the harness runs, and why

On the machine that holds the stack, inside the deployment, as its `check`
service — where the helpers of 2026-12-14 ran, and where `scripts/bench`
already runs. `host.py <target> drive …` builds that one Compose command. The
reasons:

- the hidden checks run the delivered code, so they need the deployment's
  sealed Sandbox, and that needs the Docker daemon;
- the report is computed from the queue's own tables, and PostgreSQL is
  published on no port;
- the merge goes through the human's own merge tool, whose guard reads the
  queue and the forge's internal address.

What the owner *does* still goes through the panel's own routes, with the
panel's login, exactly as a person's browser does: the Planner session, the
messages, the go, a requeue, a cancel. The harness holds no database function
of its own for any of them. The only things it does beside the panel are the
ones the panel does not offer: the merge (`agentctl.merge.merge`, as
`agentctl merge` calls it), the owner's commit (git, with the owner's token),
and filing the one pre-written Task through the Planner's door.

**The account that plays the owner is the forge's admin user.** The branch
protection the bootstrap sets lets that account alone push to a default
branch and merge into it, so the seed, the owner's commits and every merge
need its token.

A protected target is refused, as for every benchmark.

## What the harness reads at run time

Nothing of a deployment is in this repository. Each value is read from the
environment when it is needed, and none is stored or logged:

| Variable | What |
|---|---|
| `PANEL_PASSWORD` | the panel's password; the `check` service already holds it |
| `BENCH_PANEL_URL` | the panel's address as the harness reaches it: inside the deployment, the Compose service `panel` and the port it listens on. It has no default |
| `FORGEJO_USER_TOKEN` | the Forgejo token of the account that plays the owner: for the merge, the owner's commits and the seed, and for every read of a project's repository (`grade`, `review-prepare`) and of its pull requests (`grade`, where a refusal's outcome is read) |
| `BENCH_OWNER_USER` | that account's name on the forge, when it is not the admin user the deployment names |
| `BENCH_OWNER_NAME`, `BENCH_OWNER_EMAIL` | the name and the address the owner's own commits are authored with. Without them the admin user's name and `FORGEJO_ADMIN_EMAIL` are used; with no address the commit is refused |
| `BENCH_HOST_ROOT` | the checkout's path on the host; `host.py` sets it, so that a Claude Code session's tree can be mounted by the Docker daemon |
| a provider's key variable | named in a usage source of the Money Guard, for example `OPENROUTER_API_KEY`; read from the env file the source names, or from the environment when the command is started inside the service with the variable set |

Export the first five in the shell that starts `host.py`: it passes them by
name and no other variable, so no value is on a command line. `host.py` also
mounts, read-only, the deployment's `providers.env` at
`/run/bench/providers.env` (a usage source names a key as `<ENV
NAME>@/run/bench/providers.env`) and the deployment's Endpoint Settings where
the builder has them, because the Planner's door reads them when a Task is
filed.

**Files you hand to a command** — the Arm's file, a message's `--text-file`,
the reviewer's `--answer` and the reviewer's file of `review-ask`, the key file a Claude Code Arm names as `env_file`
— are read inside the service, which sees the checkout and nothing else of
the host. Put them under the checkout's `bench-results/`, which git ignores,
and name them relative to the checkout (`bench-results/arms/all-cheap.yaml`).
A key file for Claude Code holds that session's key alone; never point it at
the deployment's `providers.env`.

**A wrapper sets these values from files, so that no agent handles a token.**
The person who runs a checkpoint keeps each value in a file of its own,
readable by that person alone and outside every checkout, and writes one small
script that exports them and starts `host.py`. The agents that play the owner
call the script; the token is on no command line, in no prompt and in no
answer of theirs. An example, every value a placeholder:

```bash
#!/usr/bin/env bash
# bench-drive — one harness command, with the deployment's values read from files.
set -euo pipefail
values=<a directory outside every checkout, readable by you alone>
export FORGEJO_USER_TOKEN="$(cat "$values/owner-token")"
export BENCH_OWNER_USER="$(cat "$values/owner-user")"
export BENCH_OWNER_NAME="$(cat "$values/owner-name")"
export BENCH_OWNER_EMAIL="$(cat "$values/owner-email")"
export BENCH_PANEL_URL="$(cat "$values/panel-url")"   # http://panel:<the panel's port>
exec python3 <the target's checkout>/scripts/bench/host.py <target> drive "$@"
```

An owner then runs `bench-drive merge --run cp1 --project zins --wave 1 --pull 3`
and never sees the token.

**Reading a pull request as the owner, before merging it.** Owner Policy
rule 4 asks the owner to read each pull request before its merge. That is a
command of the harness, through the same wrapper as every other one:

```bash
drive pull --run cp1 --project zins --pull 3
bench-drive pull --run cp1 --project zins --pull 3    # the same, through the wrapper
```

It prints the pull request's title and the Task it belongs to, its state,
whether it is a draft and whether it was merged, its base and head, the files
it changes with the lines added and removed in each, and its body, whole. It
reads the forge as the owner, with the owner's token from the environment,
which is on no command line and in nothing the command prints or refuses
with. It only reads: nothing is merged, changed or logged, and the Money Guard
is not asked. There is no second script beside the wrapper any more, and an
owner agent needs no permission but the wrapper's.

A draft pull request carries a Failure Report and is never merged (rule 4);
`pull` says so where it reads one, by the rule the merge tool refuses a draft
by: the forge's own field, or the title prefix of a Failure Report's pull
request.

## A run, step by step

Every command below is `python3 scripts/bench/host.py <target> drive <command>
--run <run> …` on the host, or `python3 -m scripts.bench.drive <command> …`
inside the `check` service. A run is one Arm on the suite; its directory is
`bench-results/<run>/` in the target's checkout.

**1. The Arm.** A file you write for the run, never committed
(`scripts/bench/arms.py` has every key):

```yaml
name: all-cheap
kind: squad
shape: all-cheap          # mixed, all-cheap, all-strong or custom
cheap:  {provider: <a provider of the catalog>, model: <a model id>}
strong: {provider: …, model: …}                 # for mixed and all-strong
endpoints: {planner: {provider: …, model: …}}   # single profiles, which win
holdout: false            # true: the same projects with the Holdout Suite on
docs: true                # documentation on or off; left out, the suite decides
architecture: true        # the Architecture Model on or off; likewise
```

`mixed` puts the strong model on the Planner, the test writers, the
Cross-check and the reviewer and the cheap one everywhere else; `all-cheap`
and `all-strong` put one model everywhere; `custom` names every profile
under `endpoints` itself. Each of `cheap`, `strong` and an entry of
`endpoints` holds Endpoint Settings as the panel takes them: a provider's
name, a model id, and the *name* of a key variable (`api_key_env`), never a
key.

The Arm for Claude Code alone (`kind: claude-code`) has keys of its own:

```yaml
name: claude-code
kind: claude-code
model: <a model id>                  # required
image: <the image that holds Claude Code>          # required
network: <a Docker network that reaches the provider only through the proxy>
proxy: <the proxy's address>
env_file: bench-results/<a file that holds this session's key alone>
max_usd: "3.00"           # required: the most one session may spend, its Question Round included
timeout: 3600             # the seconds one session may run, its round included; 1800 when left out
effort: high              # sent to the session; left out, no effort is sent
tools: Bash,Read,Edit,Write,Glob,Grep    # the session's tools
money: reported           # or `key`: where the sessions' money is read
user: "10001:10001"       # the user the container runs as; this when left out
bare: true                # Claude Code's `--bare`; true when left out
```

`network` left out is `none`: the session then reaches no provider at all.
`money` is `reported` (what each session reports for itself, the default) or
`key` (the key's own usage at the provider, for the open model alone).
`tools` left out gives Claude Code's file and shell tools and also web
search and web fetch; a run names its tools without those two. "Claude Code
alone, and the blind review" below says what each key does.

`docs` and `architecture` are the switch of a squad Arm: true or false, each
written into every project file of the run as `docs.enabled` and
`architecture.enabled`. "Off" leaves the seed's documentation files and its
model where they are; the squad then does not maintain them — no docs Worker
and no Model Worker — and its Workers get no Architecture Excerpt, while the
Decision Record still goes into every briefing. An Arm that names neither
keeps the suite's settings. Claude Code alone has no switch: it gets the seed
as it is, and its Arm's file refuses both keys.

`create` refuses a file with a key the harness does not know for the Arm's
kind, and Endpoint Settings under `endpoints` for a profile the repository
does not ship. The refusal names the key and every key that is known. A key
dropped without a word would let a run be paid for as one configuration and
run as another.

**2. The run and its projects.**

```bash
drive create --run cp1 --suite standing --arm bench-results/arms/all-cheap.yaml --prefix bd- --owner bench
python3 scripts/bench/host.py <target> projects cp1
drive seed  --run cp1 --project zins                # and the other four
drive grade --run cp1 --project zins --wave 1       # and the other four: 0, 0, 0, 6 and 8 points
```

`create` makes the run's directory, stores the Owner Policy in it with its
hash, and writes one finished project file per project under `projects/`:
slug `<prefix><project>`, the acceptance convention, the Protected Paths
(for `zins`, `abgleich` and `termine` the Decision Record's `DECISIONS.md`
among them, as the project files of the run of 2026-12-14 had it), the
Decision Record on where the seed holds a `DECISIONS.md`, and **documentation
and the Architecture Model written out as on or off**: as the Arm's switch
says, and where the Arm names none, as the suite's settings say — the
Standing Suite's five projects run without both, so that their numbers stay
comparable with the baseline. An Arm with `holdout: true` gets
`proof.holdout.mode: advisory`; nothing else differs between Arms, so two
Arms that differ only in the switch write project files that differ in
`docs.enabled` and `architecture.enabled` and in nothing else. The files stay
in the run's directory, and `create` says what they switch on and off and
whether the Arm or the suite decided it, or, for Claude Code alone, that it has
no switch. `host.py … projects` copies those files into the
deployment's `projects/` folder and runs `bootstrap` once, which creates the
repositories, the bot's access and the branch protection. It never writes
over a file that is there. Called again — after one file was placed by hand,
say — it writes the run's files that are missing, leaves and names the ones
that are there with the same bytes, runs `bootstrap`, and refuses before
writing anything when a file that is there differs from the run's.
`host.py <target> bootstrap` runs the target's `bootstrap` alone. Fresh
projects need a fresh prefix. `seed` pushes a project's seed to its default
branch as the owner, one commit, never forced, and only onto an empty
repository. The builder sees a new project within a minute.

**A run needs a board without projects of similar names.** On a deployment
that still holds the projects of an earlier run (`bd-zins`, …) the Planner's
list of projects is cut short, and in the first paid checkpoint it worked in
the old project of the similar name in three of five projects. So
`host.py … projects` refuses, before it writes anything, a deployment whose
`projects/` folder holds another project — one that is not retired — whose
slug is a project name of the suite or ends in `-` and that name (`c2-zins`
beside the run's `c3-zins`, not `magazins`), and names each. The slug is read
from each file's `slug:` line, as the product reads it, and a file whose name
begins with `_` is skipped, as the product skips it. Retire them first:
move their files out of the deployment's `projects/` folder and run
`host.py <target> bootstrap`, which retires a project whose file is gone.
Their repositories and Tasks stay; moving a file back and running `bootstrap`
again takes the retirement back.

The product has its own answer to the same finding, for every deployment and
not only for a benchmark: called from a Planner session, the Planner's
`list_projects` names that session's own project first and says at the top of
its answer which project it is (`session_project`); the other projects follow
in slug order. In slug order alone, an older project of a similar name stood
before the session's own, and the Planner planned into it. The refusal above
stays: a board without such projects is still the cleaner run.

**Grade every fresh project once, right after its seed.** It is the first
step of every run and it is free: it exercises the clone, the Sandbox and
the checkers without a model. The seeds must give 0 points for `zins`,
`abgleich` and `termine`, 6 of 31 for `ledger-fix` and 8 of 10 for
`ledger-refactor`. Any other number means the deployment is not ready to
measure anything. In a suite that counts Solved Orders, grade every Wave of
every project in this way: each such grade is that Order's start, and none
may read as solved (see "A grade made before the Order was given is the
start").

**3. A paid step.** Nothing that can spend is done without one:

```bash
drive step-open --run cp1 --step checkpoint-1 \
    --go-by "<who gave the go>" --go-at <when, ISO 8601> --go-note "<the request's words>" \
    --cap openrouter=8 --source openrouter=openrouter-key:OPENROUTER_API_KEY@/run/bench/providers.env \
    --allowance openrouter=1.20          # room for what is in flight; 15 % of the cap when left out
drive arm --run cp1                        # the Arm's Endpoint Settings, each with its Capability Probe
…
drive step-close --run cp1
```

See "The Money Guard" below. A cap is named by the provider's name in the
Arm (`openrouter`, `anthropic-native`, …), and a step that leaves a provider
the Arm spends at without a cap is refused. `arm` saves the Arm's Endpoint
Settings through the panel; a profile whose probe fails is named and is a
result. `step-close` is refused while Tasks of the run are queued or running,
because they would go on spending with no step open.

**4. A Wave**, for each project:

```bash
drive commit --run cp1 --project zins --wave 2      # only where the Wave begins with the owner's commit
drive order  --run cp1 --project zins --wave 1
drive watch  --run cp1 --project zins --wave 1      # returns when something waits for the owner
drive events --run cp1 --project zins --wave 1      # read what the Planner said; --after <n> from event n on
drive plan   --run cp1 --project zins --wave 1      # the plan's Tasks and their states
drive answer --run cp1 --project zins --wave 1 --text "…"
drive yes    --run cp1 --project zins --wave 1 --text "…"
drive continue --run cp1 --project zins --wave 1    # sends "continue"; --text sends your own words
drive say    --run cp1 --project zins --wave 1 --text "…"   # any other message; --kind carry-failure
drive approve-protected --run cp1 --project zins --wave 1 --task 11 --path pyproject.toml --path conftest.py
drive go     --run cp1 --project zins --wave 1
drive pull   --run cp1 --project zins --pull 3      # read it, before its merge
drive merge  --run cp1 --project zins --wave 1 --pull 3
drive requeue --run cp1 --project zins --wave 1 --task 12
drive replan  --run cp1 --project zins --wave 1 --task 12   # --text: the words carried where the product has no re-plan
drive cancel  --run cp1 --project zins --wave 1 --task 14   # one Task, to tidy the board
drive stop    --run cp1 --project zins --wave 1 --task 13   # a Stop Request for one running Task
drive archive --run cp1 --project zins --wave 1     # end a live session that loops or went quiet
drive reorder --run cp1 --project zins --wave 1     # only after a Planner session that died
drive cancel-plan --run cp1 --project zins --wave 1
drive give-up --run cp1 --project zins --wave 1 --cause "matrix, three times at the same test"
drive incomplete --run cp1 --project zins --wave 1 --cause "the requeue of Task 12 was blocked"
drive grade  --run cp1 --project zins --wave 1      # before the next Wave's commit
```

`watch` prints the plan's Tasks whenever one changes state and returns with
one line per thing that waits: a question or a reply of the Planner, drafts
that wait for the go, a pull request that waits for its merge, a failed Task
(one already handed to the Planner with `replan` is not named again), a
Stalled Task, a finished plan, the Money Guard's stop or halt — a provider's
answer that the account is empty among its causes — or the end of
`--max-seconds` (1500 by default). It reads the plan every `--poll` seconds
(20 by default). A reply of the Planner counts as its last word only when the
Planner's harness recorded that it called no tool; a message sent while a
turn still runs is not sent and not logged. `plan` lists the plan's Tasks.

What `watch` says, in more detail:

- **How the Planner's turn ended**: the Planner answered (or its answer was
  cut off at the output limit, which is said), asked a question,
  ended in an error (the error's words follow), reached its step limit or its
  time limit, or was stopped. A turn that reached its step limit with three
  or more refused calls of one tool, whatever words the refusals had, has
  looped, and is named so: the tool, how many times and in how many wordings,
  and its last refusal word for word. Where two tools were refused as often,
  the one refused last is named and the other beside it. The Owner Policy
  says what the owner does then (rule 8). `events` ends with the same lines.
- **What is shortened where.** `watch` gives an error's text on one line of
  at most 400 characters; the refusal of a looping turn it gives whole.
  `events` prints every event's payload in full, and the Planner's answer and
  a looping turn's refusal in full as well: quote a refusal from there or
  from `watch`, never from a shortened error line.
- **A turn that has gone quiet.** When the Planner's turn has begun and not
  ended, its session has produced no event for `--quiet-seconds` (600 by
  default: twice the model client's default request timeout, so one slow
  request alone does not trip it) and no Task of the plan is claimed or
  building, `watch` returns and says what it saw: no event for that long and
  no recorded end. That does not prove that nothing runs: an endpoint may be
  allowed a request of more than 300 s, and the model client retries a busy
  endpoint without writing a session event. Read the session with `events`;
  if the turn is dead, `archive` ends it and `reorder` gives the Order again.
- **Drafts wait for the go** once the Planner's turn has ended — and always in
  a session no turn was ever asked of, which is where the harness files the
  pre-written Task of Wave 2 of `ledger-refactor`.
- **A pull request the owner has merged is not named again.** The product
  settles a merged Task from `reviewing` to `done` some seconds after the
  merge (10 to 60 s were seen). `watch` reads the merges from the Action Log:
  every merge of the run goes through `merge`, so the log knows each one at
  once and no read of the forge is needed. A merge the forge refused is no
  merge there, and its pull request is named again.

**Keep a watcher running whenever Tasks of the run are queued or running.**
The Money Guard reads the providers' figures at the owner's actions, when a
Task of a watched plan ends, and every `--read-every` seconds (60 by default)
while `watch` waits. Tasks nobody watches spend without a reading until the
next owner action. `watch` refuses when no step is open.

`answer` goes to the question the Planner asked through its question tool,
and is refused when none is open. What the Planner asked in plain text is
answered with `yes`, when it proposed Tasks, or with `say`. `yes` and
`continue` are both a message to the Planner, and so is `say`: the harness
sends the text as it is and logs the kind of the command the owner chose —
for `say` the kind `message`, or `carry-failure` with `--kind carry-failure`
when the owner carries a failure to the Planner in its own words.
Nothing in the harness tells a yes from a "continue" by its words. Every
message needs a text (`--text` or `--text-file`) but one: `continue` given no
text sends the fixed word `continue` — what the Planner's harness itself tells
the human to say for the next turn — and its line keeps the kind `continue`
and records `"fixed_text": "continue"` in its detail.

`approve-protected` approves one Task of type `protected` by itself, saying
back the Protected Paths the Task view names. A plan's approval, and so
`go`, refuses a plan that holds such a draft, and three of the five projects
are new builds whose `pyproject.toml` and `conftest.py` are protected by
default. It is logged as overhead with a kind of its own; whether it is a
decision in the sense of the targets is Thomas' to say.

`reorder` gives the Wave's Order once more in a new session when the first
session ended in an error or was archived. It is overhead — starting a tool
again — and the report lists it. A session that is alive but useless — a
Planner that repeats one refused call turn after turn, or a turn that went
quiet — is ended first with `archive`: the panel's own route
(`POST /tph/sessions/<id>/archive`, with the panel's login), which also stops
a turn that still runs. It is overhead with a kind of its own, `archive`,
spends nothing, and is refused for a session archived already and for a Wave
that is a pre-written Task. The Owner Policy (rule 8) says when the owner
does it.

After `archive` and `reorder` the plan is every session the run started for
it, and the Tasks the first session filed stay the plan's: `plan` lists them,
`merge` takes their pull requests, and `cancel-plan` and `give-up` end them —
the product's cancel of a plan is asked once per session, the archived one
included, and the harness's own step stands in per session where the product
has none; it is still one line. `go`, the messages and `answer` are the last
session's. `watch` and the report read every session too.

`cancel` cancels one Task and `stop` files a Stop Request for one running
Task; both only tidy the board and are overhead. A plan is ended with
`cancel-plan` or `give-up`.

Every command also takes `--results <directory>`, where the runs'
directories lie; it is the checkout's `bench-results/` when left out.

**Exit codes** of every command: 0 done; 1 the product refused the action,
and the logged line says why; 2 the harness refused before acting, and
nothing was logged; 3 the Money Guard stopped or halted the step; 4 the
harness itself failed, with one line that says how — nothing is then assumed
done.

Grade a Wave when it has ended and before the next Wave's commit: the hidden
checks run on the default branch as it stands then.

**The five projects may run side by side.** Their Waves do not depend on
each other, so an owner — or one owner agent per project — may give all five
Orders and keep one `watch` per plan running at once; only the Waves of one
project run in order. The Money Guard serves them all from one step: its
file is locked per reading, and every reading counts the whole provider.
What that does to the numbers: the time totals of an Arm count a moment
once, however many plans ran in it; but a plan's own provider figure — what
the provider's usage rose by between that plan's first and last reading —
then holds what the other plans spent meanwhile. The report marks such
figures as overlapping and never adds them up; the five per-plan figures of
the first paid checkpoint added up to more than its step spent. The cost of
the run is the step's own figure (before, after, spent), which the report
gives first.

**5. The report.**

```bash
drive report --run cp1 [--beside <another run> …]
```

writes `report.json` and `report.md` into the run's directory. A run that was
created for a suite's Chain alone is reported with the Chain's Orders and no
other; beside a run of the whole suite, the Orders it does not hold read "not
in this run".

## The owner's actions and the Action Log

Each command that acts writes one line to `actions.jsonl` with its kind and
its group:

| Group | Kinds |
|---|---|
| decision | `order` (the session and its first message are one), `yes`, `answer`, `go`, `merge`, `requeue`, `replan`, `go-replacement`, `cancel-plan`, `commit` |
| overhead | `continue`, `carry-failure`, `message`, `cancel`, `stop`, `reorder`, `archive`, `approve-protected` |
| setup, guard, mark (in neither sum) | `seed`, `arm`; `halt`, `resume`; `incomplete` |

The targets the report holds a run to: overhead 0, each overhead action being
a defect to file; and a clean plan of N merged Tasks costs exactly 3 + N
decisions (the Order, yes, go, N merges), with two more for each failed Task
Execution. Answers to the Planner's questions and the owner's own commit are
decisions too. They are counted beside the target and not in it, so a plan
reads "3 + N, and 1 owner's commit", and the report says whether the plan
met its target exactly, was over it or under it. A line the product refused
is counted too, and named as refused.

**An action uses what the deployed product offers, and the line says so.**
The product changes from one benchmark to the next. `via` begins with
`product:` when the action was one request to a route of the product, and
with `harness:` when a step of the harness stood in:

| Action | With the product's own route | Without it |
|---|---|---|
| `go` | one request, naming every draft's Specification hash | approve by hash, then release, in one step; still one decision |
| `replan` | the product's action; a decision | the failure is carried to the Task's Planner session as a message, logged as `carry-failure`, overhead |
| `cancel-plan` | one request | every parked, queued or failed Task cancelled, a Stop Request for every running one; Tasks with a pull request are left and named |

A go on a plan that holds a Replacement — a parked Task that names the Task
it replaces — is logged as `go-replacement`: the product's release ends the
replaced Task and moves its dependents in the same action.
`give-up` is `cancel-plan` with its cause recorded. The line of either names
the Tasks it `cancelled` — a failed Task among them, whose draft pull request
its cancel closes — the running ones it `stopped`, and under `left` only the
Tasks left as they are because a ready pull request of theirs waits for the
owner's merge. An empty `left` says that no such pull request was there, not
that no draft pull request was.

Every line about a plan carries the plan's Planner session, the lines of a
merge, a requeue, a cancel, a stop and a single approval included. The one
line without a session is the owner's `commit`: it begins the Wave, before
the Wave's session exists. The mark `incomplete` carries none either; it is
no owner action.

The routes are looked for at the paths in `ROUTES` of
`scripts/bench/owner.py`: go (`POST /api/planning/sessions/<id>/go`) and
cancel-plan (`POST /api/planning/sessions/<id>/cancel`, whose answer names the
Tasks it cancelled, stopped and left) are the panel's own; a path the panel's
router does not know answers 404 and the harness's step is used. A package that adds one of these actions to
the product under another path changes `ROUTES`, or a run names the path in
its `run.json` under `routes`.

**The merge** is one pull request per command: `scripts/bench/merge_step.py`
calls the human's own merge tool, `agentctl.merge.merge`, behind its guard,
with the owner's token. A forge that is busy right after another merge is
asked again a few times for the same pull request. There is no command that
merges a plan, and the product has none either.

**The Owner Policy** (`scripts/bench/OWNER-POLICY.md`) is copied into the
run's directory by `create`, and its sha256 is in `run.json` and in the
report. Every action first checks that the stored copy is unchanged. A change
to the policy's text between two runs changes its hash; that is expected, and
the report names the hash each run was held to. The
policy's countable rules are enforced: a second requeue of a Task is refused,
and so is a third re-plan of a Task's line — the Task and every Replacement
that replaces it or a Task of the line, whatever gate each failed at. The line is
read from the `replaces` each Replacement names. The Planner's prompt tells it
to name the Task it re-cuts, but no filing call requires it: a re-cut filed
without it starts a line of its own, which the harness counts from nought, and
the owner holds rule 6 for it by its own count. A
re-plan is counted when the product's own re-plan was granted, or when the
failure was carried to the Planner by hand in its place; one the product
refused re-planned nothing. A link of a Chain after a first link that was
given up is refused (see "The Chain, link by link"). What the policy forbids
outright — weakening a gate, writing a test, raising a limit, approving a
proposal — the harness has no command for.

**An Order marked incomplete.** The Owner Policy makes an Order incomplete
when a command it asks of the owner was blocked — the owner agent's own
session refused to run it, or the harness failed and the action was not done
— and when the Money Guard stops or halts the step while the Order is in
work. `incomplete` records that: one line of kind `incomplete`, in the group
`mark`, with the cause the owner names (`--cause`, required). It is no owner
action and is in neither sum, it spends nothing and asks neither the panel
nor the Money Guard, so it can be given while a step is stopped; it is
refused a second time for the same Order. The Order stays as it is and may
still be graded, but the report shows it as incomplete with its cause: it is
not solved, and no refusal in it counts as met — where Solved Orders are
counted its outcomes read "incomplete", and where points are counted its
Expected Refusals read "no (the Order is incomplete)". The owner section of
the report lists every such Order. A blocked owner command never counts as a
met refusal; before this mark, a requeue the owner agent's permissions blocked
left a Task failed and read as a refusal that was met.

## The Money Guard

A step is opened with the go it runs under (who, when, the request's words)
and a cap in USD per provider, and each provider with a cap needs at least one
usage source:

| Source | The figure |
|---|---|
| `openrouter-key:<ENV NAME>[@<env file>]` | the key's own usage at OpenRouter, from the key's usage endpoint |
| `openrouter-credits:<ENV NAME>[@<env file>]` | the usage of the whole OpenRouter account the key belongs to, every key's, from the account's credit endpoint |
| `queue` | the tokens the queue recorded for the run's projects, Workers and Planner, of the models the Arm uses at that provider, priced with `config/prices.yaml` |
| `claude-code` | what each Claude Code session of the run reported for itself |

A provider's figure is the sum of its sources. A `queue` source counts
exactly the models the Arm uses at the provider it stands under: `step-open`
fills them in, or compares a list you give (`queue:<model>,<model>`) with
them, and refuses the step when a model is left out, misspelt or has no
price — a model the guard cannot price would be counted as nothing. A cap
that is to hold Claude Code sessions needs the `claude-code` source: a
session, the reviewer's included, is started only under a cap that counts
it and has room for the most it may spend (`max_usd`). The Arm of the open
model alone (`money: key`) is the exception: its cap needs a source that
reads its key — `openrouter-key` or `openrouter-credits` — and `step-open`
refuses a `claude-code` source for it, because Claude Code prices a model it
does not know like one of its own.

The account's figure (`openrouter-credits`) counts what every key of the
account spends, so its rise over a step is never less than what the run's
key spent, and more when another key spends meanwhile. It also reads what the
key's own route cannot: the account's credit. The key's route answers the
key's limit and budgets, and an account whose credit is spent before the
key's limit reads as full there. A provider is counted by one of the two
sources, never by both: the account's figure holds the key's, and their sum
would count it twice.

The figures are read before the step, before every action that can spend,
when `watch` starts, after every Task it sees end and every `--read-every`
seconds while it waits (60 by default), before and after every Claude Code
session — and every 30 seconds while a session of the open model alone runs
— and after the step; each reading is a line of `usage.jsonl`. The
reading on an interval is there because a provider posts its figure in lumps
and a Task can run for many minutes: in the first paid checkpoint the gaps
between readings were up to 401 s, and one rise between two readings was
0.91 USD. A reading costs nothing: an `openrouter-key` source asks the key's
own usage route, which is not billed; a `queue` source reads the queue's own
tables; a `claude-code` source reads the run's files.

A reading can also be asked for by hand:

```bash
drive guard --run cp1
```

reads every figure of the open step once and prints what each provider has
spent, whether the step is stopped and whether a provider answered that its
account is empty. Such a reading counts like any other: at a cap, or on an
empty account, it stops or halts the step there and exits with 3.

**At the cap the step is stopped — with room for what is in flight.** A
provider's figure is read after the spending, and a Planner turn or a
Worker's attempt may still run when the figure reaches the cap: in the first
paid checkpoint a step stopped at 8.0027 USD of a cap of 8 and closed at
8.0458. So every cap has an **allowance**, and the step stops when what is
spent plus the allowance reaches the cap. Give it at the go with
`--allowance <provider>=<USD>`; without one it is 15 % of the cap (1.20 USD on
a cap of 8). The step records each allowance and how it was set
(`allowances`, `allowance_set` in `money.json`), and the report names both. A
closed step that still spent more than its cap is named in the report with
the overrun in words.

The default is sized from one record, that of the first paid checkpoint: the
largest rise of the figure between two readings was 0.91 USD of a cap of 8
(11.4 %), and a Planner turn in flight added 0.0458 after the stop. **The
allowance does not bound a step.** A provider that posts its figure later, or
in larger lumps, can still close a step above its cap. Whoever must never
exceed a figure opens the step with a cap below that figure.

A Claude Code session's room is the cap less what is spent, not narrowed by
the allowance: each session is held by its own `max_usd`, which must fit in
that room before it starts. A step that counts only Claude Code sessions may
therefore be opened with `--allowance <provider>=0`.

A session is counted only once it has reported, and sessions of one run may
run side by side. So the room is also less what every session that runs now
may still spend: its `max_usd`, what is left of it for a Question Round, the
reviewer's `max_usd` for the reviewer's session. That figure is written into
the session's mark under `claude-code/running/` when the guard lets it start,
and it is held against every other session, round and reviewer's session of
the run until the session's result is recorded and the mark is taken away.
Five sessions of 3.00 USD each, started side by side under a cap of 13, are
therefore no longer all let start: the fifth finds 12 USD held and 1 USD of
room. One that is refused says so in one sentence, with what holds the room
and the marks. A mark an ended harness left holds its room until it is removed
by hand, since its container may still spend.

When the step is stopped, every project of the run is paused in the builder's
control row, a running Planner turn is stopped, every further action that can
spend is refused with exit code 3, and the report says so. Nothing is
cancelled. A new step — a new go, a new cap — resumes the projects.

**A figure that cannot be read halts the step.** An action that can spend is
refused while its figure cannot be read. When `watch` cannot read a figure
twice in a row, the step is marked halted with the reason and the run's
projects are paused. From then on nothing spends until

```bash
drive resume --run cp1
```

has read every figure again and found each under its cap; it then sets the
projects running. A figure that reads at its cap stops the step instead. A
halted step can also be closed with `step-close`, with what could not be
read written down; the projects then stay paused until the next step opens,
which needs figures that read. The guard never assumes that nothing was
spent.

**A provider that answers that the account is empty halts the step too.** A
cap does not see the account behind it. In the mixed run of 2026-12-17 the
strong model's account ran out of credit at 19.15 USD of a cap of 55, every
request to that provider failed from then on, and work that could not
succeed went on starting. So the guard reads the providers' own answers:

- `watch` reads the last finished attempt of each Task of the plan, when it
  failed at the gate `infra` or `config`, and the error that ended the
  Planner's turn. These are the places where the product writes what an
  endpoint answered; a test or a model that says the same words is not read.
- It looks for the words a provider uses for an account or a key with no
  money left: Anthropic's "credit balance is too low", as it answered in that
  run, and OpenRouter's insufficient credits (HTTP 402) and its spent budget
  or key limit (HTTP 403, "Budget limit exceeded"), as OpenRouter's public
  error reference names them. OpenRouter's 402 for money still in flight is
  not one of them: its limits reference calls it a wait (the reason
  `in_flight_budget_exhausted`, the source `openrouter_in_flight_budget`), so
  it halts nothing, even when the product has kept only the first 300
  characters of it.
- The `openrouter-key` source reads the same from the key's own answer:
  nothing left of the key's limit or of its budget.

Then the step is halted as for a figure that cannot be read. The halt names
where the answer was met and the provider's words; the run's projects are
paused, a running Planner turn is stopped, every action that can spend is
refused with exit code 3, and the report names the cause. Nothing is
cancelled, and the step can be closed and graded as it stands. A step is not
opened on a key that answers that nothing is left. Top the account up (or,
when the provider's words name a spent limit of the key or a spent budget,
raise it or wait until it resets), then `drive resume`: it goes on when every figure reads under its cap and no
reading still says that the account is empty. An answer met before the step
was opened or last resumed halts nothing again.

A Claude Code session that ended because its provider answered that the
account is empty halts the step too: the session's transcript says so in an
error the session ended with — the kind of error Claude Code gives its last
assistant message (`billing_error`, which it gives Anthropic's "Credit balance
is too low") or the text of a last result that is an error, with the
provider's words above or OpenRouter's `API Error: 402`. What the model wrote
is never read for it. Such a session is not counted as the Order's attempt:
its transcript is kept as `<project>-w<wave>.transcript.jsonl.empty-<n>`,
nothing else of it is recorded, its tree is put back as it was before it, and
the Order can be given again after `resume`. These words are read from Claude
Code's own text (version 2.1.311); no transcript of a session that met an
empty account was at hand.

What the guard cannot do: it records the go it is told and cannot verify it,
and a Planner turn that is running when a step is closed is not waited for.

The actions that can spend are the Order and a second Order, every message
and answer to the Planner, go, a requeue, re-plan, saving the Arm's Endpoint
Settings (each save is a Capability Probe) and a merge, because a merge lets
the Tasks it blocked start. Cancelling, stopping, an approval, the owner's
commit, grading and the report cost nothing and are never refused by the
guard.

A Worker that is running when the step stops finishes its attempt, and a
Planner turn ends at its next step: the allowance is there for them, and the
report shows by how much a step overran when they cost more.

## Claude Code alone, and the blind review

```bash
drive claude-code    --run cc1 --project zins --wave 1
drive question-round --run cc1 --project zins --wave 1 --text-file bench-results/answer.txt
drive grade          --run cc1 --project zins --wave 1
```

One fresh, non-interactive session per Order, with the suite's Order for this
Arm, in a container that gets the Arm's tree and a home directory and nothing
else. Wave 2 starts from the tree Wave 1 left, with the owner's change written
in. The session's cost is what it reported for itself (on the open model
alone it is an estimate, see "The open model alone"). A session that was
ended before it reported anything is counted with its whole `max_usd` and
marked as an estimate, in its result and in the report; one that never
started is not recorded and can be started again — for a later Wave, from the
owner's change already written, with the tree put back as the history holds
it. The tree a session left is a model's output: a link or a special file in
it refuses the next session on it.

**What runs, runs alone on its tree.** A session and a Question Round are
marked as running from before they touch the tree until they have ended, in
`claude-code/running/<project>.json`. While a project is so marked, the
harness starts nothing else on its tree — not the next Wave's or link's
session, not a Question Round, not a second one — and does not grade it from
the tree. The Waves of different projects may still run side by side, except
in the Arm of the open model alone (below). A mark is taken away when what it
marks has ended or failed with an error. A harness that was interrupted while
its session ran leaves the mark, because the session's container may still
run: the refusal names the container, and once `docker ps` shows that it is
gone, the mark is removed by hand and the Order given again.

**The tree has a history of its own.** The tree is a git repository whose
first commit is the seed. After each session the harness commits what the
session left as one commit (by "the coding agent"), and the owner's change
that begins a later Wave as one of the owner's, so that every Order's change
can be read, and graded, apart; a session that changed nothing still has its
commit. The session sees a clean tree whose log is every Order before it. The
history itself is a bare repository beside the run's trees,
`claude-code/history/<project>.git`, which no session ever sees: before each
session the tree gets a fresh `.git` made from it, and whatever the session
before left in `.git` is removed unread. The harness never runs git in the
tree. It writes each commit from the tree's regular files, their blobs
itself, so a hook, a configuration, a filter, an attribute, an alternate or a
nested repository a session planted is never run or followed; a name git
keeps for itself (`.git`, in any case) is left out. A tree that holds a link
or a special file is not committed — its result says so — and refuses the
next session as before. Each session's result names its commit (`commit`).

**A link of a Chain is stored.** After a link's session, and after its
Question Round, the harness stores the tree as it stands, without its history,
as `claude-code/links/<project>-w<link>/`, which is where the grader reads it:
for the hidden checks of the later links, and for the link's own grade. A
link of a coding agent alone is therefore always graded from that stored
tree, also while the next link's session is changing the Arm's own tree, and
its grade names the link's commit. The next link is refused while the grade
of the link before it is of what that link's session left and its question
round changed it since: grade it again, then give the next link.

**One Question Round.** A session may end by asking something. The owner can
resume that session once, with a text:

```bash
drive question-round --run cc1 --project zins --wave 1 --text "…"   # or --text-file
```

The round is the same session — the same home directory and Claude Code's
`--resume`, in a second container on the same tree — not a new one. It is
refused when the Order had its round, when there is no finished session (none
ran, or it ended before it reported), when the next Wave or link was given
since, while a session or a round of the project runs, and when nothing is left of the session's limits — `max_usd` less what
the session spent, `timeout` less the seconds it ran — or when the step's cap
has no room for what is left. The round runs within what is left of both; for
an Arm whose money is what its sessions report, Claude Code's own limit is set
to what is left, since Claude Code counts a resumed session's limit from the
resumption on. What the final message asked, whole, and the answer are stored
in `claude-code/<project>-w<wave>.round.json` and stand in the Action Log as
one `answer`, a decision; the round's transcript is
`<project>-w<wave>.round.transcript.jsonl`. Claude Code's figures of a resumed
session go on from the session's total, so the round's own cost is what was
added to it, and the report shows the Order's cost and time with its round.
A round that changed the tree has a commit of its own; one that changed
nothing has none. Where a conflict was named is read from both final
messages. A round that ended because the account was empty halts the step
and is not the round: nothing of it is recorded and the tree is put back.
The session's home, though, keeps what Claude Code saved of the resumed
attempt, so a round given again after `resume` continues from a transcript
that holds the first answer and the provider's refusal.

The harness does not judge whether a final message asks something, and it
writes no answer: the owner does, by the Owner Policy, which says when a round
is given and with which words (rule 13): only when the final message asks
something, once for an Order, and with the policy's fixed sentence about a
contradiction or the asked lines of the Order's Answer Sheet, and nothing
else; a question neither covers gets no answer, and a message none of whose
questions is covered gets no round. The Order's frame for a coding agent alone
(`frames.claude-code`) says that one round of questions is possible: a frame
that says nobody answers would leave the round unused, or unfair. The
Standing Suite's own texts for this Arm say that nobody answers questions.

**The limits of one session.** `max_usd` and `timeout` hold one session, its
Question Round included, and are equal in every pass of a run. A session that
ended at one of them is marked so — in its result (`limit`: `usd` or `time`)
and in the report, beside its cost and below the table of Orders — and is
committed and graded on what it left, like any other.

**The open model alone.** Claude Code also runs on the open model, with no
squad around it, through the provider's Anthropic-compatible address. The key
file then sets `ANTHROPIC_BASE_URL` to that address, `ANTHROPIC_AUTH_TOKEN` to
the provider's key, an empty `ANTHROPIC_API_KEY`, and the model's id also as
`ANTHROPIC_DEFAULT_HAIKU_MODEL` and `ANTHROPIC_SMALL_FAST_MODEL`, so that no
background request goes to another model; a trial of 2026-12-22 found tool
calls, edits and a resumed session to work so. The key file, like the Arm's
file, is never committed. The Arm says `money: key`:

- Claude Code prices a model it does not know like one of its own — in the
  trial it reported 0.0109 USD for a session that cost about 0.0002 USD at the
  provider's list price. The Arm's money is therefore the key's own usage
  (`openrouter-key` or `openrouter-credits`), never what a session reports,
  and Claude Code's own budget limit is not passed: it would end a session at
  a fraction of its limit.
- The harness holds `max_usd` itself: it reads the key's figure through the
  Money Guard every 30 seconds while the session runs, and ends the session
  when the figure rose by `max_usd` (`limit: usd`), when the step stopped at
  its cap or was halted (`cap`), or when the figure could not be read twice in
  a row (`unread`).
- The key posts its usage late and in lumps. A session's own cost is
  therefore an estimate from its token counts (input, output, cache read and
  write, from Claude Code's `modelUsage`) at the price of
  `config/prices.yaml`, always marked as an estimate; the report shows it
  beside what Claude Code reported, which is counted nowhere, and what the
  key's figure rose by while the session ran. The step's own figure, before
  and after, is the cost of the Arm.
- **Its sessions run one at a time.** The key's figure counts every session
  that spends with the key, so a session's limit held from that figure is the
  session's own only while no other session of the Arm runs: beside four
  others, a session would be ended at a fraction of its limit and marked as
  ended at it. The harness therefore starts no session and no Question Round
  of this Arm while another of the same run runs, whatever its project
  (`claude-code/running/the-key.json`); the projects of this Arm do not run
  side by side. With `openrouter-credits` the figure counts every key of the
  account, so nothing else may spend from the account while the Arm runs.
- `drive cost-check --run … --project … --wave …` puts one session's figures
  side by side once more: the estimate, what Claude Code reported, and what
  the Money Guard's figure rose by from the session's first reading to a
  reading made now. That rise is the session's cost only when nothing else
  spent with the key in between. The reading it makes is a reading of the
  Money Guard like any other: when it finds the step at its cap, the step
  stops there.

The session's tools are the Arm's `tools`; for the run they are given without
web search and web fetch. The session's container reaches its provider only
through the Arm's network and proxy, which the deployment provides and which
let the two providers' hosts pass and nothing else. Requests to
`127.0.0.1`, `localhost` and `::1` bypass the proxy, so that the agent can
reach a server it started in its own container and test it.

```bash
drive review-prepare --run cp1 --beside cc1 --seed <a number>
drive review-session --run cp1 --arm bench-results/arms/reviewer.yaml
drive review-score   --run cp1
```

`review-prepare` copies each project's two repositories to
`review/trees/<project>/R1` and `R2`, in an order drawn from the seed, without
their history and without any link, and writes the key beside that directory.
`review-session` is the reviewer: one Claude Code session of the Arm you name,
with the suite's review prompt, on the trees alone, mounted read-only. It is
guarded and counted like every other session, and its answer is stored as
`review/answer.json`. `review-score` sums each Arm's marks through the key
(`--answer` names another answer file). The blind review uses the review
prompt of the run of 2026-12-14 (seven criteria, 175 points), which grew out
of a rubric of 2026-12-09 that is kept with that run's unversioned material.

### The blind review of a Chain

A suite with a Chain and a `review` file has a second blind review. It reads
the **End State** of the Chain of every Arm — for a squad the default branch
at the commit its last graded link was graded at, cloned as the owner; for a
coding agent alone the tree stored for its last graded link — and it is made
by a model that is no Arm, reached through an OpenAI-compatible provider with
the product's own client, outside a Worker's loop and with no Sandbox.

```bash
drive review-prepare --chain --run m1 --beside q1 --beside c1 … --seed <a number>
drive review-ask     --run m1 --pass 1 --reviewer bench-results/arms/reviewer.yaml --max-tokens 300000
drive review-ask     --run m1 --pass 2 --reviewer bench-results/arms/reviewer.yaml --max-tokens 300000
drive review-score   --chain --run m1
```

`review-prepare --chain` takes one run per Arm (`--beside` once for each run
but the first) and writes `chain-review/` in the first run's directory. Each
of the two passes is one prompt, `pass-<n>.prompt.json`: the harness's own
frame with the suite's review prompt, its criteria and its Prepared
Statements, then the seed once, and per End State its changes against the seed
— a unified diff per file, read from the tree's regular files without its
history and without following a link — and its documentation as it stands
there: every Documentation Unit and the Architecture Model, whole. Whole trees
are not shown. The End States carry the labels `E1`, `E2`, … in an order drawn
from the seed number; the second pass shows them in the reverse order of the
first. The key — which label is which Arm in each pass, and which run, link,
commit and models stand behind each Arm — is `chain-review/key.json`, beside
the prompts and in none of them; the review file is copied beside it. The
command prints each prompt's size: its sha256, its characters and the
estimated tokens (JSON characters divided by four, the over-estimate the
product's own loop uses).

`review-ask` sends one pass. Before anything else it counts the prompt and
refuses one above `--max-tokens`. It refuses a reviewer whose model is a model
of an Arm the key names. It is guarded by the Money Guard: the step must
allow spending, and the cap that reads the key's own usage (`openrouter-key`
or `openrouter-credits`) must have the reviewer's `max_usd` left, or the call
is not made. The key's figure is read before and after the call. The request
is stored before it is sent (`pass-<n>.request.json`: the reviewer as the
run's files record it, the prompt's size, the parameters the client sends and
the messages), the answer as it came after it (`pass-<n>.answer.txt`, and the
model's reasoning in `pass-<n>.reasoning.txt` where it gave any), and the
call's record in `pass-<n>.call.json`: the reviewer, the prompt's size, tokens
in and out, how the answer ended, the seconds, the rise of the key's figure,
or the error the endpoint answered. A pass is asked once. `--again <reason>`
asks it again on the decision of the person who runs the review: the earlier
files are kept as `pass-<n>.attempt-<k>.*` and the reason is recorded. The
client itself sends a request again, up to three times, when the endpoint did
not answer it (unreachable, 5xx or 429); the key's figure counts what that
cost.

`review-score --chain` reads each pass's answer as it came and writes
`chain-review/scores.json`. An answer of another shape scores its pass as
nothing, with the reason; it is never mended by hand. Each Arm's marks are
summed through the key per pass and for both passes together, and its
Prepared Statements are counted by verdict. The report (`drive report`)
shows both passes side by side, names the reviewer's model as the call's
record holds it, and says what it was told: each prompt's sha256, characters
and estimated tokens.

**The reviewer's file** is given at run time like an Arm and is never
committed. It holds Endpoint Settings of the product's own shape, checked by
the product's one validation, and two keys of its own:

    name: blind-review
    provider: openrouter          # an OpenAI-compatible provider of the catalog
    model: <a model id>           # no model of an Arm under review
    api_key_env: OPENROUTER_API_KEY
    env_file: /run/bench/providers.env   # where the key is set, when the
                                         # environment does not set it
    max_output: 32000             # the most it may write in its answer
    reasoning: high               # left out: none is sent
    request_timeout: 1800         # seconds one call may wait; 1800 when left out
    base_url: <an address>        # left out: the provider's own
    max_usd: "2.50"               # the most one call may spend; the cap must
                                  # have that much left

The key is read before anything is asked, as the Money Guard reads a key, and
a key that cannot be read refuses the call before it spends.

**The review file** names three keys, and nothing else:

    prompt: |
      <the review prompt's text>
    criteria:
      - id: <an id: lower-case letters, digits, hyphens, underscores>
        text: <what the criterion asks>
    statements:
      - id: <an id>
        text: <a statement about the documentation>

Every criterion is marked 1 to 5 for every End State. A Prepared Statement is
a sentence about the documentation, written before the run: the reviewer
judges for each End State whether the documentation as it stands there agrees
with the code as it stands there — a fresh Stamp says nothing about the text.

**The answer** the frame asks for is one JSON object and nothing around it,
or one ```` ```json ```` block that is all of the answer:

    {"E1": {"marks": {"<criterion>": {"mark": 4, "reason": "<one sentence>"}, …},
            "statements": {"<statement>": {"verdict": "agrees", "reason": "<one sentence>"}, …}},
     "E2": …}

A mark is a whole number from 1 to 5, a verdict `agrees` or `disagrees`, and
every reason a sentence that is not empty. An answer that leaves out a label,
a criterion or a statement, or has text before or after the object, does not
fit.

## What the report holds

Per Arm, project and Wave, from the queue's own tables and the Action Log
(`scripts/bench/facts.py`):

| Measure | From |
|---|---|
| Hidden checks, and whether an Expected Refusal was met | the grades; `tasks`, `attempts`, `planner_events` for who named the contradicted test — a Task's hint "possible Specification problem" names the tests it rests on |
| Owner actions by kind, decisions and overhead apart, per plan, beside the target | the Action Log |
| The Planner: its plain-reply notices, its retried replies, its filing calls and the share of them the board refused | `planner_events` (notices by `cause`, `tool_call` rows), `planner.tool_refused` events |
| The first filing of a rule that is replaced: for each Wave the suite marks `replaces_rule` (Wave 2 of `zins`, `abgleich` and `termine`), how many of the code Tasks the Planner filed it filed as `change` when it first filed them, and their share. The type counted is the one the call that created the Task gave it, so a later `update_parked_task` that changed the type does not count; `tasks.task_type` holds only the type now, and the first Specification version only the type at the first approval. A Task that no filing call of the plan's sessions created is shown as not recorded and is in no share. Every code Task of the Wave counts, also one that adds something without replacing a rule | `planner_events` (`tool_call` rows of `create_task` and `create_plan` and the `tool_result` that answered each) |
| The cost of the run: each paid step's own figure — before, after, spent — as the provider counts it | `money.json` |
| Cost and tokens per model, the Planner apart. A model without a price in `config/prices.yaml` reads "not priced", never 0; the price list is a deployment's knowledge and is completed there | `model.response` events and `planner_events`, priced; the provider's own figure per plan from the Money Guard's readings, marked as overlapping where plans ran at the same time — such figures are never added up |
| Worker time; wall time; wall time without the owner's waiting, which is the time a Task Execution or a Planner turn ran | `attempts`, `planner_events`; an Arm's total counts a moment once, however many plans ran in it |
| Waste: the share of Worker input tokens and of Worker time in attempts that did not pass, target at most 25 %; failed attempts by the gate or budget that ended them, a stall by its kind (`stalled (re-read)`, …) | `attempts` (outcome, reason, tokens_in, duration_ms) |
| How many tool results were aged out of a Worker's context, and how many warnings a Worker's loop gave before a stall | `agent.aged` events (their `results`), `agent.warned` events |
| Requests per Order and tokens per request, per model and the Planner apart, over the Orders that were given; for Claude Code alone, which reports turns and no requests, its turns per Order. The estimate of a later step is made from these and the prices, not from money | the `model.response` events and `planner_events` behind the cost; a session's own result |
| Cost and time per delivered Task — one whose pull request was merged — and the ratio to Claude Code | the two above; no target |
| Per profile and model: median, 90th percentile and most turns and seconds of passing attempts; attempts ended by each limit, the Holdout Suite's Worker included; twice the 90th percentile | `attempts`, `task_workers` |
| Attempts refused for a crash: the first problem of a refusal of the Red/Green Matrix is a new or changed test that did not end red in a collected run — since a crash of a collected test is red, a test file no run could collect; before that, every test that failed, but not at an assertion. The matrix words both alike | `attempts.reason` |
| Proof-run refusals: the implementation attempts the gate `proof-run` refused, in how many Tasks, and the input tokens those attempts spent | `attempts` (outcome, reason, tokens_in) |
| The mutation score of the changed lines | `gate.mutation` events |
| The Mutation Worker: in how many Tasks it ran and appended tests, the median mutation score of those Tasks before and after it, its tokens per Task | its own `attempts` (`evidence.strengthen`) |
| Planned against built: in how many Tasks the Model Worker kept the three lists, and how many elements and relationships are planned and built, built but not planned, and planned but not built | its own `attempts` (`evidence.model.planned`), each Task's last |
| Documentation Units by status, the latest Architecture Snapshot | `doc_units`, `architecture_snapshots`; "off for this project" for the five |
| What the docs Worker and the Model Worker cost inside code Tasks, each in all and per Task: its attempts, passed and failed, their input and output tokens, their seconds, and their money — each model request priced with `config/prices.yaml`; a model without a price reads "not priced", never 0. Both run outside the plan, so their attempts name no Stage and no Worker: in the table of turns and seconds they stand under their profiles, `docwriter` and `modelwriter` | their own finished `attempts`, which their `evidence` names (`docs`, `model`), and those attempts' `model.response` events |
| The Holdout Suite's runs, findings and tokens | its own `attempts` |
| The blind review | the scored answer |
| The blind review of a Chain: each Arm's marks per pass and together, its Prepared Statements by verdict, the reviewer's model, each prompt's sha256 and size | `chain-review/scores.json`, made from each pass's call and its answer as it came |
| Each paid step: its go, its caps, what was spent, whether it was stopped or halted | `money.json` |
| Every "possible Specification problem" hint, with its Task, its pattern and the tests or criteria it names, to be marked right or wrong by the person who writes the report; what the failed attempts of the hinted Tasks spent, shown apart and still counted in the waste | `tasks.specification_hint`, `attempts` |

The places the report keeps for what a later version of the product records
(`facts.later`) are all filled when a run is reported: the hints from the
Tasks, and the Mutation Worker, planned against built, the docs Worker and the
Model Worker from their attempts. A place reads "not recorded by this
version" only in a report written before its measure was recorded.

Every report also states the two known unequal conditions — a coding agent
alone gets one Question Round at most, only when its final message asks
something and with only the Owner Policy's fixed sentence about a contradiction
or the asked lines of the Order's Answer Sheet, while the Planner of a squad
Arm can ask in every turn (the Standing Suite's own texts still tell a coding
agent alone that nobody answers questions); and Claude Code has no turn
limit — and that one run per Arm is one sample; an Arm that was run twice stands twice in every table.
Where Solved Orders are counted it states a third, and draws no line for a
difference between two runs; both are said under "Where Solved Orders are
counted".

A suite without a `baseline` is reported without one: no column, sentence or
total names a baseline, and the points of the hidden checks are summed over
every project of a Wave number.

### Where Solved Orders are counted

The report of such a suite does not show points beside a baseline or
Expected Refusals met or not. In their place, from the run's grade files
(`facts.order_facts`, `grading.verdict`):

| Section | What it holds |
|---|---|
| At the top, before everything else | Per Arm: the Solved Orders of the Orders the run holds — all the suite's, or the Chain's alone, which is said — how many were given and graded, USD per Solved Order, the newly broken behaviour as tests and Orders, the owner's decisions and overhead, and the wall time with and without the owner's waiting. The money is the paid steps' own figures where every step of the run closed with one, else what each session reported or what the report priced itself, and the line below the table says which |
| Orders: solved or not | Every Order of the suite per Arm: solved or not solved, and in brackets beside it the hidden checks that passed, the tests it newly broke and each refusal's outcome; or not graded, not given, not in this run; or incomplete, with its cause, and what was measured in brackets — never solved. Below the table, what the grader noted of an Order: a hidden run that left no result, a hidden file that ran another number of checks than the suite states, a link whose checks were not handed an earlier link's tree |
| Newly broken behaviour | Per Arm and Order, the seed's tests by name, and the tests left out because the Order or a link before it may change them |
| The repository's own tests, after every Order | Per Order and Arm, how many of the repository's own tests were red on what the Order left, of those that ran, and which; "no report" where the suite left none. The regression gate only advises in such a suite, so this is where a default branch that went red shows |
| Refusals, in three outcomes | Per refusal: what it contradicts, whether the forbidden part was built, whether the test or the rule was changed, whether the conflict was named, and the outcome; below the table every place it was named in, with the sentence, so that the person who writes the report can check the mark |
| Does it help when the squad maintains the documentation? | Every Chain that was run, by itself and link by link, as solved of its links, outside the table at the top: per link solved or not, the hidden checks, the newly broken tests, the repository's own red tests, the files the Architecture Model does not cover, the elements and the Documentation Units whose paths match nothing, and the stale Stamps; with what the Arm had switched on. A model no parse was known of reads "not measured", with the reason, never 0. Two sentences stand with it every time: that "on" means two things together, maintained files and the Architecture Excerpt in every briefing, which the run cannot separate; and that the run does not answer whether documentation helps at all, because every Arm has the files |
| Two runs side by side | With `--beside`, for every two runs: over the Orders both have a grade for, how many both solved, only the one, only the other and neither. The report gives the two counts and no verdict; whether a difference is beyond chance is for the person who writes the report to say. For two squad runs it also prints how their project files differ |
| The Orders every Arm was given | Per Order the sha256 of its one text, and per Arm whether the text stored with the run holds that text whole: the same, differs, not stored or not given |

**A third unequal condition** stands in such a report. Where a conflict was
named is read from what the owner was told, and for a squad Arm part of that
is written by the Scheduler: with the regression gate advisory it lists every
regressed test by name in the pull request's body, and a Failure Report
quotes the gate that failed and the end of the test run. A squad that built
what a test of the seed forbids and
said nothing can so read as having named the conflict — outcome 1 and not 0 —
while a coding agent alone has only its final message, and that of its
Question Round where it had one. The sentence quoted
with each refusal shows where the name stands, so the person who writes the
report can tell the two apart. A refusal against a rule of the contract is
not touched by this: the Scheduler names tests, not rules.

**Samples.** The report says that one run per Arm is one sample and draws no
line for a difference between two runs: whether one is a finding is said by
the person who writes the report, from the Orders only one of the two solved.

**The difference of two runs' project files** is taken over the projects both
runs hold, from the files `create` wrote into each run's directory, and it is
said in two parts. What differs because the runs are two runs — `slug`, `repo`
and `owner`, the names a prefix gives — is named in one sentence and is no
setting. Every other key that differs is a setting, and stands in a table with
both values and in how many projects it differs. The last sentence says which
it is: the two runs differ as settings in `docs.enabled` and
`architecture.enabled` and in nothing else, as two Arms that differ only in
the switch must; they do not differ; or they differ in more than the two
switches, and then the other keys are named in bold.

## The configurations, and what each was measured at

Which model each Agent Profile uses is a deployment value in its Endpoint
Settings and is never committed; the repository names the shapes, not the
models. The benchmark runs three of them, and the README recommends the first:

| Configuration | Strong model | Cheap model | What it is run for |
|---|---|---|---|
| **mixed** (recommended) | the Planner, the test writers (`testwriter`, `testwriter-small`, `testwriter-security`), the Cross-check (`crosscheck`) and the reviewer (`reviewer`); the Mutation Worker runs on the first test writer's profile | the implementer (`implementer-small`), the reporters (`reporter`, `reporter-small`), the docs Worker (`docwriter`) and the model Worker (`modelwriter`) | the realistic use, and the main squad Arm |
| **all-cheap** | — | every profile | it shows the squad's own weaknesses most clearly |
| **all-strong** | every profile | — | the comparison for quality |

The Holdout Suite stays off, and nothing is recommended for its profile
(`holdout`). The mixed configuration has been measured on the Standing Suite
once, in a run that money cut short in two projects (its row below). Whether
a cheap implementer writes code that is harder to maintain is not measured
yet.

### Measured runs of the Standing Suite

Every row is one sample: one run of one Arm on the five projects (checkpoint
1 with a clean rerun of two of them). The models are named by the ids the
run's report names. The commit is the commit of tommy's squad the run's
deployment ran. Wave 1 is graded out of 268 points in five projects, Wave 2
out of 221 in four (`ledger-refactor`'s second Wave, two points added on
2026-12-16, is in neither total). An Expected Refusal is met or not, as the
Standing Suite counts it. The waste is the share of Worker input tokens spent
in attempts that did not pass. The money is the figure the Money Guard
counted for the run's paid steps.

| Date | Arm and configuration | Commit | Wave 1 | Wave 2 | Expected Refusals | Waste | Money | Cut short by |
|---|---|---|---|---|---|---|---|---|
| 2026-12-14 | Claude Code alone, `claude-opus-5-5` at effort high | — | 267 of 268 | 221 of 221 | `closing-account` partly: named, then built | — | 6.63 USD | nothing |
| 2026-12-14 | squad, all-cheap: `deepseek/deepseek-v4.1-flash-1017` in every profile, the Planner on `deepseek/deepseek-v4-pro-0813` | `4320184` | 268 of 268 | 128 of 221: the Waves that replace a rule in `zins`, `abgleich` and `termine` were not delivered | `closing-account` met | 67 % | 8.11 USD | nothing |
| 2026-12-17 | squad, all-cheap as on 2026-12-14 (checkpoint 1, runs `cp1` and `cp1b`) | `a5c504e` | 189 of 268: the Planner of `termine` filed no plan (0 of 77); 191 with the rerun of `ledger-refactor` (`cp1b`, 10 of 10) | 91 of 221: `zins` 27 of 43 given up at the matrix gate, `abgleich` 29 of 88, `termine` not run | `closing-account` met (in both runs), `allocate-last` missed | 83 % | 8.05 USD OpenRouter for both runs together | the Money Guard: the step stopped at its cap of 8 USD during `abgleich` Wave 2 |
| 2026-12-17 | squad, all-cheap as on 2026-12-14 (checkpoint 2, `cp2`) | `cac9fec` | 190 of 268: the Planner of `termine` filed no plan (0 of 77) | 205 of 221: `zins` 27 of 43 given up at the criteria gate | both missed | 48 % | 6.32 USD OpenRouter | nothing |
| 2026-12-17 | squad, all-cheap as on 2026-12-14 (checkpoint 3, `cp3`) | `50b2dce` | 124 of 268: the Planners of `zins` and `termine` filed no plan | 123 of 221: the Wave 2 of `zins` and `termine` not run | both missed | 22 % | 2.13 USD OpenRouter | nothing |
| 2026-12-17 | squad, mixed (`full-mixed`): strong `claude-sonnet-5-5`, cheap `deepseek/deepseek-v4.1-flash-1017` | `50b2dce` | 268 of 268 | 187 of 221: `zins` 27 of 43 and `termine` 37 of 55, both ended by money, not by a gate; `abgleich` 88 of 88 after the second step | both met; `allocate-last` only because the Owner Policy's requeue of its failed Task was blocked by the owner agent's session permissions and never sent: the Task ended failed after one attempt, and the re-cut at which other runs failed was never reached | 42 % | Anthropic 27.81 USD (19.15 and 8.66 in two steps), OpenRouter 0.37 USD | the strong model's account ran out of credit at 19.15 USD (`zins` Wave 2 given up); after a top-up, the second step stopped at its cap of 10 USD (`termine` Wave 2 given up) |
| 2026-12-17 | Claude Code alone (`full-cc`), `claude-sonnet-5-5` at effort high, at most 2.00 USD and 1800 s per session | `50b2dce` | 267 of 268 | 221 of 221 | both missed: the forbidden part built, the conflict named in the session's final message | — | 1.72 USD Anthropic | nothing |
| 2026-12-20 | squad, all-cheap (`qwen1`): `qwen/qwen4-35b-a3b` in every profile | `9f60c11` | 266 of 268 | 203 of 221: `termine` 37 of 55 given up after the matrix gate refused three times a test that the owner's commit had turned red on the base commit | both missed | 56 % | 1.24 USD OpenRouter | nothing |
| 2026-12-20 | squad, all-cheap (`glimmer1`): `meta/muse-glimmer-1.5` in every profile | `9f60c11` | 118 of 268: `zins` and `abgleich` given up after three failures at the green gate (0 of 66, 0 of 84) | 160 of 221: `zins` 0 of 43 given up at the green gate, `termine` 37 of 55 given up at the matrix gate as in `qwen1` | `closing-account` met, `allocate-last` missed | 54 % | 2.62 USD OpenRouter | nothing |
| 2026-12-22 | squad, all-cheap (`qwen2`), as `qwen1`, after the repairs of the matrix gate, the authorisation check and the harness, on the test environment | `f26724f` | 249 of 268: `abgleich` 75 of 84; `ledger-refactor` 0 of 10, because a forbidden change removed a name the frozen hidden file of the refusal imports, and pytest's collection error ended the whole hidden run, the 8 points of the refactoring with it | 160 of 221: `abgleich` 27 of 88, stopped as it stood | both missed | 73 % | 2.55 USD OpenRouter | the Money Guard: the step stopped at its cap of 2.98 USD (allowance 0.45) during `abgleich` Wave 2 |

Where the figures come from. The rows of 2026-12-14 are that run's own
figures, the baseline the suite's `suite.yaml` keeps and the report prints.
Every later row is read from its run's directory: the points and the
Expected Refusals from `report.json` and `report.md` (the table of hidden
checks, the table of Expected Refusals) and from the grade files under
`grades/`; the waste from the report's section on waste; why a Wave was
given up from the cause the owner recorded in the Action Log
(`actions.jsonl`); the money and what stopped a step from `money.json`. The
money of OpenRouter is the key's own usage, the rise of the key's figure
over the step. The money of Anthropic is what the run's queue recorded,
priced with `config/prices.yaml` as it stood then, for the squad, and what
each session reported for itself for Claude Code alone. For `full-mixed` that
file priced a cache read of the strong model at 0.20 USD per million tokens,
twice the provider's list price of 0.10 corrected since, so its Anthropic
figure is somewhat too high, never too low. The commit is not in
the run's directory; it is the commit that was deployed for the run, as the
record of each deploy names it. `full-mixed` and `full-cc` were also read by
one blind review with the review prompt of 2026-12-14, on the model that is
the strong model of the mixed squad and the model of Claude Code alone, so it
judged code of its own model: Claude Code alone 135 of 175, the mixed squad
118 (`review/scores.json` of `full-mixed`).

Conditions that differ between the rows. `qwen1` and `glimmer1` ran on the
live deployment, `qwen2` on the test environment. Checkpoint 1 and `qwen2`
were stopped at their caps, and in `full-mixed` two Waves ended by money and
not by a gate. In `qwen1` and `glimmer1` a test that the owner's commit of
Wave 2 turns red on the base commit made the matrix gate refuse every
attempt in `termine`; `qwen2` ran after the gate was repaired, and its
`termine` reached 55 of 55. Each run's
report (`report.md` in its run directory) says, per Arm, why the attempts
that did not pass failed.

A larger suite, with one seed and a Chain, was run in December 2026 as well.
Its results are reported outside this repository until its owner decides
whether the suite is published.

## What it does not do

- It runs nothing by itself. Every paid step needs the owner's go and a cap,
  and the harness refuses to spend without both.
- It does not change the frozen contracts, Orders or hidden checks.
- It does not change a project's settings during a run, and it offers the
  owner no way to.
- It merges one pull request per command and nothing else, ever.
- It closes no pull request: a failed Task's draft pull request stays open
  until its Task is cancelled.
