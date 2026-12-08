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

## The red/green matrix — `gates.matrix.*`

The red and green verdicts count: at least one failure, then none. The matrix
names. It is one row per test:

| | |
|---|---|
| `kind` | `existing` when the base commit's run had the test, else `new` |
| `base` | how it ended on the base commit |
| `red` | how it ended in the red run: `assertion`, `error`, `passed`, `skipped`, `missing` |
| `stubbed` | the same for the stubbed red run, when one was made |
| `green` | how it ended in the green run |

and it is read by three rules:

1. **A new test must be red at an assertion.** A test that passed before the
   implementation exists asserts nothing about it. A test that only failed to
   import, or was skipped, never ran. JUnit's `<error>` is never an assertion.
2. **A new test must be green** after the implementation.
3. **An existing test must be green before and after.** A suite that was
   already failing proves nothing about this Task's change.

**Why a stubbed run.** A test written first usually cannot import what it
tests, and the plain red run then reports an import error for every test. Two
ways out were on the table: check each test again after green against the base
commit — which only repeats the import error, because the base has no
implementation either — or run red with the implementation stubbed. The second
one answers the question that matters: *would this test fail at its assertion
if the implementation were there and did nothing?* So when the plain red run
leaves a new test at `error`, the Scheduler runs the Acceptance Command once
more on the test commit with an import hook (`agentctl/redstub.py`): a module
an implementation path could hold becomes importable as a stub, and a missing
name of an existing module under those paths resolves to one. The stub absorbs
every use and equals nothing, so `assert total(cart) == 3` fails at the
assertion; a name that reads like an exception class is a real exception
class, so `pytest.raises(PriceError)` fails with *did not raise*. A test that
still passes on the stub asserts nothing the implementation has to provide —
`assert not is_valid("")` is the usual one — and is refused.

The stubbed run proves red and never green: the red verdict is the plain
run's, and the green run has no hook.

It costs two more Sandbox runs per Task: the base commit's (once per
execution) and the stubbed one (only when needed).

| Setting | Default | |
|---|---|---|
| `gates.matrix.mode` | `required` | `advisory` reports the same sentences and refuses nothing; `off` builds no matrix |
| `gates.matrix.assertion` | pytest's and unittest's wording | the regular expression a failure's message matches when it is an assertion — for another runner, e.g. `expect\\(` |
| `gates.matrix.stub` | `python` | `off` for a project in another language: its tests are read by the plain red run alone, so they must reach their assertions without help |

What the stub cannot do: it knows Python imports only; a directory pattern
such as `src/` tells it nothing about the package names beneath it (name the
files, or the package directory); and a test that fails on the stub with a
`TypeError` — `isinstance(x, NewClass)` — is not proven. The refusal names the
test and what it said, and the next attempt reads it.

## Flaky tests — `gates.green.repeat`

The green run is made `gates.green.repeat` times (default 3), each in a fresh
Sandbox on the same commit. A test that does not end the same way every time —
or a suite that changes its own size between runs — refuses the attempt with
the gate `flaky`, a failure reason of its own: the Failure Report names the
test and how it ended in each run, because the fix is the test, not the
implementation. Every run's report is in the Evidence Package. `1` is the one
green run there always was.

It multiplies the green run's time by the number of repetitions.
