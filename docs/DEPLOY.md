# Deploy — one commit to one target, and back if a step fails

`scripts/deploy.sh <target> <branch|commit>` moves an environment to another
commit. This document says what a target is, what the script does in which
order, what it does when a step fails, and — in the order the owner does it —
how a host is set up for it. Nothing here is run by the repository on its own:
every set-up step is the owner's.

## Targets

A target is one environment: `dev`, `test`, `live`. Several live on one host
as **separate Compose projects** — own containers, networks, volumes, image
tags, ports, deployment folder and host names — and are named in one file the
owner keeps, `../tommys_squad.deploy/deploy-targets.yaml`
([`config/deploy-targets.example.yaml`](../config/deploy-targets.example.yaml)
is the template):

| Key | Meaning |
|---|---|
| `root` | The directory holding the target's checkout (`public_tommys_squad`), its deployment folder (`tommys_squad.deploy`) and its `backups` |
| `project` | Its Compose project. `tomsquad` is the committed file, run as it is; any other name (`tomsquad-dev`) is the file renamed whole — the rewrite a throwaway uses (`scripts/throwaway.py`) — and written to `<root>/compose.json` |
| `ports` | For a project of its own: the host port of `forgejo`, `panel` and `board-mcp`, all on 127.0.0.1 |
| `domains` | The host names nginx serves the panel and Forgejo under |
| `ssh` | `user@host` when the target is on another machine |
| `protected` | The live target: no step may be skipped and a request repeats its name |
| `may_skip` | The steps a deploy may leave out when asked: `ci`, `e2e` |
| `drain_timeout_s` | How long running Tasks are waited for (default 1800) |
| `overlays` | For a project of its own: Compose files of the checkout laid over the committed one, such as `compose.local.yml` |
| `profiles` | For a project of its own: Compose profiles started with the stack, such as `model` (the overlay's model server) |
| `slice` | For a project of its own: a systemd slice, `tomsquad-<name>.slice`, that every container of the target runs in — its services and the Sandboxes its builder starts. The slice's unit, with its `CPUQuota` and `MemoryMax`, is the owner's; it bounds the whole target at once |

A project of its own runs from the *resolved* model in `<root>/compose.json`,
and resolving reads the target's `.env` and `providers.env` into it. A change
to either — a new provider key, a new password — therefore reaches the
services with the next deploy to that target (the same commit will do), not
with a restart.

The file is refused as a whole when two targets on one host would share a
root, a project or a port. One more name is checked at deploy time: a project
of its own must set `POSTGRES_DB` to its project name with underscores
(`tomsquad_dev`) in its `.env`. The builder removes leftover Sandboxes by that
name, so two environments with one database name would remove each other's.

## The steps

| # | Step | What it does | If it fails |
|---|---|---|---|
| 0 | `prepare` | fetches, resolves the ref to a commit, refuses a checkout with local changes | nothing changed |
| 1 | `ci` | asks the CI for the commit's verdict (`scripts/ci/status.py`); anything but green stops — red, still running, never tested, unreachable | nothing changed |
| 2 | `e2e` | runs the stack and e2e tiers for the commit in a throwaway beside the target | nothing changed |
| 3 | `drain` | sets every *running* project to `draining` — the builder claims nothing more, the Tasks that run finish — and waits for them | builder released |
| 4 | `backup` | `pg_dump` of the queue to `<root>/backups/deploy-<id>.sql.gz`, then checks the file is a whole dump | builder released |
| 5 | `checkout` | checks the commit out (detached) and, for a project of its own, writes the renamed Compose model | **rollback** |
| 6 | `up` | `docker compose build`, `up -d`; bootstrap must have exited 0 | **rollback** |
| 7 | `health` | every service is running (and healthy where it has a check) and stays so without a restart, the database's schema is the one the code expects, the panel answers | **rollback** |
| 8 | `resume` | the projects this deploy drained run again | **rollback** |

**Drain, not pause.** A paused project holds a claimed Task at its next Worker;
restarting the builder there costs the Task its lease, and it starts again from
its first Stage. `draining` lets it run to its pull request. A project the
human had paused or stopped is left exactly as it was, and Tasks it holds are
named in the step's detail rather than waited for.

**The rollback** checks the previous commit out again, builds and starts it,
runs the health check, and releases the builder. When the failed commit had
migrated the database — its schema version is no longer the one the backup was
taken at — the database is put back from this deploy's own dump first: every
service but postgres is stopped, the dump (made with `--create --clean`) drops
and recreates the one database, and its schema is checked. Human actions in
the panel between the backup and the failure are lost with it; that window is
the deploy itself. A rollback that fails ends as `rollback_failed`, leaves the
builder drained — nothing is released onto a stack nobody could start — and
needs a person.

**What it never does.** No prune, no `down`, no removed volume. A deploy stops
and starts services. The only removal is the throwaway of step 2, by a
throwaway's name.

**Cancel.** `deploy.py cancel <id>` — or the view's button — is read until the
checkout begins, and inside the drain's wait. After that a deploy finishes or
rolls back. Stopping the runner's unit (SIGTERM) fails the step it is in, which
rolls back in the same way.

## Running one

```bash
scripts/deploy.sh dev feat/some-branch             # a branch of origin
scripts/deploy.sh dev 4a9661e --skip-e2e           # only where `may_skip` allows it
scripts/deploy.sh live main                        # asks for the target's name
python3 scripts/deploy.py status                   # the recorded deploys
python3 scripts/deploy.py status <id> --follow
python3 scripts/deploy.py cancel <id>
```

`run` records the job and starts it apart from the terminal — as a transient
systemd unit `tomsquad-deploy-<id>`, or a session of its own where there is no
systemd — and then only follows the record. Closing the terminal ends nothing.
One deploy runs on a host at a time.

**A target on another host.** With `ssh:` set, `deploy.sh` asks the CI where
it was started, stops there if the commit is not green, and otherwise starts
`<root>/public_tommys_squad/scripts/deploy.py run` on that host over SSH with
the commit and the verdict it read (recorded in the `ci` step as attested by
the caller). The host's own targets file names the same target without `ssh`.
This is the way when the CI runs on a machine the host cannot reach.

**The CI the host asks.** `ci:` in the targets file names it. `kind: forgejo`
is the Forgejo that runs the CI ([`docs/CI.md`](CI.md)). `kind: github` reads
commit statuses from GitHub, where `ci/report-status.py` copies each verdict
when the CI's settings name a GitHub token; a host can reach GitHub when it
cannot reach the CI. Without `ci:` a deploy fails at step 1 unless the caller
attested the verdict or the target allows skipping it.

## The panel's Deploy view

*Settings → Deploy* offers the targets and the branches and recent commits of
the checkout's `origin`, the options the chosen target allows (none for the
protected one, whose name has to be typed), and a button. It shows the deploy
step by step with the end of its log, and the history: who, when, what, the
result, the rollback.

**The panel never deploys.** A deploy restarts the panel, so the button only
writes a request file into `../tommys_squad.deploy/deploys/requests/`. A
systemd path unit on the host sees it and starts `deploy.py serve`, which
checks the request again against the owner's targets file and runs it. The
record — `deploys/jobs/<id>/state.json` and `log.txt` — is files for the same
reason: the queue is what a rollback may restore, and the panel that shows the
deploy is restarting. The view reads the files again once the panel is back.
Every request, start, end and cancel is a line in `deploys/audit.jsonl`.

The panel is behind its one password, which is the owner's; whoever holds it
can deploy any commit of `origin` that the CI calls green to any target. The
targets file itself — paths and SSH hosts — is not mounted into the panel.

## Setting a host up

Each step is the owner's. `deploy.py setup <target>` prints the commands for
one target with its names filled in and changes nothing.

### 1. The targets file

```bash
cp config/deploy-targets.example.yaml ../tommys_squad.deploy/deploy-targets.yaml
chmod 600 ../tommys_squad.deploy/deploy-targets.yaml
# edit: roots, host names, ports, the CI
python3 scripts/deploy.py publish      # parses it and tells the panel the targets
```

### 2. The runner, for the panel's button

```bash
cp deploy/systemd/tomsquad-deploy.path deploy/systemd/tomsquad-deploy.service /etc/systemd/system/
# edit the paths in both if the live checkout is not /opt/tommys_squad/public_tommys_squad
systemctl daemon-reload
systemctl enable --now tomsquad-deploy.path
```

The path unit watches `deploys/requests/`. Without it the command line works
as before and a request from the panel waits, and the view says so.

### 3. A new environment (`dev`, `test`)

```bash
python3 scripts/deploy.py setup dev --out /root/setup-dev
```

writes `SETUP-dev.md` and one nginx vhost per host name
(`deploy/nginx/*.template`, filled in). It covers: the folders and the clone; a
`.env` of its own with every secret generated anew and the values the target
fixes (`POSTGRES_DB`, `FORGEJO_ROOT_URL`, `FORGEJO_DOMAIN`); the DNS records; installing the vhosts; `certbot --nginx -d <name> --redirect` per
name; and the first `scripts/deploy.sh dev main`, which finds nothing deployed,
skips the drain and the backup, and brings the environment up.

A `dev` or `test` environment is a whole stack — its own Forgejo, database,
builder, panel, search — so it costs the memory and disk of one. Leave its
model endpoints empty unless it should be able to spend money.

### 4. The first deploy of the live target

The live checkout was until now updated by hand (`git pull`, `docker compose
up -d --build`). The first run of `scripts/deploy.sh live <commit>` needs
nothing else: it leaves the checkout detached at the commit. The commit that
adds this script cannot deploy itself — the runner is the code already checked
out — so that one is still brought up by hand.

## What is not covered

- **Forgejo's own data** (`forgejo-data`) is not part of the pre-deploy backup
  and not of the rollback; a deploy does not change it. The full backup of a
  deployment is the README's procedure.
- **The release manifest** (`agentctl release`) is a separate, older path that
  pins image digests and files a smoke Task. A deploy does not record one.
- **A cancel during step 2** takes effect when the tiers have finished.
- **Two hosts.** All targets of a targets file that have no `ssh` are deployed
  by the one runner of that host, one at a time.
