# tommy's squad

![tommy's squad — a cross draped with a red stole, wired into circuit traces, beside the wordmark](planner_panel/public/logo.svg)

tommy's squad has language models write code under fixed rules and hands you proof for every change: tests written first by a different Worker, mechanical gates, and a sealed record you can verify yourself. Nothing is merged unless you merge it. It is for better code and for larger projects that stay maintainable over time, with fewer bugs — and it may cost more than a single coding agent to get there.

It is self-hosted. You describe what you want in a chat with a planning model; it files the work as small **Tasks**; you release the ones you want; and for each released Task the system writes tests, then an implementation, in sealed containers, checks both mechanically, and opens **one pull request** in its own Forgejo instance. [One real Task](#one-real-task-and-how-to-check-it) shows what that pull request and its record look like.

It runs as one Docker Compose project. No model runs inside it: every model call goes to an OpenAI-compatible endpoint you supply.

## What happens to a Task

The project's own terms are capitalised here and defined at first use; [`CONTEXT.md`](CONTEXT.md) is the full glossary.

1. **You plan.** In the panel's Planning view you talk to the **Planner**, a model session that can read a project's outline and the board. What it can write is limited to things that wait for you: *parked* Tasks and the links between them, and proposals (for a skill, a Worker, a project setting). A Task is the smallest unit of work that ends in one pull request. It carries the paths it may change and, for a code Task, an **Acceptance Command** — one command that runs the tests and writes a JUnit report.
2. **You approve, then release.** A parked Task is a draft and does nothing. You approve its specification — the text you were shown, stored with its hash as a numbered version — and then release it. Both are actions only a human can take (in the panel or with the `cli` service); the Planner's database role can do neither, and a change after the approval needs a new one.
3. **The Scheduler claims it.** The **Scheduler** is the deterministic program in the `builder` service that claims released Tasks from the PostgreSQL queue and carries each through its **Stages**. It uses no model to decide anything.
4. **Stage 1, test.** A **Worker** — one model-driven attempt at one piece of work, running with its tool calls confined to a **Sandbox** container — writes the tests. The Scheduler then runs the Acceptance Command itself, in a fresh Sandbox on a clean copy of the commit. This gate passes only if the tests *fail*: tests that pass before the implementation exists prove nothing. The test files are then frozen by content hash.
5. **Stage 2, implementation.** A different Worker writes the code. The gate passes only if the Acceptance Command now succeeds, the frozen test files are unchanged, and the diff stays inside the paths the Task allows.
6. **Stage 3, report.** A Worker called the Reporter reads the diff and the results and writes one note for the pull request. The rest of the pull request body is assembled by the Scheduler from its own records.
7. **Pull request.** The Scheduler pushes the Task's branch and opens the pull request. This is the **Review Gate**: the point where the result waits for a human. A Task that used up its attempts without reaching green ends in a *draft* pull request that carries a Failure Report.
8. **You merge.** When you merge the pull request, the builder notices and marks the Task done.

```
plan in the panel ─▶ parked ─▶ you approve and release ─▶ claimed by the builder
  ─▶ Stage 1 test (gate: tests must fail)  ─▶ Stage 2 implementation (gate: tests must pass)
  ─▶ Stage 3 report ─▶ pull request ─▶ you merge ─▶ done
```

A failed attempt is retried from the same starting commit a bounded number of times; its changes are kept as evidence and never carried forward.

## The four rules that are never traded away

1. **Tests are written before the implementation, by a different Worker.** A model that writes both can make the tests fit the code. Freezing the test files after the first gate keeps the implementation Worker from editing them.
2. **Workers are sealed.** A Worker's tool calls run in a Sandbox with no network, no host mounts, no `.git` and no credentials. Its only output is the files it leaves behind, which the Scheduler treats as untrusted data. A model that is misled by the code it reads has nothing to leak and nowhere to send it.
3. **Every Task ends in exactly one pull request.** Success and failure travel the same road, so there is one place to look for what happened and no outcome that exists only in a log.
4. **No agent merges; only the human does.** Forgejo's branch protection admits the human's account alone, and the bot account the builder uses is refused. Every change that lands was read by a person.

## The moving parts

These are the services in [`docker-compose.yml`](docker-compose.yml). `docker compose up -d` starts the first group.

| Service | What it is |
|---|---|
| `forgejo` | The forge: hosts each project's repository, branches and pull requests. Published on `127.0.0.1:3000` by default. It also receives issues the builder writes from queue state so you can browse a board there; nothing reads them back. |
| `forgejo-admin` | Runs once per start and creates your Forgejo admin account from `.env` if it does not exist. |
| `postgres` | The queue, which is the board: Task state, claims and leases, attempts, gate verdicts, frozen test hashes, metrics, events and the Planner's sessions. Not published to the host. |
| `bootstrap` | Runs once per start: database migrations, one database role per service, the bot account and its token, each project's repository with branch protection, and the project files copied into the queue. It never creates a Task. |
| `builder` | Runs the Scheduler (one loop per project) and the Workers' model loops, and creates the Sandboxes — which is why it mounts the Docker socket. It uses the bot account, which cannot merge. |
| `panel` | The web interface, on `127.0.0.1:8090` by default: the board and your release, requeue, re-plan and cancel actions, builder start/pause/stop, the Planning chat, metrics, events and the debug view, profile and endpoint settings, per-project settings, skill review, stale documentation. One password, from `.env`. |
| `tph` | "Tommy's planner harness": the service that runs the Planner's sessions. No published port and no login of its own; it is called with the one token it shares with the panel — by the panel's proxy, once your panel session passed, and by the owner's re-plan of a failed Task, from the panel's own route or the `cli` service. |
| `board-mcp` | The board for an outside MCP client, over HTTP with one token: it can read the board and exchange messages with the Planner, and cannot create, release or change a Task. Published on `127.0.0.1:8091` by default. See [`docs/RUNBOOK-external-client.md`](docs/RUNBOOK-external-client.md). |
| `structurizr` | Parses a project's optional architecture model (Structurizr DSL). Internal network only, no volume, no credentials. |
| `research` | The Planner's only way to the web: it answers a search and a page-read request under fixed rules. |
| `searxng` | The search engine `research` queries. |

These run only when you ask for them (Compose profile `tools`):

| Service | What it is |
|---|---|
| `cli` | The command line for the human: `status`, `history`, `release`, `requeue`, `replan`, `cancel`, `merge`. |
| `release` | Deploys the stack itself on recorded image digests: `release plan`, `apply`, `status`, `rollback`. |
| `check` | Runs the test suite and the checkers. |
| `browser`, `app-deps` | A headless Chromium image for the panel's browser tests, and the cached image layer it is built on. |

Each Worker attempt also gets its own short-lived Sandbox container, built from `docker/worker/Dockerfile.base` or a project's overlay image.

## What you need

- **Docker with a recent Compose v2.** Everything runs in containers. The builder, `check` and `release` services mount the host's Docker socket.
- **An OpenAI-compatible chat endpoint** that supports tool calls — a hosted provider or a local server. The Workers and the Planner can use the same endpoint or different ones.
- **Outbound network access** on first start to pull and build the images, and for `searxng`.

`.env.example` lists every setting. These are required, and `scripts/init_env.py` (see [Quick start](#quick-start)) fills all of them but the model, which it asks for:

| Setting | For |
|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD` | the database owner |
| `BUILDER_DB_PASSWORD`, `PANEL_DB_PASSWORD`, `PLANNER_DB_PASSWORD`, `CLIENT_DB_PASSWORD` | one database role per service |
| `FORGEJO_ADMIN_USER`, `FORGEJO_ADMIN_PASSWORD`, `FORGEJO_ADMIN_EMAIL` | your own Forgejo account, the only one that can merge |
| `WORKER_BASE_URL`, `WORKER_MODEL_ID` | the Workers' default endpoint and model, for example `https://your-model-endpoint/v1`; `WORKER_API_KEY` is optional |
| `PANEL_PASSWORD` | the panel's sign-in |
| `TPH_PANEL_TOKEN` | the shared secret between the panel and `tph` |
| `BOARD_MCP_TOKEN` | the token of the outside client's board; required even if you never use it |
| `SEARXNG_SECRET` | the search engine's signing secret |

An empty value or a placeholder such as `change-me` counts as unset, and a service whose required value is unset refuses to start and names the variable. Some values are empty on purpose and stay so: `POSTGRES_HOST` (the services use the Compose name `postgres`), `EVIDENCE_SIGNING_KEY` (packages are unsigned until you create a key, [`docs/EVIDENCE.md`](docs/EVIDENCE.md)), `PANEL_PUBLIC_URL`, `WORKER_API_KEY` for a keyless server, and the three `PLANNER_*` values (see step 1 below).

`providers.env.example` is for provider API keys (`OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY` and others). It is optional: you need it only when you give a profile its own endpoint that names one of those variables.

## Quick start

The compose file expects a **deployment folder beside the checkout**, named `tommys_squad.deploy` whatever the checkout itself is called. It holds what must never be committed: your `.env`, your project files and your endpoint settings.

```bash
# from the root of your clone
python3 scripts/init_env.py                   # asks for your model, generates every secret

docker compose up -d
# panel:   http://127.0.0.1:8090   (PANEL_PASSWORD)
# forgejo: http://127.0.0.1:3000   (FORGEJO_ADMIN_USER / FORGEJO_ADMIN_PASSWORD)
```

`scripts/init_env.py` (Python 3 standard library, nothing to install) creates `../tommys_squad.deploy/` with `projects/` and `endpoints/`, writes `../tommys_squad.deploy/.env` from `.env.example` with mode 0600 and every comment kept, and links `./.env` to it — Compose reads `./.env`; `check` and `release` read the file beside the checkout. It generates the database passwords, the Forgejo admin's password, `PANEL_PASSWORD` and the three tokens and secrets; it asks only for the Workers' endpoint and model id (required), their API key and the Planner's values (optional), and the admin's name and e-mail (with defaults). It prints the names of what it generated and what it left empty on purpose, never a value: your sign-ins are in the file, `grep -E '^(PANEL_PASSWORD|FORGEJO_ADMIN_USER|FORGEJO_ADMIN_PASSWORD)=' ../tommys_squad.deploy/.env`.

- **Without a terminal** (CI, a provisioning script): `python3 scripts/init_env.py --non-interactive --set WORKER_BASE_URL=https://your-model-endpoint/v1 --set WORKER_MODEL_ID=your-model`. Each asked value can also come from the environment variable of the same name, which keeps an API key out of the shell history. A missing required value is an error that writes nothing.
- **An existing `.env` is never replaced.** The script refuses; with `--force` it fills only values that are empty or a placeholder and appends keys a newer `.env.example` added. It never changes a set value: the `postgres` volume keeps the passwords it was created with, and a new one would lock the services out.
- **Another path:** `python3 scripts/init_env.py <path>` writes there and does not touch `./.env`.

**By hand** instead:

```bash
mkdir -p ../tommys_squad.deploy/projects ../tommys_squad.deploy/endpoints
cp .env.example ../tommys_squad.deploy/.env && chmod 600 ../tommys_squad.deploy/.env
ln -s ../tommys_squad.deploy/.env .env
$EDITOR ../tommys_squad.deploy/.env           # fill every value .env.example marks "required"
```

Generate each password, token and secret with `python3 -c 'import secrets; print(secrets.token_hex(24))'`, and leave the values listed above as empty on purpose.

The first start builds the images. `bootstrap` then copies the two project files the repository ships — `smoke` and `proof`, small sandbox projects — into `../tommys_squad.deploy/projects/` and creates their repositories in Forgejo. Forgejo's own data goes to `./forgejo-data`, which is git-ignored.

Then:

1. **Give the Planner a model.** Either set `PLANNER_BASE_URL`, `PLANNER_MODEL_ID` and, if needed, `PLANNER_API_KEY` in `.env` and restart `tph` (`docker compose up -d tph`), or open the panel's **Endpoints** view and save an endpoint for the Planner (this writes `planner.yaml` into `../tommys_squad.deploy/endpoints/`). A saved endpoint takes the place of the `PLANNER_*` values. The compose file passes all three from `.env` to `tph`, so a value in `.env`, an empty one too, replaces the same name in `providers.env`.
2. **Pick a project** in the panel's project selector (`proof` to try it out), or create your own with *New project*, which writes `<slug>.yaml` into the deployment folder. `config/projects/_example.yaml` documents every key. A new project keeps documentation and an architecture model, so the builder opens one **starter pull request** in its repository that adds the docs directory and an empty Structurizr workspace (once `bootstrap` has given the bot its access). Merge it in Forgejo; until you do, the project's Tasks run without documentation and without a model, and the Task view says that the starter pull request is waiting. If you want neither, close it and switch both off in the project's settings.
3. **Plan** in the Planning view, then **approve** and **release** a parked Task on the Board — or, for a plan of several Tasks, give it one **Go** (below).
4. **Read the pull request** in Forgejo and merge it yourself.

### One real Task, and how to check it

[`docs/example/`](docs/example/README.md) holds what one real green Task left behind: Task 249 of a benchmark project, which added a German dialect to a bookkeeping package's CSV export on 2026-12-17. [Its pull request body](docs/example/t249-pull-request.md) is shown as the Scheduler assembled it: who wrote the tests and who the implementation, the frozen test file, each acceptance criterion with its tests, the red/green matrix, the coverage and mutation score of the changed lines before and after the Mutation Worker, and the whole suite against the base commit. [Its Evidence Package](docs/example/t249-e1/) is the sealed record, as it was sealed. Check it from the root of a clone, once the application image is built (`docker build -f docker/app/Dockerfile -t tomsquad-app .`). [The project's repository](docs/example/f1-ledger-fix.bundle) is beside it as a git bundle; `verify.sh` takes a directory, so clone it first:

```bash
git clone docs/example/f1-ledger-fix.bundle ../f1-ledger-fix
scripts/verify.sh docs/example/t249-e1 --repo ../f1-ledger-fix --root e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265
```

```
Evidence package /package
Task 249 execution 1 of f1-ledger-fix — recorded outcome: green

  CONFIRMED    chain                     503 entries, each linked to the last
  CONFIRMED    blobs                     183 blobs match their hashes
  CONFIRMED    files                     30 files match the log
  CONFIRMED    manifest                  root e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265
  CONFIRMED    complete                  nothing was lost while recording
  CONFIRMED    anchor                    the root is the one given
  NOT CHECKED  signature                 the package is unsigned
  CONFIRMED    verdicts                  30 gate verdicts, as the log recorded them
  CONFIRMED    spec                      the stored specification hashes to f6375be7c2ed952a9f706595eb21687654d3386dfea143fe6af4c08c39454777
  CONFIRMED    approval                  version 1, approved by panel at 2026-12-17T16:13:04.310780+00:00
  CONFIRMED    green report              junit/attempt-840.xml holds 17 tests, 0 failed, 0 errors
  CONFIRMED    red report                junit/attempt-839.xml holds 17 tests, 17 failed, 0 errors
  CONFIRMED    matrix                    21 tests, each as the stored reports say
  CONFIRMED    strengthen                4 appended tests, each passes on the implementation and fails against a surviving mutant; 3 mutants now killed, 0 left
  CONFIRMED    criteria                  9 criteria, each traced to its tests
  CONFIRMED    regression                170 tests on the base commit, 187 on the implementation: every test that passed before passes now
  CONFIRMED    commits                   base f0b6200a0e52, test cafec0d37a2f, implementation 7eab19f7b581, head 39beb00d1e11 — the head is in the given repository
  CONFIRMED    diff test 1.1             1 changed paths, as recorded
  CONFIRMED    diff implementation 2.1   1 changed paths, as recorded
  CONFIRMED    diff crosscheck 3.1       0 changed paths, as recorded
  CONFIRMED    diff strengthen 3.1       1 changed paths, as recorded
  CONFIRMED    paths test 1.1            every changed path is the Worker's own, none protected
  CONFIRMED    paths implementation 2.1  every changed path is the Worker's own, none protected
  CONFIRMED    paths crosscheck 3.1      every changed path is the Worker's own, none protected
  CONFIRMED    paths strengthen 3.1      every changed path is the Worker's own, none protected
  CONFIRMED    append strengthen 3.1     every changed file holds what it held before, and more after it
  CONFIRMED    test changes              0 existing tests changed in the test Stage, 0 after it — as the package says
  CONFIRMED    retired tests             the Task retired no existing test
  CONFIRMED    frozen at implementation  1 frozen files hold their hashes
  CONFIRMED    frozen at head            1 frozen files hold their hashes
  NOT CHECKED  red run                   this Docker daemon does not hold the image sha256:57d9d555f2cb58a313287e0760fcc6a8d288dd5fd68d090922b27d9cd3526954
  NOT CHECKED  green run                 this Docker daemon does not hold the image sha256:57d9d555f2cb58a313287e0760fcc6a8d288dd5fd68d090922b27d9cd3526954

NOT CONFIRMED — nothing was refuted, but not every point could be checked.
```

Nothing was refuted, and the command does not yet confirm the whole package: it exits with 2 because the red run and the green run could not be made again. They need the Worker image the Task ran in, by its id; only the machine the Task ran on holds it, and it is not published yet. A full confirmation needs that image. Every other point is confirmed, the commits and the gates judged on git's own diffs included; the signature is reported because the package is unsigned and does not count against it. [`docs/example/README.md`](docs/example/README.md) has the details.

### A plan of several Tasks

The Tasks one planning session filed are a **plan**. For a plan of N Tasks that runs cleanly you act 3 + N times, and each time because the decision is yours:

1. **Order.** Tell the Planner in the Planning view what you want.
2. **Yes.** The Planner proposes the Tasks; answer yes, and it files them, parked, on the view's rail.
3. **Go.** **Go** on the rail shows every draft's Specification on one sheet, approves each one with the hash of the text shown, and releases every Task of the plan. It is one action, all or nothing: a Specification that changed in between, an open question of the Planner or a `protected` Task refuses all of it, and then nothing is approved or released. A `protected` Task is approved by itself first, where its approval names its Protected Paths; Go then releases it with the rest.
4. **One merge per Task.** Each Task ends in its own pull request. Read it, then merge it yourself: in Forgejo, or with `docker compose --profile tools run --rm -e FORGEJO_USER_TOKEN cli merge <slug> <number>`. Nothing in this flow merges a pull request you did not merge, one by one. A pull request that carries advisory Findings, an Independent Review with a note or a regression of the whole suite (below) says so in its first line, **Read this first**, and the Home view's **To merge** list shows the same words beside it, with a blocker's pull request before the ones that wait on it. A reviewer that failed is named in its section with the reason. A Task that waits on another is not workable until that one is merged, so it starts after your merge of its blocker.

Beyond these you act only when a Task fails or the Planner asks a question. The rail says how many of the plan's Tasks do not wait on each other. How many run at once is the project's `concurrency_limit` (default 1). Raising it costs what it says: more Sandboxes in memory at once and more requests against the same model's rate limit.

Beside Go, the rail keeps its two halves: **Approve all** approves every draft of the plan the same way and releases nothing, and **Release all** queues every approved Task of the plan.

`cli merge` takes one pull request and has no form that merges more. Its guard refuses a draft, a pull request that is not a Task's of the project, a change under `sorry/` and a frozen test file that differs from the queue's record. It reaches the forge at its address inside the stack, as the builder does, never at `FORGEJO_ROOT_URL`, the address your browser opens.

### When a Task waits, runs too long or breaks another

- **A Task that waits on a cancelled or failed one** will never be workable as it stands: a cancelled blocker releases nothing by itself, because only you or the Planner know whether the waiting Task still makes sense without it. The board card says "Waits on Cancelled #N", the Planner's `board_status` lists it under `stalled`, and cancelling a Task names the Tasks now waiting on it. Remove the relation with **Unlink** beside it in the Task view; the Planner can do the same with `unlink_blocking`, but only for a Task that is still parked, because a queued Task with no blocker left would start at once. Every unlink is an audit row.
- **A Task that is claimed or building** cannot be cancelled, but it can be **stopped** from its Task view. The stop is bound to the execution you saw and takes effect at the next Worker boundary: a running Worker finishes its turn, the next one never starts, and the Task ends `cancelled` with its Evidence Package sealed and no pull request. The attempt that never ran counts as infrastructure, not as a model failure.
- **A Task that breaks another one's tests.** Each Task's gates run its own Acceptance Command. With `gates.regression.mode` (default `advisory`) the Scheduler also runs the project's whole suite — its Acceptance convention without a selector — on the base commit and on the green implementation; a test that was green before and is not now is a regression. `advisory` names it in the pull request, the Evidence Package and `verify`, for you to read before you merge; `required` refuses the implementation with the names; `off` runs nothing.
- **The Planner proposes a Decision Record entry** with `propose_decision`; the builder appends it on a branch of its own and opens a pull request with the Bot Account, which you merge or close in Forgejo. The Docs view shows the record with its commit, its entries and its broken or missing links.

To stop: `docker compose stop`. `docker compose down -v` deletes the queue and every named volume.

### What is not verified, and what is rough

- This quick start is written from `docker-compose.yml` and the code. It has not been run on a clean machine from this public tree.
- The system was developed on Linux. Nothing here has been tested on macOS or Windows hosts.
- Model quality decides the outcome. A small model will produce many failed Tasks; a failed Task is a normal, visible result (a draft pull request with a Failure Report), not a fault of the installation.
- A Stage is declared as a list of Workers, but running several Workers of one Stage in parallel is not built; Tasks run in parallel across a project up to its `concurrency_limit`.
- The stack terminates no TLS. The defaults publish every port on loopback only; putting it on a network is your decision and your reverse proxy.
- The illustrated manual in [`manual/`](manual/README.md) was captured from an earlier version and differs from the current panel in places it lists itself.

## Tuning a project

Each project is one YAML file in the deployment folder, which the services see as `config/projects/<slug>.yaml`. The panel's **Project settings** view reads and saves it: the retry budgets, the Acceptance Command's timeout, a token ceiling, the size of a Sandbox, the default Worker of each Stage, and — for every Worker the project can run — its turn limit, its timeout, its model and guidance added to its briefing. A project can also add gates of its own: commands the Scheduler runs after a Stage in a fresh sealed Sandbox, such as a linter or a type check. Two switches turn the project's documentation (`docs.enabled`) and its Architecture Model (`architecture.enabled`) off and on again; a project created with *New project* starts with both on, and one whose file leaves a section out has it off.

Three things hold whatever a project sets. The built-in gates — allowed paths, frozen files, tests fail, tests pass and the report gate — are not settings and cannot be switched off. An agent cannot change a setting: the Planner can propose one, and it takes effect only when you approve it. And a saved change applies to the next Task the project claims, never to one that is already running.

### The Decision Record: one file every agent reads

A project can keep its decisions in one Markdown file in its own repository — `DECISIONS.md`, or the path its project file names under `decisions:`. An entry says what was decided and links the place it lives: "the architecture is modelled in Structurizr" links the workspace, "amounts are read as the contract says" links the contract. It is where an agent learns where things are, what was decided and how it is done here; everything else is found from it by following a link.

```markdown
## D1 — The architecture is modelled in Structurizr
The model is [the workspace](docs/architecture/workspace.dsl). Read it before you add a module.
```

What makes it the single source rather than one more document:

- **Every agent is given the same text.** The Scheduler reads the file at the commit a Task starts from and puts it into every Worker's briefing; the builder records it for each new head of the default branch, and the Planner's system message carries that record. Nobody has to remember to open it.
- **Only you change it.** The file is a Protected Path for every Worker. An entry gets in by your own commit, by your merge of the Planner's proposal, or by a `protected` Task that changes only the record and whose approval names it. The Planner proposes an entry with its `propose_decision` tool — a heading, the text and the path it links; a link to a file the default branch does not hold is refused at once — and the builder appends exactly that entry on a branch of its own and opens a pull request with the bot account. No Worker and no model touch it, and nothing merges it but you, so this is also how a project without tests gets its entries: a `protected` Task still needs a green test suite on the default branch. The proposal changes the record and nothing else; a glossary or a contract an entry links is changed by a Task or by you.
- **You see it in the panel.** The Docs view shows the record the builder read at the default branch's head — its commit, its entries with their links, the links that name no file and the files it should link and does not — and the Planner's proposals with their pull requests. A Task's pull request names the path and the hash of the record its Workers were given.
- **The links are checked, without a model.** A link that names no file at the commit is listed beside the text; an architecture model the project switched on and the record does not link is listed too; and a change that removes a file an entry links carries the advisory Finding `decisions-orphaned`.
- **It is evidence.** A Task's Evidence Package holds the text its Workers were given, and `verify` compares its hash with the file at the base commit.

The record is an index: it holds at most 64 KiB, an agent is given its first 8,000 characters, and detail belongs in the files it links.

Which model a Worker uses is set per **Agent Profile** (the files in `profiles/`: role, prompt, tools, limits) in the panel's Endpoints view; a profile without its own endpoint uses `WORKER_BASE_URL` and `WORKER_MODEL_ID`.

**The recommended configuration is mixed.** Give a strong model to the Planner, the test writers (`testwriter`, `testwriter-small`, `testwriter-security`), the Cross-check (`crosscheck`) and the reviewer (`reviewer`), and a cheap one to the implementer (`implementer-small`), the reporters (`reporter`, `reporter-small`), the docs Worker (`docwriter`) and the model Worker (`modelwriter`). This rests on the runs of December 2026, in which a cheap model's implementation attempts mostly passed and its test-writing attempts mostly failed; not yet measured are the mixed configuration in a whole run (its one run so far was cut short) and whether a cheap implementer writes code that is harder to maintain. Leave the Holdout Suite off; nothing is recommended for its model. The models stay your settings: nothing in this repository chooses one. [`docs/BENCH.md`](docs/BENCH.md) has the three configurations the benchmark runs and every measured run of the Standing Suite with its date and configuration.

Models are reached over OpenAI Chat Completions, with one exception: the catalog's `anthropic-native` provider sends a request with Anthropic's own SDK. A Worker's loop resends its whole conversation on every turn; with this provider the system prompt, the tools and the conversation so far are read from Anthropic's prompt cache at a fraction of the input price, the reasoning level is sent as `output_config.effort`, and a refusal is read as one. It needs `ANTHROPIC_API_KEY` in `providers.env`, and `config/prices.yaml` prices cached tokens apart.

## Releasing the stack

`docker compose up -d` is enough to run it. For a deployment you want to be able to roll back, the `release` service records what it deploys:

```bash
docker compose run --rm release release plan     # computes the manifest, runs the pre-flight, writes nothing
docker compose run --rm release release apply    # records the manifest, starts the stack on exactly those images, files a smoke Task
docker compose run --rm release release status
docker compose run --rm release release rollback
```

`agentctl release <task-id>` (through the `cli` service: `docker compose run --rm cli release 42`) is a different command that releases a *Task*.

## Deploying a commit

`scripts/deploy.sh <target> <branch|commit>` moves an environment — `dev`, `test`, `live`, each a Compose project of its own, several on one host — to another commit, step by step: it asks the CI, runs the stack and e2e tiers in a throwaway, drains the builder and waits for running Tasks, dumps the queue's database, checks the commit out, brings the stack up and checks its health. A step that fails after the checkout is rolled back, with the database put back from the dump when the failed commit had migrated it. It prunes nothing and takes no project down. The panel's **Deploy** view asks the host's runner for the same thing and shows it as it happens. [`docs/DEPLOY.md`](docs/DEPLOY.md) has the targets file, the steps and the set-up.

## Checking a result

Every Task Execution leaves an **Evidence Package**: every model request and reply, tool result and gate verdict in order and hash-chained, with the specification, the JUnit reports, the image's id and the Task's commits, under one root the pull request repeats. `scripts/verify.sh <package> --repo <repository> --root <root>` checks one with Docker alone — the chain, the commits against git, and the gates run again in the recorded image — and answers confirmed or refuted, point by point. [`docs/EVIDENCE.md`](docs/EVIDENCE.md) has the format, the points and the optional signature, and [`docs/example/`](docs/example/README.md) holds one real package to try it on.

### What "green" has to mean

Beyond *red, then green*, a Task is held to proofs its project can set ([`docs/PROOFS.md`](docs/PROOFS.md)): every new or changed test must have been red in a run that collected it — at an assertion or by a crash — (a test file that could not import is run again with the implementation stubbed, and a test that passes there proves nothing), every acceptance criterion has an id and needs a test that names it, the green run is repeated and a test that does not repeat itself is flaky, an existing test that a Task of type `change` changed or removed is run unchanged against the finished implementation and must fail there, and the coverage and mutation score of the changed lines — and, when switched on, a hidden suite written from the specification — are reported in the pull request. A reviewing Task's proof is for the commit it started from: **Prove on main** has the merge queue replay the branch onto today's default branch and run every gate again, with no model, before the human merges. The queue merges nothing.

A Task has a **type**. A `feature` is the above, and it leaves every existing test as it is. A `change` is a feature that replaces a rule: it is the one type that may change or remove an existing test, and the owner is told so in words when approving it. A `refactor` writes no test: no test file may change, the whole suite is green before and after, the public interface of the changed files stays the same and the mutation score does not fall. A `protected` Task changes a Protected Path, which only the owner's approval of that Task allows, and its pull request shows that diff on its own.

### Local models: an open experiment

Whether the squad can work with local models is not known yet. What there is:

- **What is configured.** A local OpenAI-compatible server (llama.cpp's server, vLLM, Ollama, or the generic `local` provider) is configured like any other provider, with its context window, maximum output, request timeout and a compact briefing for a small window. Saving an endpoint probes what the model can do and refuses one that cannot serve the profile. `compose.local.yml` adds an optional model server to the stack, and a project can run without internet (`sandbox.offline`). [`docs/LOCAL.md`](docs/LOCAL.md) has the audit behind it, the measured cost of each role and the steps.
- **What was measured.** One trial, on 9 December 2026: a 4B model on a CPU, under an ageing rule that has since been removed. No Task turned green; no test attempt passed. The chain around the model held: every failure was traced to the model, the infrastructure or the configuration, and `verify` confirmed every Evidence Package ([`docs/NIGHT.md`](docs/NIGHT.md)).
- **What is not known.** Whether any local model carries the test Stage: writes tests that fail for the right reason before the implementation exists.
- **How to help.** After the one-time set-up in [`docs/LOCAL.md`](docs/LOCAL.md) ("A Local Trial"), run a Local Trial on your machine: `python3 scripts/bench/host.py --here trial --preset cpu`, or `--preset gpu`. It writes a result file, `result.json`, with a readable copy `result.md` beside it; report it with the GitHub issue template "Local model result".

## Measuring a change

`scripts/bench` is the regression benchmark: a fixed set of Tasks on a small package with known faults, filed in a project of its own in a test environment and released one at a time under a budget. It reports how many ended green and how many on the first try, what a hidden check suite per Task — never shown to a Worker — says about each, the cost from the `model.response` events priced with `config/prices.yaml`, and which pull requests could not be merged together. Run it before a release and after a change to prompts, profiles or providers: [`docs/BENCH.md`](docs/BENCH.md).

## Data and backups

This section is the backup and restore procedure. The store names are the ones
`docker-compose.yml` uses.

State is kept in thirteen stores, and they are one set rather than thirteen
independent copies: a Task's history is its rows in the Queue, and the sink's
`blobs/` are the full transcripts and command output those rows point at, so the
queue and the sink are copied together and put back together. The Queue, the sink,
the checkouts and Forgejo's own data are classified as **containing Target Project
source** — transcripts, diffs and command output — so they are backed up and
access-restricted exactly like the Target Projects themselves.

### The inventory

| Store | Where it lives | What it contains | How it is backed up |
|---|---|---|---|
| `tomsquad-pgdata` | the `pgdata` named volume, mounted at `/var/lib/postgresql/data` by `postgres` | the Queue: Tasks, Stages, Attempts, gate verdicts, claims, leases, frozen test hashes, metrics, the `events` rows every component reports to, `planner_sessions` and `planner_events` — the Planner's own sessions, append-only — and the cluster's roles, where the services' logins live | a file-level copy of the stopped data directory (step 2), not a `pg_dump`: the roles are part of the cluster rather than of the database, and a `pg_dump` of one database does not carry them |
| `tomsquad-builder-data` | the `builder-data` named volume, written by `builder` and read-only to `panel` | `/var/lib/tomsquad/checkouts` — the Scheduler's checkouts, one per Task — `/var/lib/tomsquad/debug`, the sink: one directory per Task execution, with its event files and its `blobs/` — and `/var/lib/tomsquad/evidence`, one sealed Evidence Package per Task execution ([`docs/EVIDENCE.md`](docs/EVIDENCE.md)), which nothing prunes | `tar` through the `builder` service (step 3). The checkouts can be rebuilt from Forgejo; the sink and the Evidence Packages cannot |
| `tomsquad-secrets` | the `secrets` named volume, written by `bootstrap` and read-only to `builder` | `forgejo-bot-token`, mode 600 — the bot's Forgejo token, the credential the builder and the projector read | `tar` through the `bootstrap` service (step 4). It belongs with `forgejo-data`: `bootstrap` reuses the token only while that forge still accepts it |
| `tomsquad-skills` | the `tomsquad-skills` named volume, written by `panel` alone and read-only to `tph` | the approved Planner skills, as the rendered files TPH reads | `tar` through the `panel` service (step 5) — or leave it out: the panel rebuilds the volume from the Queue, so the `tomsquad-pgdata` copy is enough |
| `./forgejo-data` | the host directory bind-mounted at `/data` by `forgejo` and `forgejo-admin` | the forge's own state: `forgejo.db` and its write-ahead log, `git/` with every repository, and the accounts, the bot's among them | `tar` through the `forgejo` service (step 6). Stopping the forge first matters: the database is SQLite with a write-ahead log, so a copy taken while it writes can be torn |
| `./profiles` | the host `profiles/` directory, read-only to `builder` and `tph` and read-write to `panel` | the committed Agent Profiles, one `<slug>.yaml` per Target Project, and the example Endpoint Settings file; a deployment's own Endpoint Settings are mounted over `profiles/endpoints/` from the `endpoints` row below | nothing to do — the profiles are committed and come back with the checkout |
| `./prompts` | the host `prompts/` directory, read-only to `builder` and `tph` and read-write to `panel` | the committed Worker prompts, plus the human-approved custom prompts the panel writes and the `builder` and `tph` read; the custom ones are not in Git and nothing rebuilds them | copy the directory (step 7). The committed prompts come back with the checkout; the custom ones do not |
| `../tommys_squad.deploy/endpoints` | the deployment folder beside the checkout, mounted at `/srv/profiles/endpoints` — read-write to `panel`, read-only to `builder` and `tph` | each Agent Profile's Endpoint Settings and the provider catalog: deployment values, named in the profiles and never committed. The repository's own `profiles/endpoints/` holds the example and nothing else | copy the directory (step 7). It is not in Git and nothing rebuilds it |
| `providers.env` | the repository root, the optional Compose `env_file` of `builder` and `tph` | the provider API keys the Endpoint Settings resolve by name; never committed | copy the host file (step 7). A deployment that keeps no provider keys has none |
| `./config` | the host `config/` directory, read-write to `panel` and read-only to every other service | the provider catalog, prices, the example case and the searxng settings, and under `config/projects/` the template and the two rigs the repository ships (`proof`, `smoke`). No deployment's project is here: the deployment's `projects` folder (next row) is mounted over `config/projects/` | nothing to do — it is committed and comes back with the checkout |
| `../tommys_squad.deploy/projects` | the deployment folder beside the checkout, mounted at `/srv/config/projects` — read-write to `panel` and `bootstrap`, read-only to `builder`, `tph` and `cli` | the project files — which projects exist, each with its consent and its settings. New project writes `<slug>.yaml` here and Delete removes it; `bootstrap` copies a shipped rig in once, when the deployment does not have it. A project is also in the queue's `projects` table once `bootstrap` has run, but the file is the source of truth and nothing rebuilds it | copy the directory (step 7). It is not in Git and nothing rebuilds it |
| `../tommys_squad.deploy/deploys` | the deployment folder beside the checkout, mounted at `/srv/deploys` — read-write to `panel`; written on the host by `scripts/deploy.py` | the deploy record: the requests the panel files, each deploy's steps and log, the audit log, and what the runner published for the Deploy view. It is history and not state: nothing reads it to run the stack | copy the directory if the history matters (step 7 does not include it). Nothing rebuilds it, and nothing breaks without it |
| `../tommys_squad.deploy/evidence-keys` | the deployment folder beside the checkout, mounted at `/run/tomsquad/evidence-keys` — read-only to `builder` | the key Evidence Packages are signed with, when the owner created one and named it in `EVIDENCE_SIGNING_KEY`; empty otherwise. Nothing in this repository writes here | copy the directory with the other deployment folders (step 7) if it holds a key. A lost key signs no new package; the packages it signed are still checked with its public half |
| `.env` | the repository root, read by Compose | every deployment value and secret: the database passwords, the Forgejo admin's credentials, the Worker and Planner endpoints and keys, the panel password; never committed | copy the host file (step 7). It has to come from the same backup as `tomsquad-pgdata`: the owner's password lives in the cluster, and Compose authenticates with this file |

**Taking a backup.** Stop every service first, so the stores are still and agree
with each other, and write the copies to a directory outside the repository.
`--user root` is what lets `tar` read every file in a volume and keep each file's
owner in the archive.

1. `docker compose stop`
2. the queue: `docker compose run --rm --no-deps --user root postgres sh -c 'tar czf - -C /var/lib/postgresql/data .' > backups/tomsquad-pgdata.tgz`
3. the sink and the checkouts: `docker compose run --rm --no-deps --user root builder sh -c 'tar czf - -C /var/lib/tomsquad .' > backups/tomsquad-builder-data.tgz`
4. the bot token: `docker compose run --rm --no-deps --user root bootstrap sh -c 'tar czf - -C /run/tomsquad/secrets .' > backups/tomsquad-secrets.tgz`
5. the approved skills: `docker compose run --rm --no-deps --user root panel sh -c 'tar czf - -C /srv/skills/planner .' > backups/tomsquad-skills.tgz`
6. the forge: `docker compose run --rm --no-deps --user root forgejo sh -c 'tar czf - -C /data .' > backups/forgejo-data.tgz`
7. the host stores: `tar czf backups/host-state.tgz .env providers.env prompts -C ../tommys_squad.deploy projects endpoints` — drop `providers.env` if this deployment keeps no provider keys; the project files are small, the deployment's `projects/` is what a project leaves nowhere else, its `endpoints/` is every profile's Endpoint Settings, and `prompts/` holds the human-approved custom prompts the panel wrote
8. `docker compose up -d`

### Restoring

Put the same stores back, in this order. The order is not cosmetic: the bot
token only works against the forge that issued it, the sink's blobs are what the
queue's `events` rows point at, and `bootstrap` runs on the first `up`.

1. `docker compose down` — never `down -v`, which deletes the named volumes — and put the host files back into the clone: `.env` and `providers.env`. `./profiles` and `./config` are committed and come back with the checkout.
2. the deployment's own folders, beside the clone: `tar xzf backups/host-state.tgz -C ../tommys_squad.deploy projects endpoints` puts back `../tommys_squad.deploy/projects` — the project files, each with its consent and its settings — and `../tommys_squad.deploy/endpoints`, every profile's Endpoint Settings. Neither is in Git and nothing rebuilds them.
3. the custom prompts: `tar xzf backups/host-state.tgz prompts` puts `prompts/` back from the same host backup — the committed Worker prompts come back with the checkout, and this restores the human-approved custom prompts the panel wrote, which are not in Git and nothing rebuilds.
4. `tomsquad-pgdata`: `docker compose run --rm --no-deps --user root postgres sh -c 'tar xzf - -C /var/lib/postgresql/data' < backups/tomsquad-pgdata.tgz`. The whole cluster comes back — the roles and `schema_migrations` with it — so `bootstrap` finds the migrations applied and no grant missing.
5. `tomsquad-builder-data`: `docker compose run --rm --no-deps --user root builder sh -c 'tar xzf - -C /var/lib/tomsquad' < backups/tomsquad-builder-data.tgz`.
6. `tomsquad-secrets`: `docker compose run --rm --no-deps --user root bootstrap sh -c 'tar xzf - -C /run/tomsquad/secrets' < backups/tomsquad-secrets.tgz`.
7. `./forgejo-data`: `docker compose run --rm --no-deps --user root forgejo sh -c 'tar xzf - -C /data' < backups/forgejo-data.tgz` — the repositories and the accounts, and with them the bot the token in step 6 belongs to.
8. `tomsquad-skills`: `docker compose run --rm --no-deps --user root panel sh -c 'tar xzf - -C /srv/skills/planner' < backups/tomsquad-skills.tgz` — or skip it and let the panel rebuild the volume from the Queue.
9. `docker compose up -d`: `bootstrap` runs, finds the migrations applied and the roles present, sets their passwords from `.env` again, keeps the restored bot token, and `builder`, `panel` and `tph` start after it.
10. `../tommys_squad.deploy/evidence-keys`, if the deployment signs its Evidence Packages: put the directory back beside the clone before step 9, or the builder seals unsigned packages until it is there.
11. `../tommys_squad.deploy/deploys`, if a copy was kept: put the directory back beside the clone. It is the history of deploys and their logs; the stack runs without it, and the Deploy view then starts with an empty history until its runner publishes again (`python3 scripts/deploy.py publish`).
12. Check the projects: the selector lists every project in the deployment's `projects/`, because `bootstrap` in step 9 copied each file into the Queue's `projects` table.
13. Check the restore: the board lists the Tasks with their Stages, the sink's `debug/` holds the directory of the last execution whose `events` rows are back, and the Planner's sessions are in the Queue (`planner_sessions`) with the `tomsquad-pgdata` copy.
14. Take a new backup: the stores are live again, and the next recovery would otherwise get whatever is left.

## Running the tests

The tests run inside the application image through the `check` service, so they need the deployment folder and `.env` from the quick start, and they start `postgres` if it is not running. Each test worker gets its own throwaway database.

```bash
docker compose run --rm check                                          # the default scope
docker compose run --rm check "python3 scripts/run_checks.py --full"   # every test, then every checker
```

The default scope runs every test that needs no Docker socket, then the Docker-tier tests of the files your uncommitted change can reach (`scripts/affected.py` works that out), then every `scripts/check_*.py`. `--full` runs all tests. Use `--full` before you open a pull request.

The stack and e2e tiers drive a running stack, so they are not run against a deployment. `python3 scripts/throwaway.py run --ref <commit>` brings that commit up as a second Compose project — its own names, generated secrets, no provider key — runs both tiers in it (`--browser` adds the browser pass) and removes it again; it is safe beside a deployment on the same host. [`docs/CI.md`](docs/CI.md) sets up Forgejo Actions on the deployment's server, which runs the gate and these tiers on every push.

Three suites are never part of either and run only when asked:

| Switch | What it runs | Cost |
|---|---|---|
| `run_checks.py --browser` | the panel's tests in a headless Chromium (`tests/browser`, the `browser` service) against the running stack | minutes, and a Chromium download when the image is built |
| `TOMSQUAD_WORKFLOW=1` with `run_checks.py --workflow` | one real Task end to end against the running stack and a real model (`tests/workflow`) | money; see [`docs/RUNNING-the-workflow-test.md`](docs/RUNNING-the-workflow-test.md) |
| `TOMSQUAD_PUBLIC=1` with `run_checks.py --public` | a Task on an imported open-source repository, graded by that repository's own held-back test | money |

A single checker can be run on its own, for example `docker compose run --rm check "python3 scripts/check_module_index.py"`.

## Where the documents are

| Document | What it is |
|---|---|
| [`CONTEXT.md`](CONTEXT.md) | The glossary: every term this project uses in a fixed sense |
| [`docs/MODULES.md`](docs/MODULES.md) | One line per Python module and one per panel route; a checker keeps it in step with the tree |
| [`docs/RUNNING-the-workflow-test.md`](docs/RUNNING-the-workflow-test.md) | How to run the live end-to-end suite, what it needs and what it leaves behind |
| [`docs/RUNBOOK-external-client.md`](docs/RUNBOOK-external-client.md) | Publishing the board to an outside MCP client: what it exposes and how to set and rotate its token |
| [`manual/`](manual/README.md) | An illustrated operator's manual with screenshots, captured from an earlier version |
| [`planner_panel/README.md`](planner_panel/README.md) | The panel: what it serves and how its frontend is laid out |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to set up, test and send a change |
| [`AGENTS.md`](AGENTS.md) | The same working rules, addressed to a coding agent working in this repository |
| [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) | Credits for ideas taken from other projects |

## Repository layout

```
agentctl/              the builder: Scheduler, queue, Sandbox, Worker loop, gates, Forgejo client, CLI
agentctl/tph/          the Planner's harness: sessions, the loop, the HTTP service
agentctl/research/     the Planner's web reader
agentctl/migrations/   the database schema, as numbered SQL files
planner_panel/         the panel: server, routes, the proxy to tph, and the frontend under public/
profiles/              Agent Profiles: role, prompt, tools, limits
prompts/               the system prompts the profiles name
templates/             the Task Briefing and the report forms
config/                the project template and the two shipped projects, prices, the provider catalog
docker/                the application, Worker, browser and search-engine images
scripts/               the test runner, the checkers and operational scripts
tests/                 the test suite
docs/, manual/         the documents above
```

## Licence

Copyright (C) 2026 Thomas Schweder

tommy's squad is licensed under the GNU Affero General Public License, version 3 (AGPL-3.0); the full text is in [`LICENSE`](LICENSE). If you run a modified version as a network service, the licence requires you to offer its users the modified source.

No third-party source code is included. [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) credits the projects whose ideas were re-implemented here.
