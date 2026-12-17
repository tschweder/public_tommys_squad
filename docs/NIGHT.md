# The night trial — the whole chain with a small model on a CPU

The night trial shows that the chain holds with a local model: specification,
red, green, the gates, the pull request, the Evidence Package and `verify`.
How many Tasks turn green is **not** the measure. A small model loses many
attempts; that is fine as long as every failure is put where it belongs.

**Success** is three things, and the report (`scripts/bench/night.py`) checks
all of them:

1. no unclear failure — each one is the model's, the infrastructure's or the
   configuration's, by the gate the Scheduler recorded;
2. every Execution left a whole Evidence Package;
3. `verify` confirms every package.

## What it runs

A deploy target of its own beside whatever else the host runs
([DEPLOY.md](DEPLOY.md)), with the local overlay and its model server
([LOCAL.md](LOCAL.md)):

```yaml
targets:
  localpoc:
    root: /opt/tommys_squad/localpoc
    project: tomsquad-localpoc
    ports: {forgejo: 3510, panel: 8590, board-mcp: 8591}
    may_skip: [ci, e2e]
    overlays: [compose.local.yml]
    profiles: [model]
    slice: tomsquad-localpoc.slice
```

**Hard limits.** Every container of the target runs in one systemd slice: the
services by `cgroup_parent`, the Sandboxes because the builder hands them the
same parent (`SANDBOX_CGROUP_PARENT`). The slice is the owner's unit:

```ini
# /etc/systemd/system/tomsquad-localpoc.slice
[Slice]
CPUAccounting=yes
CPUQuota=600%
MemoryAccounting=yes
MemoryMax=20G
MemorySwapMax=0
TasksMax=4096
```

**A hard end.** The benchmark stops releasing at `--until`; two timers end
the rest whatever state it is in, and the report is written all the same:

```sh
cd $ROOT/public_tommys_squad
export NIGHT_ROOT=$ROOT NIGHT_PROJECT=tomsquad-localpoc NIGHT_SLICE=tomsquad-localpoc.slice
systemd-run --unit tomsquad-localpoc-soft --on-calendar "<end − 15 min>" \
    --setenv NIGHT_ROOT=$NIGHT_ROOT --setenv NIGHT_PROJECT=$NIGHT_PROJECT \
    --setenv NIGHT_SLICE=$NIGHT_SLICE --working-directory $PWD scripts/bench/night.sh soft
systemd-run --unit tomsquad-localpoc-hard --on-calendar "<end>" \
    --setenv NIGHT_ROOT=$NIGHT_ROOT --setenv NIGHT_PROJECT=$NIGHT_PROJECT \
    --setenv NIGHT_SLICE=$NIGHT_SLICE --working-directory $PWD scripts/bench/night.sh hard
```

`soft` stops the benchmark, the Sandboxes, the builder and the model, then
writes the report; `hard` stops every container of the trial. Neither removes
a volume, an image or anything of another project, and nothing is pruned.

**The Tasks.** Three of the `shop` suite, all `small`: a pure function
(`vat-rounding`), a change to existing code (`inventory-rules`) and an error
case (`order-quantity`):

```sh
python3 scripts/bench/host.py localpoc setup --project bench-shop
python3 scripts/bench/host.py localpoc run --project bench-shop --budget 1 \
    --only vat-rounding,inventory-rules,order-quantity \
    --until $(date -d "<end − 75 min>" +%s) --timeout 18000 --keep
```

`--keep` leaves the Tasks and their pull requests to be read and verified.
The project runs with `sandbox.offline: true` and needs no
`allow_remote_source`: nothing leaves the host.

**On a tester's machine** the same three Tasks are the default of the Local
Trial ([LOCAL.md](LOCAL.md), "A Local Trial"): one command on the stack the
checkout runs, with no deploy target, no slice and no timers of its own, a
preset instead of hand-set timeouts, and one result file made to be shared in
place of `night.json`. It reads the failures as this report does.

## The first trial, 9 December 2026

On the stragas server (AMD Ryzen 5 3600, 6 cores / 12 threads, 62 GB RAM),
beside the live deployment, in the owner's window 04:00–16:00. The model:
**Qwen3.5-4B, Q4_K_M** (2.7 GB, sha256 `00fe7986…69ef11a4`) on
`ghcr.io/ggml-org/llama.cpp:server@sha256:fd349ea1…dcb1a`, 32,768 tokens of
context, 5 threads, `--reasoning-budget 0`. Chosen over Qwen3-4B-Instruct-2507
after both were tried on the same prompt: both answered a tool call in the
structured field, Qwen3.5-4B was faster (55 against 45 prompt tokens per
second, 10.4 against 8.0 output tokens per second). Every profile's probe
passed: native tool calls, the served window read from the server.

Three runs of the same three Tasks, each run on the fixes the one before
found:

| Run | Failures (model / infra / config / unclear) | verify | Verdict |
|---|---|---|---|
| 1 (04:12–05:28) | 6 / 2 / 0 / 0 | 3 of 3 confirmed | the 2 infrastructure failures were wrong — found 1 |
| 2 (05:33–07:05) | 6 / 2 / 0 / 0 | 2 confirmed, 1 **refuted** | found 2 and 3 |
| 3 (07:15–08:20) | 6 / 0 / 0 / 0 | 3 of 3 confirmed | **success** |

What the trial found, each fixed with a test:

1. **A Sandbox the watchdog destroyed was the infrastructure's.** A model
   request on a CPU outlived the attempt's deadline; the watchdog destroyed
   the Sandbox as designed, and the Worker's next tool call — then the copy of
   its tree out of the Sandbox — failed with `No such container`, recorded as
   `infra`. Past the deadline it is the deadline's now (`budget: deadline`).
2. **A package refused at the matrix was refuted by `verify`.** The criteria
   trace was recorded, the red report it came from was not, because no test
   attempt passed. The manifest names that report now.
3. **The report gave `verify` no repository.** A package's bundle is thin; the
   project's clone is passed with `--repo`.
4. **`night.sh` killed itself.** `pkill -f "scripts.bench"` matched its own
   command line; the timers would have stopped nothing.

What was measured (run 3; runs 1 and 2 within a few per cent):

| Measure | Value |
|---|---|
| prompt tokens per second (llama.cpp's own timings) | 50.8 |
| output tokens per second | 10.3 |
| prompt tokens served by the prefix cache | 80 % (480,186 of 600,010) |
| largest prompt against the window | 7,554 of 32,768 (23 %) |
| time per turn, mean and longest | 23 s, 259 s |
| time per attempt | 40 s – 1,119 s |
| time per Task (2–3 attempts) | 19 – 36 min |
| the trial's peak memory, all containers | 9.5 GB of the slice's 20 GB |
| CPU used | 4.9 cores on average over the three runs |

**No Task turned green**, and none was expected to. The 4B model lost every
attempt at the test Stage in three ways: `stalled` (the same call three times
over — listing a directory, reading one file, `cat conftest.py`), `max_turns`
(40 turns without a test the gates accept) and `deadline` (the profile's 900 s).
These attempts ran under an ageing rule that has since been removed: with
`briefing: compact` the loop replaced every tool result older than two turns by
a one-line stub from the third turn on, while the largest prompt filled 23 % of
the window. The model was made to forget what it had read and then stopped for
reading it again. Since 2026-12-16 tool results are stubbed only when a request
would fill more than 70 % of the window ([LOCAL.md](LOCAL.md), rows 1 and 9).
Once, in run 2, a test attempt reached the red run and was refused by the
matrix: two of its tests passed before the implementation existed. The chain
ran every time from the approved specification through the test Stage's gates
to a draft pull request with its Failure Report and a sealed package; the
implementation Stage and the green run were never reached by this model.

## What it takes later

- **Which roles a small model loses** (the audit's row 12): open. The trial
  above does not show that a 4B model cannot keep to a plan over 40 tool calls:
  it was measured under the removed ageing rule, which stubbed the model's
  reading from the third turn. What a small model can do in the test Stage is
  to be measured again under the present rule. The implementation and report
  Stages were not reached. The Planner needs about 14,000 tokens before its
  first word (LOCAL.md) and stays on a large model.
- **Time on a CPU.** At 10 output tokens per second a test attempt needs
  10–20 minutes: the profiles' 900 s deadline ended several. A CPU deployment
  sets `timeout` to 1,800–3,600 s per role; the `cpu` preset of the Local
  Trial ([LOCAL.md](LOCAL.md)) doubles every role's own.
- **Hardware, an estimate, not measured here.** A Worker that writes tests a
  matrix accepts is a model of the 30B class. A mixture-of-experts coder with
  about 3B active parameters (the Qwen3-Coder-30B-A3B kind) reads and writes at
  roughly the speed measured here on the same CPU and needs about 20 GB of RAM
  at Q4; a dense 30B model on a CPU is about ten times slower and not worth
  it. For the test and implementation Workers in parallel and an acceptable
  wait: one GPU with 24 GB (a model of that class at Q4 with a 32k window), or
  a CPU machine with 8+ cores and 64 GB for the MoE model at night. Which
  roles a 4B model may serve is open (above). The Planner stays remote.
