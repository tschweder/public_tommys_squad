"""planner_panel/static.py — the static shell.

The static shell is public; every API route behind it requires a
session. Names come from one path segment; anything with a
``/`` or ``..`` is refused before the filesystem is touched.
"""

from __future__ import annotations

import pathlib

from .app import Request, Response

COMPONENT = "panel"

PUBLIC_DIR = pathlib.Path(__file__).resolve().parent / "public"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json",
}


def _serve(name: str) -> Response:
    if not name or "/" in name or ".." in name:
        return Response.json({"error": "not found"}, 404)
    path = PUBLIC_DIR / name
    if not path.is_file():
        return Response.json({"error": "not found"}, 404)
    content_type = CONTENT_TYPES.get(path.suffix, "application/octet-stream")
    return Response(200, {"Content-Type": content_type}, path.read_bytes())


def register(router) -> None:
    router.add("GET", "/", lambda request: _serve("index.html"), public=True)
    router.add("GET", "/public/<name>", lambda request: _serve(request.params["name"]),
               public=True)