# The CI runner of tommy's squad: the Forgejo runner, and the tools a job of
# this repository calls — git, python3, and the Docker CLI with its Compose and
# Buildx plugins (the browser image is built from two other images, which only
# BuildKit can do). It holds no Docker daemon and no socket: `DOCKER_HOST` names the
# `dind` service beside it (ci/docker-compose.yml).
FROM code.forgejo.org/forgejo/runner:13.3.0

USER root
RUN apk add --no-cache bash git python3 docker-cli docker-cli-compose docker-cli-buildx tar \
    && mkdir -p /data /ci-work && chown 1000:1000 /data /ci-work
COPY runner-config.yml /etc/tomsquad-ci/config.yml
COPY runner-entrypoint.sh /usr/local/bin/tomsquad-ci-runner
RUN chmod 0755 /usr/local/bin/tomsquad-ci-runner

# Root, on purpose and only here: a job exports a commit and gives the forge's
# data directory to uid 1000, and removes it again. The container has no host
# mount and no socket, so its root is the root of two named volumes.
WORKDIR /data
ENTRYPOINT ["/usr/local/bin/tomsquad-ci-runner"]
