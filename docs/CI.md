# CI — Forgejo Actions on the deployment's own server

Every push to the repository is tested on the server that runs the deployment,
by a runner that cannot touch the deployment. This document is the set-up, in
the order the owner does it, and what each piece may and may not do.

## What runs

`.forgejo/workflows/ci.yml` runs three jobs on every push. Each is a status of
its own on the commit:

| Job | What it does | When |
|---|---|---|
| `quick` | `scripts/ci/lint.py` — every Python, shell and JSON file parses — and `scripts/check_no_secrets.py` on the lines the change adds (every tracked file on `main`) | every push |
| `gate` | `scripts/throwaway.py gate` — the full gate, `run_checks.py --full`, in a throwaway environment | every push, after `quick` |
| `live` | `scripts/throwaway.py run --browser` — the stack, e2e and browser tiers, in a throwaway environment | `main`, and on demand (`workflow_dispatch`) |

`scripts/ci/status.py <commit>` asks Forgejo what the three said and answers
with an exit code: `0` success, `1` failure, `3` pending, `4` when the commit
was never tested, `2` when Forgejo could not be asked. A deploy asks it before
anything else ([`docs/DEPLOY.md`](DEPLOY.md)).

**Saying it on GitHub.** With `CI_GITHUB_TOKEN_FILE` set in `ci.env`, the sync
also runs `ci/report-status.py`: each branch head's verdict is posted to
GitHub as a commit status under the context `tomsquad-ci`, once, and again
when it changes. A pull request then shows it, and a machine that cannot reach
this Forgejo — a server, when the CI runs on a PC — asks GitHub instead
(`CI_KIND=github`, or `ci: {kind: github}` in the deploy targets). The token is
a GitHub fine-grained token for this one repository with *Commit statuses:
read and write*; the owner creates it and puts it in a root-only file.

## The pieces

```
GitHub ──(ci/sync-from-github.sh, every 2 min)──▶ Forgejo  tommy/tommys_squad
                                                     │  a push starts the workflow
                                                     ▼
                              Compose project `tomsquad-ci`  (ci/docker-compose.yml)
                              ┌────────────┐  DOCKER_HOST   ┌──────────────────┐
                              │  runner    │ ─────────────▶ │  dind            │
                              │  (jobs run │                │  its own daemon, │
                              │   here)    │                │  its own volume  │
                              └────────────┘                └──────────────────┘
```

- **The work stays on GitHub.** Branches and pull requests are reviewed and
  merged there. The sync copies every branch into a Forgejo repository; that
  push is what starts a workflow run, so a pull request is tested through the
  branch it was opened from. Nothing is ever pushed back to GitHub.
- **A job never talks to the host's Docker daemon.** It talks to `dind`, a
  daemon in a container with a storage volume of its own. Images, containers,
  networks and volumes a job creates live in there, and so does anything a job
  removes — a prune inside a job prunes that daemon. Neither CI service mounts
  the host's Docker socket.
- **A throwaway environment** (`scripts/throwaway.py`) is one commit as a
  second Compose project with its own names, its own generated secrets, no
  provider key and no reachable model. The same script runs the live tiers on a
  host that also runs a deployment — which is what a deploy does — and there it
  removes only what carries the throwaway's own name.

## What it may do to the machine

| | |
|---|---|
| CPU and memory | `dind` is limited by `CI_CPUS` and `CI_MEMORY` (default 6 cores, 12 GB), the runner to 1 core and 1 GB; both have a process limit. |
| Disk | Three named volumes, all `tomsquad-ci-*`. `tomsquad-ci-docker` holds the daemon's images and grows; empty it with the command under *Remove it* when it does. |
| Network | The project's own network `tomsquad-ci`. The runner also joins the deployment's network, because Forgejo publishes on the loopback only and the runner must reach it; `dind` does not. |
| Privilege | `dind` runs `privileged` — a Docker daemon in a container needs it. That is the one accepted risk of this set-up: code that runs in a job could, with effort, leave that container. Only pushes to your own repository start jobs; do not point this runner at a repository strangers can push to. |
| The deployment | Nothing. No job holds the deployment's `.env`, its volumes or its socket. |

## Set it up

Everything here is done once, by the owner, on the server. `$DEPLOY` is the
deployment folder, `/opt/tommys_squad/tommys_squad.deploy`.

**1. A repository in Forgejo.** Sign in to Forgejo as the owner and create a
private repository, `tommys_squad`, empty. Under *Settings → Units* (or
*Advanced settings*) make sure **Actions** is enabled for it.

**2. Three tokens.** None of them leaves the server.

- *A runner registration token*: the repository's *Settings → Actions →
  Runners → Create new runner*. Copy the token it shows.
- *A token that may push*: your user's *Settings → Applications → Generate new
  token*, scope `write:repository`. Save it:
  `install -m 600 /dev/stdin $DEPLOY/ci-push-token` and paste, then Ctrl-D.
- *A token that may read*: the same page, scope `read:repository`. Save it as
  `$DEPLOY/ci-read-token` the same way.

**3. The settings.**

```sh
cd /opt/tommys_squad/public_tommys_squad
install -m 600 ci/ci.env.example $DEPLOY/ci.env
$EDITOR $DEPLOY/ci.env      # RUNNER_TOKEN, and <owner>/<name> in CI_PUSH_URL and CI_REPOSITORY
```

**4. The runner.**

```sh
docker compose -f ci/docker-compose.yml --env-file $DEPLOY/ci.env up -d --build
docker logs tomsquad-ci-runner-1 | tail      # "Runner registered successfully", "[poller] launched"
```

The runner appears under the repository's *Settings → Actions → Runners* as
`tomsquad-ci`, label `tomsquad`. The registration is kept in the
`tomsquad-ci-runner` volume; clear `RUNNER_TOKEN` in `ci.env` afterwards.

**5. The copy from GitHub.**

```sh
mkdir -p /var/lib/tomsquad-ci
cp ci/tomsquad-ci-sync.service ci/tomsquad-ci-sync.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start tomsquad-ci-sync.service && systemctl status tomsquad-ci-sync.service --no-pager
systemctl enable --now tomsquad-ci-sync.timer
```

The first run pushes every branch, and Forgejo starts a workflow run for each
one that carries the workflow file — delete merged branches on GitHub first if
you do not want them tested once. The first `gate` builds the application image inside `dind` from nothing and
takes several minutes; later ones use that daemon's cache.

**6. Check it.**

```sh
set -a; . $DEPLOY/ci.env; set +a
python3 scripts/ci/status.py "$(git rev-parse origin/main)" --wait 1800
```

## On a machine that runs no deployment

A developer's PC has no Forgejo to register the runner with. The overlay
`ci/docker-compose.forge.yml` adds a small one to the CI's own project — it
holds nothing but the copy of this repository — and keeps the runner on the
CI's own network:

```sh
C="docker compose -f ci/docker-compose.yml -f ci/docker-compose.forge.yml --env-file $DEPLOY/ci.env"
$C up -d forge                      # http://127.0.0.1:3300 (CI_FORGE_PORT)
docker exec -u git tomsquad-ci-forge-1 forgejo admin user create --admin \
    --username ci-owner --password '…' --email you@example.org --must-change-password=false
```

Then steps 1 to 6 above, with that forge: sign in at `http://127.0.0.1:3300`,
create the repository and the three tokens, and in `ci.env` set `FORGEJO_URL`
and the host part of `CI_PUSH_URL` to `http://127.0.0.1:3300` (the runner's own
address for the forge is set by the overlay). `$C up -d --build` starts the
rest. In the two systemd units, replace the `/opt/tommys_squad/…` paths with
this machine's. Removing it is the same, with the overlay named and one more
volume, `tomsquad-ci-forge`.

## Use it

- A run's log: the repository's *Actions* tab in Forgejo.
- Run the live tiers for a branch: *Actions → ci → Run workflow*.
- The same tiers by hand, on the server, against any commit — this is safe
  beside the deployment: `python3 scripts/throwaway.py run --ref <commit>`.
  Add `--browser` for the browser pass, `--keep` to look at it afterwards and
  `down --name tomsquad-e2e-<commit>` to remove it.
- `throwaway.py gate` is refused on the server itself: three of the gate's
  tests start a container under the project name `tomsquad`, which there is the
  deployment's. The gate belongs in the CI, whose daemon has no deployment.

## Remove it

```sh
systemctl disable --now tomsquad-ci-sync.timer
docker compose -f ci/docker-compose.yml --env-file $DEPLOY/ci.env down            # keeps the volumes
docker volume rm tomsquad-ci-docker tomsquad-ci-work tomsquad-ci-runner           # only these three
```

Removing `tomsquad-ci-docker` alone, with the project stopped, is how the
daemon's disk is given back; the next job rebuilds what it needs. The runner
then needs a new registration token only if `tomsquad-ci-runner` was removed
too.

## What is not covered

- The sync polls; a push is tested up to two minutes after it reaches GitHub.
- A pull request from a fork is not tested: only this repository's own
  branches are copied.
- Forgejo's `register` command is marked deprecated in runner 13 in favour of
  connections declared in the runner's configuration. It works with Forgejo 16;
  a later runner may need `ci/runner-entrypoint.sh` changed.
- The workflow, the runner and the sync were run against a throwaway Forgejo of
  the same version. They were not run on the live server: steps 1 to 6 above
  are the owner's.
