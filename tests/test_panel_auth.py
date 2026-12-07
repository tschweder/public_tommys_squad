"""tests/test_panel_auth.py — the panel skeleton's auth and routing.

The server starts on 127.0.0.1:0 with PANEL_PASSWORD set and one test
route registered. Every API route requires a session; only
the static shell and login are public. The session is an
HttpOnly, SameSite=Strict cookie; mutations carry X-Requested-With; no
credential is ever accepted from a URL or another header.
"""

from __future__ import annotations

import http.client
import json
import threading

import pytest

from planner_panel import server
from _support import start_server  # noqa: E402,F401


@pytest.fixture()
def panel(monkeypatch):
    """The panel server on an ephemeral port, with two test routes."""
    monkeypatch.setenv("PANEL_PASSWORD", "panel-pass-123")
    monkeypatch.delenv("PANEL_BIND", raising=False)
    monkeypatch.delenv("PANEL_PORT", raising=False)

    def register(router, store):
        router.add("GET", "/api/test", lambda request: __import__(
            "planner_panel").app.Response.json({"ok": True}))
        router.add("POST", "/api/echo",
                   lambda request: __import__("planner_panel").app.Response.json(
                       {"echo": json.loads(request.body.decode())}))

    # port=0 is the docstring's ephemeral port. Without it `build` takes the
    # deployment default (8090), and two of this file's tests on two xdist
    # workers collide with "Address already in use".
    httpd = server.build(password="panel-pass-123", register=register, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        conn.close()


def _login(port, password):
    body = json.dumps({"password": password})
    status, headers, _ = _request(
        port, "POST", "/api/login", body=body.encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    return status, headers


def _cookie_of(headers):
    for name, value in headers.items():
        if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
            return value
    return None


def test_static_shell_is_public(panel):
    status, headers, body = _request(panel.server_address[1], "GET", "/")
    assert status == 200
    assert b"login" in body.lower()


def test_api_route_requires_the_cookie(panel):
    port = panel.server_address[1]
    status, _, _ = _request(port, "GET", "/api/test")
    assert status == 401


@pytest.mark.parametrize("where", ["query", "header"])
def test_credentials_from_a_url_or_header_never_authenticate(panel, where):
    port = panel.server_address[1]
    if where == "query":
        status, _, _ = _request(port, "GET", "/api/test?token=panel-pass-123")
    else:
        status, _, _ = _request(
            port, "GET", "/api/test",
            headers={"X-Panel-Token": "panel-pass-123"})
    assert status == 401


def test_right_password_sets_the_session_cookie(panel):
    port = panel.server_address[1]
    status, headers = _login(port, "panel-pass-123")
    assert status == 200
    cookie = _cookie_of(headers)
    assert cookie is not None
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    # and that cookie authenticates
    sid = cookie.split(";")[0]
    status, _, _ = _request(port, "GET", "/api/test",
                            headers={"Cookie": sid})
    assert status == 200


def test_wrong_password_is_denied(panel):
    status, headers = _login(panel.server_address[1], "not-the-password")
    assert status == 401
    assert _cookie_of(headers) is None


def test_post_without_the_custom_header_is_403(panel):
    port = panel.server_address[1]
    _, headers = _login(port, "panel-pass-123")
    sid = _cookie_of(headers).split(";")[0]
    status, _, _ = _request(port, "POST", "/api/echo", body=b'{"a":1}',
                            headers={"Cookie": sid,
                                     "Content-Type": "application/json"})
    assert status == 403


def test_post_with_the_custom_header_is_accepted(panel):
    port = panel.server_address[1]
    _, headers = _login(port, "panel-pass-123")
    sid = _cookie_of(headers).split(";")[0]
    status, _, body = _request(
        port, "POST", "/api/echo", body=b'{"a":1}',
        headers={"Cookie": sid, "Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 200
    assert json.loads(body) == {"echo": {"a": 1}}


def test_logout_invalidates_the_session(panel):
    port = panel.server_address[1]
    _, headers = _login(port, "panel-pass-123")
    sid = _cookie_of(headers).split(";")[0]
    status, _, _ = _request(port, "POST", "/api/logout", body=b"",
                            headers={"Cookie": sid,
                                     "X-Requested-With": "tomsquad"})
    assert status == 200
    status, _, _ = _request(port, "GET", "/api/test",
                            headers={"Cookie": sid})
    assert status == 401


def test_unknown_paths_are_404(panel):
    status, _, _ = _request(panel.server_address[1], "GET", "/api/nope")
    assert status == 404


def test_main_refuses_to_start_without_a_password(monkeypatch, capsys):
    monkeypatch.delenv("PANEL_PASSWORD", raising=False)
    assert server.main() == 2


def test_default_bind_is_loopback(monkeypatch):
    monkeypatch.setenv("PANEL_PASSWORD", "panel-pass-123")
    monkeypatch.delenv("PANEL_BIND", raising=False)
    monkeypatch.setenv("PANEL_PORT", "0")
    httpd = server.build(password="panel-pass-123")
    try:
        assert httpd.server_address[0] == "127.0.0.1"
    finally:
        httpd.server_close()