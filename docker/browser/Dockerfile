# The browser image: the application image's
# dependencies, one headless Chromium, and the repository on top.
#
# The base is the `deps` stage of docker/app/Dockerfile (Compose supplies it as
# the `deps` build context, from the `app-deps` service) and the repository is
# copied last from the application image (the `app` context, from `check`). The
# order matters: Chromium is a 1+ GB layer, and when it sat on top of the whole
# application image every change that touched a test or a doc invalidated it and
# left another multi-GB image behind. Now it is rebuilt only when the
# requirements change. The result holds the same files as before.
#
# There is no second base and no second `pip install` here: the driver is a
# check-only pin the dependency stage already installed, and the only service
# that runs this image is `browser` -- which holds no Docker socket, no host
# mount and no published port, because Chromium runs as root with its sandbox
# off and must therefore never share a container with the socket.
FROM deps

# The Chromium this exact Playwright drives, with the system libraries it needs
# to run. This line downloads a browser; it is the only place in the repository
# that does.
RUN playwright install --with-deps chromium

# The repository, from the application image. WORKDIR, PYTHONPATH and the pytest
# options already come with the `deps` stage.
COPY --from=app /srv /srv

# What that driver installed, read from its own directory rather than written
# here: the pair is upgraded together, and a hand-written browser version beside
# a pinned driver is a second thing to keep in step, and a way to pair a driver
# with a browser it does not support. tests/browser/ asserts that no
# version is written by hand.
RUN revision="$(ls -1 /root/.cache/ms-playwright | grep -m1 '^chromium-' | cut -d- -f2)" \
    && driver="$(python3 -c 'import importlib.metadata as m; print(m.version("playwright"))')" \
    && test -n "$revision" && test -n "$driver" \
    && printf 'playwright %s\nchromium revision %s\n' "$driver" "$revision" \
       > /srv/.playwright-browser
