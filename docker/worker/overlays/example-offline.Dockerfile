# docker/worker/overlays/example-offline.Dockerfile — an overlay that builds
# with no network.
#
# The same shape as example.Dockerfile, except that its packages come from the
# wheels beside it rather than from an index: `python3 scripts/wheelhouse.py
# docker/worker/overlays/example` downloads them once, on a machine with
# internet, into `example/wheels/`. The wheels are then part of the build
# context, so they are part of the image's content address, and a project that
# runs offline (`sandbox.offline: true`) builds this with `--network none`.
FROM tomsquad-worker-base:1

USER root
COPY example/requirements.txt /tmp/requirements.txt
COPY example/wheels/ /tmp/wheels/
RUN pip install --no-cache-dir --no-index --find-links /tmp/wheels -r /tmp/requirements.txt \
    && rm -rf /tmp/wheels

# The exported tree's own `src` layout is what a test imports, not a released copy.
ENV PYTHONPATH=/workspace/src

USER 10001:10001
