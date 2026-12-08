#!/bin/sh
# Bring the repository's branches from GitHub into the deployment's own
# Forgejo, so that its Actions run on every push. GitHub stays where the work
# is reviewed and merged; Forgejo is where it is tested.
#
# A pull request is tested through its branch: it is opened from a branch of
# this repository, and that branch is copied like every other. Pull request
# refs themselves are not copied — GitHub keeps one for every pull request ever
# opened, merged ones included — so a pull request from a fork is not tested.
#
# Run by the systemd timer beside this file (ci/tomsquad-ci-sync.timer), or by
# hand. It reads its settings from the environment (ci.env, docs/CI.md):
#
#   CI_SOURCE_URL     where to fetch from (the public GitHub repository)
#   CI_PUSH_URL       the Forgejo repository, over the loopback
#   CI_PUSH_TOKEN_FILE  a root-only file holding a Forgejo token that may push
#   CI_MIRROR_DIR     where the bare copy is kept
#
# The token reaches git through its environment, never through an argument, a
# URL or a config file. Nothing is deleted on GitHub: this only ever fetches
# from there.
set -eu

: "${CI_SOURCE_URL:?set CI_SOURCE_URL}"
: "${CI_PUSH_URL:?set CI_PUSH_URL}"
: "${CI_PUSH_TOKEN_FILE:?set CI_PUSH_TOKEN_FILE}"
MIRROR="${CI_MIRROR_DIR:-/var/lib/tomsquad-ci/mirror.git}"

if [ ! -d "$MIRROR" ]; then
    mkdir -p "$(dirname "$MIRROR")"
    git init -q --bare "$MIRROR"
fi

git -C "$MIRROR" fetch -q --prune "$CI_SOURCE_URL" '+refs/heads/*:refs/heads/*'

# Branch protection on GitHub is not copied, and a branch deleted there is
# deleted here (`--prune`): the Forgejo repository is a copy, not a second home.
GIT_CONFIG_COUNT=1 \
GIT_CONFIG_KEY_0=http.extraHeader \
GIT_CONFIG_VALUE_0="Authorization: token $(cat "$CI_PUSH_TOKEN_FILE")" \
    git -C "$MIRROR" push -q --prune --force "$CI_PUSH_URL" 'refs/heads/*:refs/heads/*'

# With a GitHub token named, say there what the CI said about each branch head
# (ci/report-status.py), so a host that cannot reach this Forgejo can ask
# GitHub. A report that fails is tried again by the next run and never fails
# the sync.
if [ -n "${CI_GITHUB_TOKEN_FILE:-}" ]; then
    python3 "$(dirname "$0")/report-status.py" || echo "sync: the verdicts were not reported to GitHub" >&2
fi
