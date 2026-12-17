"""panel.py — the panel, as the owner of a benchmark run reaches it.

The owner of an order-driven run acts where the human acts: through the
panel's own routes, with the panel's own login. This is the smallest client
for that — a login, the session cookie, the header every write must carry —
and it answers ``(status, body)`` for every route, a refusal included: a 409
with a sentence is the product's answer, and the caller logs it.

The address and the password are deployment values. Both are read from the
environment at run time — the address from ``BENCH_PANEL_URL`` (the panel as
the harness reaches it: inside the Compose network, the service `panel` and
the port it listens on), the password from ``PANEL_PASSWORD`` — and neither
has a default here, is stored, logged or put into a message.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import urllib.error
import urllib.request

URL_ENV = "BENCH_PANEL_URL"
PASSWORD_ENV = "PANEL_PASSWORD"
#: The header the panel's router asks of every request that changes something.
WRITE_HEADER = ("X-Requested-With", "tomsquad")
TIMEOUT_S = 320.0


class PanelError(RuntimeError):
    """The panel could not be reached or would not let the owner in."""


def _password() -> str:
    return os.environ.get(PASSWORD_ENV, "")


class Panel:
    """One logged-in session with the panel."""

    def __init__(self, base: str | None = None, *, password=_password,
                 timeout: float = TIMEOUT_S):
        self.base = (base or os.environ.get(URL_ENV) or "").rstrip("/")
        if not self.base:
            raise PanelError(
                f"{URL_ENV} is not set: it holds the panel's address as the"
                f" harness reaches it — inside the deployment, the Compose"
                f" service `panel` and the port it listens on")
        self._password, self._timeout = password, timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar))
        self._in = False

    def _send(self, method: str, path: str, body) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if method != "GET":
            request.add_header(*WRITE_HEADER)
        try:
            with self._opener.open(request, timeout=self._timeout) as answer:
                status, raw = answer.status, answer.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        except (urllib.error.URLError, OSError) as error:
            raise PanelError(f"the panel at {self.base} could not be reached"
                             f" ({type(error).__name__})") from None
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"error": raw[:200].decode("utf-8", "replace")}
        return status, parsed if isinstance(parsed, dict) else {"answer": parsed}

    def _login(self) -> None:
        password = self._password()
        status, _body = self._send("POST", "/api/login", {"password": password})
        if status != 200:
            raise PanelError(
                f"the panel at {self.base} refused the login (HTTP {status}):"
                f" {PASSWORD_ENV} must hold the panel's password when the"
                f" harness runs")
        self._in = True

    def call(self, method: str, path: str, body=None) -> tuple[int, dict]:
        """One request as the owner; ``(status, body)``.

        A session the panel no longer knows — it keeps them in memory, so a
        restart forgets every one — is renewed once.
        """
        if not self._in:
            self._login()
        status, answer = self._send(method, path, body)
        if status == 401:
            self._login()
            status, answer = self._send(method, path, body)
        return status, answer
