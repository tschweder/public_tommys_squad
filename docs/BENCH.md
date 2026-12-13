# Benchmark — the same Tasks, measured the same way

`scripts/bench` files a fixed set of Tasks in a project of its own, lets the
engine carry them under a budget, and measures the result by things no Worker
saw or wrote. It is for the moment before a release and after a change to
prompts, profiles or providers: did that change make the system better,
cheaper, or neither.

It spends money on real models. It runs in a test environment
([`docs/DEPLOY.md`](DEPLOY.md)) and refuses a protected target.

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

Reference (the run the suite was taken from, default configuration: test Stage
`claude-opus-5-5`, implementation `claude-sonnet-5-5`, report
`claude-haiku-5-5`): 7 of 7 green on the first try, 0.15 $ and 38 s per Task,
72 % of the cost in the test Stage, `money-format` conflicting at the merge.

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
   its access and the default branch its protection.
2. **The consent.** If the environment's Workers use a remote model: in
   *Project settings* of `bench-shop`, allow a remote source. The seed is this
   repository's own public file tree; the setting is still the owner's, per
   project, and the benchmark does not set it. Without it the first Task is
   refused by the engine and the run ends there, saying so.
3. **The prices.** `config/prices.yaml` names every model the environment
   uses.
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
files, read-only.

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
