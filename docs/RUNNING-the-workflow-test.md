# Running the workflow test

The live workflow suite in `tests/workflow/` is the one test suite in this
repository that **spends money**. It drives the running stack end to end: it
calls a real model, creates a Forgejo repository, opens a pull request and takes
minutes. No other test command runs it, and only the switch described below
turns it on.

Read this before you run it. The terms in capitals (Planner, Task, Worker,
Sandbox, Scheduler) are defined in `CONTEXT.md` at the repository root.

The last section covers the two other suites that only a human starts: the
browser pass and the public-source pass.

## What it does

One run, end to end, in a project created for the run:

1. a temporary project is registered and its Forgejo repository created;
2. one prompt goes to the **real Planner** through the `tph` service — the same
   route the panel's Planning view uses — and the Planner files a real Task. The
   suite never writes a Task itself, and it sends exactly one prompt: a second
   one is refused rather than paid for;
3. that Task is **released through the human's database functions**; the suite
   also checks that the Planner's database role is refused the same call;
4. the builder **claims it**, builds a Worker image, creates a **sealed**
   Sandbox (no network, no host mount, no `.git`, no credential) and asks a
   **real model**;
5. the gates run, and each verdict is read from a **JUnit report**, never from
   a model's statement about its own work;
6. the run ends in **one pull request, which nobody merges** — not this suite,
   not the builder. A merged pull request makes the run *fail*.

Every step is asserted from the system's own records — the queue, the events,
the attempt rows, Docker's own answers — and never from a value the test wrote.

## What it costs and how long it takes

The suite cannot tell you a price in advance, and this document quotes none,
because both depend on the model you configured:

- **Tokens.** One Planner turn, plus every Worker attempt of one small Task:
  a test Stage, an implementation Stage and a report Stage, each retried within
  the retry budget if its gate fails. The run prints the token counts it read
  from the queue.
- **Money.** `config/prices.yaml` prices only the models it names a source
  for, so a run on any other model reports unpriced tokens and prints no
  currency. To get a figure, add your model to
  `models:` in that file with `input_per_million`, `output_per_million` and
  `currency`.
- **Time.** A run that reaches a model takes minutes: a model that reasons, a
  gate that runs the Worker's tests, a retry, and Forgejo. No wait is a fixed
  sleep; each polls for a state and reports the system's own last words when it
  gives up. A run whose Workers have no usable endpoint fails within seconds
  and spends nothing on them.

## The `.env` keys it needs

The suite checks these before it creates anything. It reads them through
`agentctl/config.py`; it never parses `.env` itself and invents no default. A
key that is unset, empty or set to a placeholder is **refused before anything
is created** — no repository, no project, no Task, no container.

| key | what it is for |
|---|---|
| `POSTGRES_HOST` | the queue's database |
| `POSTGRES_USER` | the queue's database user |
| `POSTGRES_PASSWORD` | its password |
| `POSTGRES_DB` | its database |
| `BUILDER_DB_PASSWORD` | the builder's database role |
| `PANEL_DB_PASSWORD` | the panel's database role |
| `PLANNER_DB_PASSWORD` | the Planner's database role |
| `TPH_PANEL_TOKEN` | the one credential `tph` and the panel share; the suite's Planner turn reaches `tph` with it |
| `FORGEJO_ROOT_URL` | the forge the run creates its repository in |
| `FORGEJO_ADMIN_USER` | the account that owns the temporary repository |
| `FORGEJO_ADMIN_PASSWORD` | its password |
| `FORGEJO_BOT_USER` | the account the builder pushes with |

The `check` service receives all of them from `.env` (it sets the database's
host itself). The refusal names **one** key at a time and never carries a
value, not even a placeholder.

The models are not in this list. A Worker's endpoint and the Planner's endpoint
are whatever the running stack is configured with — the deployment default or a
profile's own Endpoint Settings — and the suite reads neither. A deployment
without a usable model endpoint still runs the suite: it fails at the model, in
seconds, and says so.

## The commands, in order

```bash
# 0. the stack, running this checkout's code
docker compose up -d --build --wait

# 1. the run itself. TOMSQUAD_WORKFLOW=1 is the only switch.
docker compose run --rm -e TOMSQUAD_WORKFLOW=1 check \
  "python3 -m pytest -q -m live tests/workflow"

# ...or the ordinary gate with the suite added:
docker compose run --rm -e TOMSQUAD_WORKFLOW=1 check "python3 scripts/run_checks.py --workflow"

# 2. the same run with its teardown, which is opt-in (see below)
docker compose run --rm -e TOMSQUAD_WORKFLOW=1 -e TOMSQUAD_WORKFLOW_TEARDOWN=1 check \
  "python3 -m pytest -q -m live tests/workflow"
```

`run_checks.py --workflow` refuses, naming this document, if
`TOMSQUAD_WORKFLOW` is not set, and `run_checks.py --full` never implies it.
Without the switch, a plain `pytest` run skips every test in `tests/workflow/`
and says what the run would have done.

## What it leaves behind

Per run, on purpose:

- a Forgejo repository named `workflow-<random>-sandbox`, owned by your
  `FORGEJO_ADMIN_USER`;
- a project row `workflow-<random>` in the queue, and one Task in it;
- **one pull request, open** — a draft carrying the Failure Report if the run
  failed. The pull request is the evidence of what the system did;
- a Task that ended `failed` or `reviewing`, never merged.

Teardown is **opt-in** (`TOMSQUAD_WORKFLOW_TEARDOWN=1`, the last command above)
and applies to that run's project and repository. Without it the suite prints
how to remove what it left: delete the repository in Forgejo and the row in the
queue's `projects` table whose `slug` is the run's.

Every run without teardown adds one project. They show up in the panel's
project selector and its Builder view until you remove them.

## What a failure means

A **red gate is a normal outcome of a real Worker**, not a broken system. The
gates are mechanical and use no model: they report what they computed, and they
can and do fail work that a model believes is finished. A suite failure of that
kind tells you about the model and the Task, not about the installation.

The failure worth recognising is the one that is about configuration. If an
attempt's reason reads like a `404 Not Found` from the endpoint "for profile
`<name>`", the profile file is not what is missing: the model client turns any
404 from the endpoint into a refused endpoint (a configuration failure, not the
model's fault), and the message names the profile the Worker was running as.
Check that profile's Endpoint Settings, or the deployment default, in the
panel's Endpoints view. Such a run spends no Worker tokens, and it is not
tried again: a refused key, model, parameter or locality — or a first request
too large for the window — ends the Task after its first attempt, because the
next attempt would meet it unchanged. Fix the setting and requeue the Task;
every attempt reads the Endpoint Settings afresh. A history that grew too
large on a later turn, a rate limit or a 5xx is still tried again from the
infrastructure budget.

## What this suite is not allowed to do

- run unless a human asked, by the switch above and nothing else;
- merge anything, by any route;
- write outside its own temporary project and Task (it hashes `profiles/`,
  `prompts/` and `config/` before and after to prove it);
- print, log or commit a password, a key, a cookie, a token or a private
  address;
- retry a failed run into green. A red run reported honestly is the result.

## The other two human-only suites

Neither is part of `run_checks.py --full`, and each has its own switch.

**The browser pass** (`tests/browser/`) clicks through the panel in a headless
Chromium, in the `browser` service. It starts its own panel inside that
container over a throwaway database on the stack's PostgreSQL, so it does not
touch your Tasks. It costs no money; it takes minutes, and building its image
downloads Chromium.

```bash
docker compose run --rm check "python3 scripts/run_checks.py --browser"
```

The `check` service starts the `browser` service for that step. The browser
container has no Docker socket, no host mount and no published port.

That is also why its image goes stale: the panel and the tests the pass runs
are the files copied into `tomsquad-browser:latest` when it was built, not the
files of your checkout. An image built before your change runs the old panel
against the old tests and can report green for a change it never saw. So
`run_checks.py --browser` builds the image first
(`docker compose --profile tools build browser`) and only then runs it; the
cached layers — Chromium and the dependencies — are reused, so the build takes
seconds unless those changed. When the build fails, the pass fails and the old
image is not run.

If you start the service by hand instead of through `run_checks.py`, build it
yourself in the same command:

```bash
docker compose --profile tools build browser && \
  docker compose --profile tools run --rm browser "python3 -m pytest -q tests/browser"
```

The image tag is one per Docker daemon, not one per checkout. Two checkouts
that run the pass at the same time on one machine build over each other's
image, and one of them tests the other's panel. Serialise them with one lock
around build and run, for example
`flock /tmp/tomsquad-browser.lock sh -c '<build> && <run>'`.

**The public-source pass** (`tests/public/`) works a Task on an open-source
repository imported into your own Forgejo at the commit before a known fix, and
grades the result with that fix's own held-back test. It spends money on a real
model and imports a repository; it pushes nothing to any foreign host.

```bash
docker compose run --rm -e TOMSQUAD_PUBLIC=1 check "python3 scripts/run_checks.py --public"
```

A case is one manifest under `config/cases/`; `config/cases/_example.yaml`
documents the format, and `scripts/screen_case.py`, `scripts/import_case.py`
and `scripts/run_public_source.py` are the operator commands for screening a
case, importing its repository and writing the prompt for the Planner. Each
states its usage at the top of its file. The repository ships only an example case,
so the pass has nothing real to run until you add one.
