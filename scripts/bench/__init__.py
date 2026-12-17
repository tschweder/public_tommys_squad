"""scripts/bench — the regression benchmark.

A fixed set of Tasks is filed in a project of its own, released one after the
other under a budget, and measured by things no Worker saw or wrote:

- **a hidden check suite per Task**, derived from the Task's specification and
  kept here, in the Manager Repo — the Task's own tests are the test Worker's,
  and a Worker that writes weak tests passes them;
- **the cost**, from the `model.response` events the agent loop emitted, priced
  with `config/prices.yaml`;
- **a merge simulation**: every pull request merged in order into one tree,
  with the conflicts named and the whole suite — the repository's tests and
  every hidden check — run on what merged.

    python3 scripts/bench/host.py <target> setup --project bench-shop
    python3 scripts/bench/host.py <target> run --project bench-shop --budget 2.00

It runs **inside** a deployment, as the `check` service does (`host.py` builds
that command for a deploy target): it files Tasks through the Planner's own
door, releases them as the human's command does, and grades in sealed
Sandboxes. It spends money on real models, so it belongs in a test environment
— `host.py` refuses a protected target — before a release and after a change to
prompts, profiles or providers. `docs/BENCH.md` has the set-up.

The modules: `suite` (the Tasks, the seed, the hidden checks, as files),
`costs` (events × prices), `report` (the JSON document and its Markdown, with
the comparison), `run` (the run itself), `host` (the command for a target).

A suite of the second kind is driven by an **order** to the Planner instead of
pre-written Tasks, and has an owner who merges (`docs/BENCH.md`, "Order-driven
suites"):

    python3 scripts/bench/host.py <target> drive <command> --run <run> ...

Its modules: `orders` (the projects, waves, orders, hidden checks and
Reference Solutions, as files), `grading` (the hidden checks of one wave),
`record` (a run's directory and the stored Owner Policy), `actions` (the
Action Log), `owner` (the owner's actions, one command each), `panel` (the
panel's routes as the owner reaches them), `merge_step` (one pull request
through the human's own merge tool), `money` (the money guard), `arms` (an
arm's configuration, given at run time), `claude_code` (the arm that runs
Claude Code alone), `review` (the blind review), `watch` (what waits for the
owner), `facts` (the report's numbers, from the queue's own tables) and
`drive` (the commands).

A Local Trial runs a few Tasks of a suite on a tester's own machine and writes
one result file made to be shared (`trial`, docs/LOCAL.md):

    python3 scripts/bench/host.py --here trial --preset cpu
"""
