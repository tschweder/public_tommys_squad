"""planner_panel/auth.py — one password from .env, one session cookie.

Authentication is structural: the panel password is exchanged
at login for an ``HttpOnly``, ``SameSite=Strict`` cookie, and sessions
come only from that cookie — never from a query parameter or another
header. Sessions live in this process's memory; a restart logs everyone
out, which is the honest state of a control plane.
"""

from __future__ import annotations

import hmac
import json
import secrets
import time
from dataclasses import dataclass

from agentctl import debuglog
from .app import Request, Response

COMPONENT = "panel"

COOKIE_NAME = "tomsquad_session"
SESSION_TTL = 12 * 3600  # seconds


@dataclass
class Session:
    sid: str
    created: float


class SessionStore:
    """In-memory sessions: random 32-byte ids, 12 h expiry."""

    def __init__(self, password: str, *, ttl: float = SESSION_TTL):
        self._password = password
        self._ttl = ttl
        self._sessions: dict[str, Session] = {}

    def login(self, password: str) -> str | None:
        """The session id, or None when the password does not match."""
        if not hmac.compare_digest(password.encode("utf-8"),
                                   self._password.encode("utf-8")):
            return None
        sid = secrets.token_urlsafe(32)  # 32 bytes of entropy
        self._sessions[sid] = Session(sid=sid, created=time.monotonic())
        return sid

    def get(self, sid: str | None) -> Session | None:
        session = self._sessions.get(sid)
        if session is None:
            return None
        if time.monotonic() - session.created > self._ttl:
            del self._sessions[sid]
            return None
        return session

    def logout(self, sid: str) -> bool:
        return self._sessions.pop(sid, None) is not None


def session_from_cookie(cookie_header: str | None, store: SessionStore):
    """The session for this request — resolved only from the cookie header."""
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value:
            return store.get(value)
    return None


def _cookie(value: str, *, max_age: int | None = None) -> str:
    cookie = f"{COOKIE_NAME}={value}; HttpOnly; SameSite=Strict; Path=/"
    if max_age is not None:
        cookie += f"; Max-Age={max_age}"
    return cookie


def register(router, store: SessionStore) -> None:
    def login(request: Request) -> Response:
        try:
            password = json.loads(request.body.decode("utf-8"))["password"]
        except (ValueError, KeyError, UnicodeDecodeError):
            debuglog.emit(COMPONENT, "auth.denied", reason="bad request")
            return Response.json({"error": "bad request"}, 400)
        sid = store.login(password)
        if sid is None:
            debuglog.emit(COMPONENT, "auth.denied", reason="bad password")
            return Response.json({"error": "authentication required"}, 401)
        debuglog.emit(COMPONENT, "auth.login", ok=True)
        return Response(200, {"Set-Cookie": _cookie(sid)},
                        json.dumps({"ok": True}).encode())

    def logout(request: Request) -> Response:
        sid = request.session.sid
        store.logout(sid)
        debuglog.emit(COMPONENT, "auth.logout", ok=True)
        return Response(200, {"Set-Cookie": _cookie("", max_age=0)},
                        json.dumps({"ok": True}).encode())

    def whoami(request: Request) -> Response:
        return Response.json({"ok": True})

    router.add("POST", "/api/login", login, public=True)
    router.add("POST", "/api/logout", logout)
    router.add("GET", "/api/whoami", whoami)