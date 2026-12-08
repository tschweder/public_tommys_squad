#!/bin/sh
# Register once, then serve jobs. The registration is kept in /data (the
# `runner` volume), so RUNNER_TOKEN is needed on the first start only and may
# be removed from ci.env afterwards.
set -eu

if [ ! -s /data/.runner ]; then
    if [ -z "${RUNNER_TOKEN:-}" ]; then
        echo "tomsquad-ci: not registered, and RUNNER_TOKEN is empty." >&2
        echo "tomsquad-ci: create a runner registration token in Forgejo and" >&2
        echo "tomsquad-ci: put it in ci.env as RUNNER_TOKEN (docs/CI.md)." >&2
        exit 64
    fi
    forgejo-runner register --no-interactive \
        --config /etc/tomsquad-ci/config.yml \
        --instance "${FORGEJO_URL}" --token "${RUNNER_TOKEN}" \
        --name "${RUNNER_NAME:-tomsquad-ci}" --labels "tomsquad:host"
fi
unset RUNNER_TOKEN
mkdir -p /ci-work/jobs /ci-work/throwaway
exec forgejo-runner daemon --config /etc/tomsquad-ci/config.yml
