# docker/worker/overlays/example.Dockerfile — the shape of a project's Worker
# overlay.
#
# A Sandbox has no network and installs nothing, so whatever a project's
# Acceptance Command needs is in its image before the first claim. An overlay
# extends the base image and adds exactly that; the build context is this
# directory, so a path below is relative to `docker/worker/overlays/`.
#
# The repository ships this one overlay, as the worked example beside
# `config/cases/_example.yaml`: a deployment's own project
# names its own overlay file here in its own checkout.
FROM tomsquad-worker-base:1

USER root
# Every requirement pinned by `==`: a build next month is the build of today.
COPY example/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# The exported tree's own `src` layout is what a test imports, not a released copy.
ENV PYTHONPATH=/workspace/src

USER 10001:10001
