# docker/searxng/Dockerfile — the search engine's image.
#
# The pinned SearXNG image with one thing added: the repository's own
# `config/searxng/settings.yml`, in the place the image reads its settings
# from. It is copied in rather than bind-mounted because the engine's own
# entrypoint chowns `/etc/searxng` to the `searxng` user — a bind mount hands
# it a root-owned directory instead, its `searxng:searxng` check fails, and a
# read-only mount over that path defeats the image's own start entirely. A file
# in the image keeps the settings a committed file the engine actually reads.
#
# The digest, not the tag, is the base: the tag is in `docker-compose.yml` for
# a reader, and this line is what Docker enforces.

FROM searxng/searxng:2026.10.19-81371861f@sha256:5ed0323b5f5f8701264ef65e239a2bd83cb57098f2b971fa30bf79c06eeae271

COPY config/searxng/settings.yml /etc/searxng/settings.yml
