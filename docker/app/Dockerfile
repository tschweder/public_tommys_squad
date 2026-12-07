# The one application image every Python service runs.
# Built by the `check` service in docker-compose.yml; verified with:
#   docker compose run --rm check
FROM python:3.12-slim AS deps

# Base tooling: git for the builder's checkouts, curl and gnupg for the Docker
# apt repository below, postgresql-client for the operator's psql sessions.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git \
        ca-certificates \
        curl \
        gnupg \
        postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# The Docker CLI and its Compose plugin — this image talks to the host's daemon
# and never runs one itself (AGENTS.md sealing rules). The plugin is here because
# the release command is a `docker compose up -d` run from the `release` service,
# and the gate's browser step uses it from the check tier;
# carrying the plugin grants nothing on its own — only a mounted socket does.
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
    && chmod a+r /etc/apt/keyrings/docker.asc \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo $VERSION_CODENAME) stable" > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/*

# One declaration of the runtime pins: every service this project runs is this
# image, so they are installed here once.
COPY docker/app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && pip install --no-cache-dir "pytest>=8,<9" "pytest-xdist>=3.6,<4" \
    && rm /tmp/requirements.txt

# The check-only pins, in their own declaration and their own `pip install`, so
# a reader can see which file is the runtime one: the application image installs
# requirements.txt and the check image adds this alone.
COPY docker/app/requirements-check.txt /tmp/requirements-check.txt
RUN pip install --no-cache-dir -r /tmp/requirements-check.txt \
    && rm /tmp/requirements-check.txt

# Each package and directory copies AS a directory (the panel and the
# builder run from this image unmounted, so /srv must mirror the repo root —
# `python3 -m planner_panel` and `python3 -m agentctl` both resolve).

# Everything above this line depends on the requirements files and nothing in the
# repository, so it is cached across changes. The browser image is built on this stage
# (docker/browser/Dockerfile) so its 1+ GB of Chromium is not rebuilt when a change
# edits a test or a doc.
WORKDIR /srv
ENV PYTHONPATH=/srv \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTEST_ADDOPTS="-p no:cacheprovider"

FROM deps AS app

COPY agentctl/ /srv/agentctl/
COPY planner_panel/ /srv/planner_panel/
COPY scripts/ /srv/scripts/
COPY templates/ /srv/templates/
COPY prompts/ /srv/prompts/
COPY profiles/ /srv/profiles/
COPY config/ /srv/config/
COPY docker/worker/ /srv/docker/worker/
COPY docs/ /srv/docs/
# The tests ship too: the `browser` service runs `tests/browser` from this
# image with no host mount. `.dockerignore` excludes `**/__pycache__`, so no
# bytecode comes with the directory.
COPY tests/ /srv/tests/
COPY CONTEXT.md AGENTS.md /srv/

