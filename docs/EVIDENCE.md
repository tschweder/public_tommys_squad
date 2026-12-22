# Evidence — what a Task leaves to be checked

A pull request from the squad is a claim: *these tests were red, this change
made them green, and nothing else moved*. Every Task Execution leaves an
**Evidence Package** that the claim is checked against by someone who trusts
neither this deployment nor a model, and `verify` is the command that checks
it with Docker and git and nothing else — no model, no database, no panel.

One package per Task Execution (the Task and its claim epoch), whatever its
end: green, refused, abandoned or crashed.

## What a package holds

A directory under `AGENTCTL_EVIDENCE_ROOT` (in the `builder-data` volume,
`/var/lib/tomsquad/evidence/p<project>/t<task>-e<epoch>/`):

| | |
|---|---|
| `manifest.json` | the summary `verify` starts from — see below |
| `log.jsonl` | every entry in the order it was made, each naming the hash of the one before it |
| `blobs/<sha256>` | the full payloads, by content: every model request's conversation, every reply, every tool call and result, every gate's output, a refused attempt's whole diff |
| `files/spec.json` | the Task's specification, whole: title, body (goal and criteria with their ids), kind, type, Acceptance Command, skills, every Worker's paths |
| `files/spec.versions.json` | every approval of that specification so far: version, hash, who approved it and when, the protected paths it allows |
| `files/config/` | the project file and row, and the resolved settings the gates ran under; for a project that keeps a Decision Record, `decisions.md` — the text every Worker's briefing carried — and `decisions.json`, its hash, entries and what the link check found |
| `files/attempts/<id>/` | each attempt's resolved Agent Profile and its Endpoint Settings (a key variable's *name*, never a value) |
| `files/junit/attempt-<id>.xml` | each acceptance run's JUnit report, byte for byte as the gate read it |
| `files/junit/attempt-<id>-proof-run.xml`, `…-proof-run-stubbed.xml` | the proof run of an implementation attempt, and the same run with the missing names stubbed where it was made: the tests the Task retired, as they were on the base commit, run against that attempt's commit — also for an attempt the gate `proof-run` refused |
| `files/junit/attempt-<id>-mutant-<n>.xml` | the Mutation Worker's run against the surviving mutant numbered `n` among the measurement's survivors, for each mutant its appended tests kill |
| `files/junit/attempt-<id>-control-<n>.xml` | the Mutation Worker's control runs: one per file the survivors change, with the file only rewritten from its syntax tree, unmutated — a test counts against a mutant only where it passed the control run of the mutant's file |
| `commits.bundle` | the Task's commits since its base, as a git bundle — so they can be checked after the branch is deleted |
| `manifest.sig` | optional: the owner's signature over `manifest.json` |

The manifest names:

- **where the Task started and ended** — the base commit, the test commit, the
  implementation commit, the branch and its head; the specification's hash, the
  **version** it ran under and that approval (`spec.approved`: its own hash,
  who gave it, when, and the protected paths it allows) — `null` for a Task
  nobody approved;
- **the test results** — the red and the green report with their counts and the
  commits they were read on, and the red/green **matrix**: every test, whether
  the Task added it or retired it, and how it ended on the base commit, in the
  red run, in the stubbed red run and in the green run
  ([`docs/PROOFS.md`](PROOFS.md)); the **repaired** tests (`repaired`): the
  existing tests that failed on the base commit, were kept as they were and
  pass after the implementation, by name — a package sealed before such a
  test counted has no such key; the **retired** tests, case by case, each
  with the text it had on the base commit and the text it has now; the
  **proof run** of those tests (`proof_run`): the commit it was made on, the files
  of the base commit that were put over it, its report and the stubbed one,
  and for each retired test how it ended on the base commit and in the proof
  run — of the last implementation attempt that had one, passed or refused;
  for a
  refactor or a protected Task the **suite** before and after, the public
  **interface** of the changed files, a refactor's mutation score before, and
  the **protected** files changed against the ones the approval names; and
  the project's **whole suite against the base commit** (`regression`): its
  command, the two stored reports, and every test that passed on the base
  commit and does not pass on the implementation;
  and where a Mutation Worker ran (`strengthen`): the score before it and
  after it, the tests it appended and the files, the commit they were appended
  in (`commits.strengthen`), each file's frozen record before it, the run on
  that commit, the mutants now killed — each with the tests that fail against
  it and the stored run — the mutants left, and why nothing was appended when
  nothing was;
  and where a Model Worker was considered (`model`): the model's path, the
  files the Task added that no element covered and the imports without a
  relationship, whether the model was updated and why not, the elements and
  relationships it added, planned against built — the three lists of what the
  Task's statement planned and the Worker added — and the normalised graph of
  the model before and after with the sha256 of the text each was parsed from,
  beside the commit
  its change reached the branch in (`commits.model`), after the implementation
  commit;
  and where a docs Worker was considered (`docs`): the stale units and the new
  ones it was given with the globs each covers, the ones it brought up to date
  or wrote, the ones it left and why, the files the Task added that no unit
  covers, and the commit its stamped units reached the branch in
  (`commits.docs`), which comes after the implementation commit; a renewed
  package adds the units whose covered files the default branch had moved
  (`docs.moved`);
- **the gates** — every verdict in the order it was drawn, and the configuration
  that applied: the Acceptance Command and its timeout, the Sandbox limits, the
  protected paths, the frozen files with their hashes, the project's own checks;
- **the environment** — the Worker image by its **id** (`sha256:…`), never a
  tag, and the sealed `docker create` line. Every Sandbox of the execution is
  created from that id;
- **the models** — per profile the provider, the wire protocol, the model id and
  every parameter the request carried (a parameter that is not listed was not
  sent: the provider's default applied), and per attempt the hashes of the
  system prompt, the profile, the tool definitions and the briefing; and
  **who wrote what** (`authors`): the passing attempts that wrote the tests and
  the implementation, each with the model id its attempt row records exactly
  as it is, and the line the Success Report carries. It is `null` when the Task
  has no test Stage or no implementation attempt passed. A package sealed
  before the execution had facts, and a package the merge queue writes when it
  renews a proof, hold no `authors`;
- **every attempt**, passed or refused, with its gate and its reason.

A proof the merge queue made of the same execution on a later default branch
is a package of its own beside it — `t<task>-e<epoch>-p<n>` — whose manifest
names the root it renews (`previous`) and the commit it was made on (`onto`);
it is checked like any other ([`docs/PROOFS.md`](PROOFS.md)).

## What protects it

Each log entry's hash covers everything it says, including the hash of the
entry before it. The last entry is the hash of the manifest's facts, and the
manifest names that entry's hash as the **root**. One value therefore covers
the log, the blobs, the files, the bundle and the manifest.

A hash chain proves a package is *whole and unchanged since it was sealed*. It
does not prove who sealed it: whoever can rewrite every file can recompute
every hash. Three things outside the directory close that gap:

1. **The pull request names the root.** The package is sealed immediately
   before the pull request is opened, and the body carries the root. `verify
   --root <hex>` holds a package to it.
2. **The events table names the root** (`evidence.sealed`).
3. **The owner's signature**, when the owner has named a key — see below.

And whatever a forged package *says*, `verify` does not believe it: the commits
are read from git and the gates are run again.

Credentials are redacted from every entry and blob exactly as the debug sink
redacts them, and nothing else is: a package holds Target Project source and
complete model conversations. Treat it like the repository itself.

Recording is not best-effort instrumentation. An entry that could not be
written is counted, the count is in the manifest (`lost`), and `verify` refuses
a package that lost one. A package that cannot be opened at all — a full disk —
stops no Task: the pull request then says `Evidence package: none` and why.

## Checking a package

```sh
scripts/verify.sh <package> --repo <repository> --root <root from the pull request>
```

`<package>` is the directory (from the panel: a Task's drawer → **Evidence** →
*Package*, unpacked). `<repository>` is a clone or URL of the Target Project.
[`docs/example/`](example/README.md) holds one real package of a green Task,
with its pull request body, the command and what it answered.
The wrapper runs `python3 -m agentctl.verify` in the application image and
mounts everything read-only; with Python 3.12 and git on the machine the
module runs directly.

| Point | What is checked | Needs |
|---|---|---|
| `chain`, `blobs`, `files`, `manifest` | every hash and every link; the manifest is the one the chain recorded | the package |
| `complete` | nothing was lost while recording | the package |
| `anchor` | the root is the one given with `--root` | the pull request's root |
| `signature` | `manifest.sig` is the given key's | `--public-key` |
| `verdicts`, `spec`, `red report`, `green report` | what the manifest repeats is what the log, the stored specification and the stored reports say | the package |
| `commits` | every named commit exists and each descends from the one before | `--repo` or the bundle |
| `diff <stage> <position>` | the change each Worker position recorded is the diff git computes | git |
| `paths <stage> <position>` | the path and protected gates, judged on that diff | git |
| `frozen at …` | every frozen test file still has its recorded hash at the implementation commit and at the head; a file a Mutation Worker extended has its earlier record at the implementation commit | git |
| `paths architecture …` | the Model Worker's diff holds the model's file and nothing else, rewritten and never removed, and that file is the one the gates protect | git |
| `model` | the two graphs the package holds are bound by their sha256 to the model's text before and after the Model Worker's commit; the second holds every element, path glob and declared relationship of the first unchanged — an Implied Relationship of the first is not held, and a graph stored before the mark holds every relationship as declared — and covers every file the Task added before it; a model not updated has no commit that changed it | git and the package |
| `model commit` | the commit the Model Worker's change reached the branch in descends from the implementation commit, and the head from it | git |
| `planned against built` | the three lists the package holds are the ones the statement of the stored Specification and the two graphs give again — the graph before alone where the model was not updated | the package |
| `paths docs-refresh …` | the docs Worker's diff holds only the unit files it was given, each rewritten or written and none removed | git |
| `docs commit` | the commit the docs Worker's units reached the branch in descends from the implementation commit, and the head from it | git |
| `append crosscheck …`, `append strengthen …` | a cross-check's or a Mutation Worker's commit only appended to files that existed before it: each holds everything it held, first | git |
| `strengthen` | the tests a Mutation Worker appended, read again from the stored reports: each passes on the implementation with everything that was green still green, each fails in a stored run against a surviving mutant, and the numbers — the score before and the survivors (the measurement's in the same package), the mutants killed and left, the score after — are the ones those runs give; a test counts against a mutant only where it passed the stored control run of the mutant's file; a package that holds no mutation measurement and renews none is refuted, and one the merge queue renewed must hold the score before and the survivors of the package it renews, which must lie beside it under the root it names | the package |
| `approval` | the approval the package names is of exactly the specification it stores | the package |
| `matrix` | the matrix, built again from the stored reports by the rules the package names, is the one the manifest holds — and holds no problem in a Task recorded green under `required`. The red rule is `crash_is_red`; a package that names none was sealed when only an assertion was red. `per_case` says the matrix was read case by case, with a test retired only by a Task whose stored Specification is of type `change`; a package that does not say was sealed while the matrix was read per function and a Specification could list tests its Task might remove, and is read by that rule, with the list its stored Specification holds. A package cannot mix the two: one read case by case that holds such a list, and one of type `change` that is not read case by case, are refuted. A package that names its repaired tests (`tests.repaired`, be they none) was sealed since an existing test that failed on the base commit counts as repaired when it was kept and passes after the implementation, and is never removed; the tests it names must be the ones its rebuilt matrix gives. One that names none was sealed when every existing test had to be green before the Task, and is read by that rule, as is a package read per function. Refuted too: a package that names repaired tests and holds no matrix | the package |
| `test changes` | which existing tests the Task changed, read again from git: between the base and the test commit — for a package read case by case, with the cases of a parametrized test it left as they were — and after the red run between the test and the implementation commit — or the commit a Mutation Worker's tests were appended in, where there is one | git |
| `retired tests` | the retired tests the package lists are the ones its matrix names, and the text it holds for each is the one git has on the base commit and on the test commit. One exception: the merge queue's package of a Task that is not of type `change` and was built while the matrix read nothing lists none and holds no proof run, as the package it renews, whatever its own matrix calls retired. That package is read beside it, and only when it is whole under the root the renewed one names and itself lists no retired test and holds no proof run | git |
| `proof-run` | how each retired test ended in the proof run, read again from the stored proof report, the stored stubbed proof report and the stored base report, is what the manifest holds. Refuted: a package recorded as green in which a retired test passed, was skipped or was collected by neither run; one whose Task retired tests and which holds no proof run; one whose stored Specification is of type `change` and which holds no matrix to say which tests were retired; one whose proof run was not made on the implementation commit. The run is read by the rule it names: one that says `repairs` proves nothing of a test that failed on the base commit, and a removed one of those refutes a package recorded as green however it ended; one that does not say was read before that rule, and is read by it; a package whose proof run says `repairs` while its test results do not name their repaired tests (`tests.repaired`), or the other way round, is refuted. In a refused package the tests that did not fail are the ones the refusal names | the package |
| `proof-run files` | the files of the base commit that were put over the green commit — the ones the stored base report names its tests by, and the ones the test Stage changed that the base commit holds — read again from git | git |
| `criteria` | the criteria trace, made again from the stored specification and the reports the trace names (the red run, its stubbed run, the base run), is the one the manifest holds — in a refused package too | the package |
| `suite` | the suite before and after, read again from the two stored reports: every test that was there is still there and green | the package |
| `regression` | the whole suite against the base commit, read again from its two stored reports: the regressions are the ones the manifest names — and there are none in a Task recorded green under `required` | the package |
| `interface` | the public interface of the changed files, read again from the two commits | git |
| `protected` | every protected file the Task changed is one its approval names | git |
| `decision record` | the Decision Record the Workers were given is the file the base commit holds, by hash | git |
| `base run`, `stubbed run` | the two runs the matrix adds, made again: every test ends as stored (the base run with an empty file for each test file the command names and the base commit lacks, as it was made) | Docker and the image |
| `proof run`, `stubbed proof run` | the proof run made again on the implementation commit, with the named files of the base commit read from git and put over the export, and its stubbed run where one was made: every test ends as stored | Docker and the image |
| `regression base run`, `regression run` | the whole suite on the base commit and on the implementation, made again: every test ends as stored (not made when the suite is the Acceptance Command itself) | Docker and the image |
| `strengthen run`, `mutant <n> run`, `control <n> run` | the run on the commit the Mutation Worker's tests were appended in, the run against each mutant the package says they kill, and the control run of each of their files — generated again from that commit and put over its export — made again: every test ends as stored. The mutation measurement itself is not made again | Docker and the image |
| `red run`, `green run` | the Acceptance Command run again in the recorded image — red on the test commit, green on the implementation commit — and every single test ends as the stored report says | Docker and the image |

Each point is `CONFIRMED`, `REFUTED` or `NOT CHECKED`, with its reason. The
command exits 0 only when every point was checked and holds, 1 when one was
refuted, 2 when nothing was refuted but something could not be checked — a
missing `--root` included, because nothing else ties a directory to the pull
request it claims to belong to. An unsigned package's `signature` is reported
and does not count against it. A record that is not whole is not consulted
about commits or gates at all.

**The image.** It is named by id, and an image built on one machine does not
exist on another. On the deployment's own host `verify` finds it; elsewhere the
owner hands it over (`docker save <id> | gzip > image.tar.gz`, then `docker
load`). Without it the two runs are `NOT CHECKED`.

**A refused Task.** Its package is checked the same way up to the last commit
that reached the branch. The refused attempt itself never became a commit, so
its gate is not run again; its whole diff is in the package
(`scheduler.refused_diff`).

## Signing (optional, the owner's)

The squad creates no key. To sign every package:

```sh
# on the host, once — in the deployment folder
mkdir -p ../tommys_squad.deploy/evidence-keys && cd ../tommys_squad.deploy/evidence-keys
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out evidence-signing-key.pem
openssl pkey -in evidence-signing-key.pem -pubout -out evidence-signing-key.pub.pem
chmod 600 evidence-signing-key.pem
```

The `builder` mounts that directory read-only. Name the key in `.env` —
`EVIDENCE_SIGNING_KEY=/run/tomsquad/evidence-keys/evidence-signing-key.pem` —
and recreate the builder (`docker compose up -d builder`). Hand out the public
key; `verify --public-key evidence-signing-key.pub.pem` then confirms or refutes
`signature`, and refutes a package that carries none. A key that is named but
cannot be used signs nothing: the package is sealed unsigned and
`evidence.sealed` says `signed: false`.

`PANEL_PUBLIC_URL` (for example `https://tommy.example.org`) is optional too:
with it the pull request links the Task's page in the panel.

## Keeping packages

Packages are never pruned — not by the debug sink's retention, which only
knows its own directory, and not by this repository's tools. They live in the
`builder-data` volume: include it in the backup, and move old packages out by
hand if the disk asks for it. A sealed package is read-only and self-contained;
copying the directory is a complete export.
