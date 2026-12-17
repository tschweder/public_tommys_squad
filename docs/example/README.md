# One real Task, as the squad left it

This directory holds what one real Task left behind, so that you can read it
and check it before you install anything.

| | |
|---|---|
| [`t249-pull-request.md`](t249-pull-request.md) | the body of the Task's pull request, as the Scheduler assembled it. The Reporter's note and the criteria are the Workers' own text and stand unedited, German included |
| [`t249-e1/`](t249-e1/) | the Task's Evidence Package ([`docs/EVIDENCE.md`](../EVIDENCE.md)), byte for byte as it was sealed: 691 KB in 216 files |

**The Task.** Task 249 of the project `f1-ledger-fix`, a project of the
Standing Suite ([`docs/BENCH.md`](../BENCH.md)), in its second Wave: add a
German dialect to the CSV export of a small bookkeeping package. It ran on
2026-12-17 in the mixed configuration (a strong model wrote the tests, a cheap
one the implementation; the pull request's "Who wrote what" line names both),
in a benchmark run of this repository's own code. Every Stage passed
on its first attempt, the Mutation Worker appended four tests that killed the
three mutants that had survived, and the benchmark's owner merged it — an agent acting as the owner under a written policy ([`docs/BENCH.md`](../BENCH.md)), not a person who read it. It is a `feature`:
it changed and retired no existing test, so its pull request has no section
on old tests.

The Reporter's note counts 191 tests and the whole-suite line 187: the whole suite ran before the Mutation Worker appended its four tests.

**Check it.** From the root of a clone, with the application image built
(`docker build -f docker/app/Dockerfile -t tomsquad-app .`):

```
scripts/verify.sh docs/example/t249-e1 --root e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265
```

The root is the one the pull request names. The output, as it was run on
2026-12-17:

```
Evidence package /package
Task 249 execution 1 of f1-ledger-fix — recorded outcome: green

  CONFIRMED    chain         503 entries, each linked to the last
  CONFIRMED    blobs         183 blobs match their hashes
  CONFIRMED    files         30 files match the log
  CONFIRMED    manifest      root e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265
  CONFIRMED    complete      nothing was lost while recording
  CONFIRMED    anchor        the root is the one given
  NOT CHECKED  signature     the package is unsigned
  CONFIRMED    verdicts      30 gate verdicts, as the log recorded them
  CONFIRMED    spec          the stored specification hashes to f6375be7c2ed952a9f706595eb21687654d3386dfea143fe6af4c08c39454777
  CONFIRMED    approval      version 1, approved by panel at 2026-12-17T16:13:04.310780+00:00
  CONFIRMED    green report  junit/attempt-840.xml holds 17 tests, 0 failed, 0 errors
  CONFIRMED    red report    junit/attempt-839.xml holds 17 tests, 17 failed, 0 errors
  CONFIRMED    matrix        21 tests, each as the stored reports say
  CONFIRMED    strengthen    4 appended tests, each passes on the implementation and fails against a surviving mutant; 3 mutants now killed, 0 left
  CONFIRMED    criteria      9 criteria, each traced to its tests
  CONFIRMED    regression    170 tests on the base commit, 187 on the implementation: every test that passed before passes now
  NOT CHECKED  commits       bundle: error: Repository lacks these prerequisite commits:
error: f0b6200a0e52ffe9c1e68f00e7e30981f8be5765
  NOT CHECKED  gates         the commits could not be read, so no gate was judged

NOT CONFIRMED — nothing was refuted, but not every point could be checked.
```

It exits with 2: nothing was refuted, and three points were not checked.

- `signature`: the package is unsigned, which does not count against it.
- `commits` and `gates`: the package's git bundle holds the Task's own commits,
  which start from the project's commit `f0b6200a0e52`, and not the project's
  history up to that commit. With a clone of the project's repository given as
  `--repo`, `verify` reads the commits and judges every gate again on the
  diffs git computes. That repository is not published yet.
- The runs made again — the red run, the green run and the others the package
  names — need, beyond the repository, the Worker image the package names by
  its id (`sha256:57d9d555f2cb…`). An image built on another machine has
  another id, so it has to be handed over (`docker save`, then `docker load`).
  It is not published yet either.
