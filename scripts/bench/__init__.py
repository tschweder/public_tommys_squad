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
"""
