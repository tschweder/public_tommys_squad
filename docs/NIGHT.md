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
