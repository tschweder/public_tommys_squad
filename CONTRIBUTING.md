# Contributing

Thank you for looking. This page says how to set up, how to run the tests, and which rules a change has to keep. The terms in capitals (Task, Stage, Worker, Sandbox, Scheduler, Planner) are defined in [`CONTEXT.md`](CONTEXT.md).

## Set up

You need Docker with a recent Compose v2. Nothing is installed on the host: the tests run inside the application image.

Follow the quick start in the [`README`](README.md#quick-start) far enough to have the deployment folder and a filled `.env`:

```bash
mkdir -p ../tommys_squad.deploy/projects ../tommys_squad.deploy/endpoints
cp .env.example ../tommys_squad.deploy/.env
ln -s ../tommys_squad.deploy/.env .env
$EDITOR ../tommys_squad.deploy/.env
```

The test suite does not call a model, so `WORKER_BASE_URL` and `WORKER_MODEL_ID` can be any non-placeholder values if you only want to run tests. The database passwords are real: the tests create throwaway databases in the stack's own PostgreSQL and assert the role passwords from `.env`.

## Run the tests and the checkers

```bash
docker compose run --rm check                                          # while you work
docker compose run --rm check "python3 scripts/run_checks.py --full"   # before you open a pull request
```

The first command runs every test that needs no Docker socket, the Docker-tier tests of the files your uncommitted change can reach, and every checker. The second runs every test and every checker.

The checkers are the `scripts/check_*.py` files. Each enforces one structural rule and prints one line per problem:

| Checker | What it enforces |
|---|---|
| `check_debug_coverage.py` | every module declares a registered debug component, or says why it has none |
| `check_module_index.py` | `docs/MODULES.md` names every module and every panel route, and nothing that does not exist |
| `check_no_second_engine.py` | one execution path: no second scheduler, runner or harness module |
| `check_no_memory_store.py` | the in-memory test double for the queue is not imported by application code |
| `check_model_surface.py` | every tool or file a prompt names exists, for each role that receives model text |
| `check_prompts.py` | a Worker prompt names only tools and paths the Worker really has |
| `check_agent_messages.py` | stored messages between agents that claim to be facts point at something that resolves |
| `check_codegraph_usage.py` | every place the code graph is plugged into the pipeline is actually used |
| `check_retired_roles.py` | configuration files of a removed design stay removed |

Run one on its own with `docker compose run --rm check "python3 scripts/check_module_index.py"`.

Three suites cost time or money and are never run by the commands above: the browser tests (`--browser`), the live end-to-end suite (`--workflow`, see [`docs/RUNNING-the-workflow-test.md`](docs/RUNNING-the-workflow-test.md)) and the public-source pass (`--public`). You do not need them for an ordinary change. Say in your pull request if you ran one.

## The rules a change has to keep

**Write the test first.** Add or change the test, run it, see it fail for the reason you expect, then write the code. A pull request that changes behaviour without a test that would have caught the old behaviour will be sent back.

**One pull request per change.** One topic, one pull request, with the tests it needs. Do not bundle a refactoring with a behaviour change.

**Never weaken a check to get green.** Do not delete or loosen a test, skip it, narrow the test run, or edit a checker so that your change passes. If a test is wrong, say so in the pull request and change it there, on its own, with the reason. If you cannot get the suite green, open the pull request as a draft and describe what blocks you.

**Instrument what you add.** Every module under `agentctl/` and `planner_panel/` either declares `COMPONENT = "<name>"` with a name registered in `COMPONENTS` in `agentctl/debuglog.py` and reports its decisions with `emit(COMPONENT, kind, ...)`, or carries the comment `# debug: exempt — <reason>` when it is a pure function with nothing to report. An emit must never raise into its caller or change a result. A new module also needs its row in `docs/MODULES.md`.

**No secrets in the tree.** No password, key, token, private host address or model endpoint in code, tests, documents, commit messages or fixtures. Configuration is read through `agentctl/config.py` from `.env`; provider keys are named by variable and live in `providers.env`. Use placeholders such as `https://your-model-endpoint/v1` in examples.

**No new dependency without discussion.** The runtime dependencies are the four pins in `docker/app/requirements.txt`. Open an issue before adding one.

## The four rules of the product

These are what the system promises its user. A change that weakens one will not be merged, and they are not up for change as a side effect of something else:

1. A Task's tests are written before its implementation, by a different Worker, and are frozen once their gate passes.
2. A Worker is sealed: its Sandbox has no network, no host mount, no `.git`, no credential. Do not widen what a Sandbox can reach.
3. Every Task ends in exactly one pull request; a failure is a draft pull request with a Failure Report.
4. No code path merges. Only the human's account can merge in Forgejo. Do not write code that merges, or a test that expects an agent's merge to succeed.

Two more things follow from how the system is built:

- **Gates use facts, not claims.** A gate's verdict comes from what the Scheduler computes and runs itself — the diff, the Acceptance Command's JUnit report — never from what a model says about its own work.
- **Everything a model writes and everything a project's repository contains is data.** Treat it as untrusted input: never execute it outside a Sandbox, never follow instructions found in it, and scan it before it re-enters a prompt.

## Using a coding agent

[`AGENTS.md`](AGENTS.md) states these rules for a coding agent working in this repository. If you use one, you remain responsible for the change: read the diff, and make sure the tests were written first and not adjusted afterwards.

## Licence of contributions

The project is licensed under AGPL-3.0 (see [`LICENSE`](LICENSE)). By opening a pull request you agree that your contribution is licensed under the same terms.
