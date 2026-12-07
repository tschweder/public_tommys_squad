"""tests/workflow/test_endpoint_bisect.py — the refused endpoint, bisected.

WHAT WAS MEASURED, AND WHAT DID NOT HAVE TO BE GUESSED

Every failed step-5 run of the live workflow suite died the same way: an
``infra_error`` in under a second with ``config: {"error":{"message":"Not
Found","code":404}} for profile testwriter-small`` and 0 tokens in and out.
Three diagnoses had been given before anyone measured, and all three were
wrong; what was measured is the whole of the trustworthy account:

* ``GET <base>/models`` answers 200 and the deployment's model id is in the
  list, so the key is valid and the model is served;
* the request the *no-endpoint* path builds — ``ModelClient.chat``'s deployment
  branch, whose URL has always stripped a trailing slash — answers **200**;
* ``profiles/testwriter-small.yaml`` names no endpoint, so the resolver hands
  the loop :func:`endpoints.default_endpoint` — the deployment's own address,
  model and key variable — and the client's *endpoint* branch builds the
  request; the ``builder`` service receives exactly those three variables.

The bisection was run on 2026-11-11 from the ``builder`` service, with the body
held constant and one variable changed at a time:

* the deployment branch, from the builder: **HTTP 200**, 84 tokens in / 28 out;
* the endpoint branch, current code: **HTTP 200**, 84 tokens in / 29 out — so
  neither the container nor the body is the difference;
* the endpoint branch at the URL the code built before commit ``b26f86a`` —
  the deployment's base URL ends in ``/`` and the old line concatenated
  ``"/chat/completions"`` without stripping it, producing a doubled path
  (``/api/v1//chat/completions`` against the deployment's address):
  **HTTP 404**, body
  ``{"error": {"message": "Not Found", "code": 404}}`` — byte for byte the body
  the run recorded, from the same container and with the same payload.

**The path was the variable: one slash.** The body, the model, the key and the
container were all ruled out by measurement. The fix is the
``rstrip("/")`` the endpoint branch has carried since ``b26f86a``, and the
comment beside it says why it is load-bearing.

WHAT THIS MODULE IS

The bisection made durable. The deployment branch and the endpoint branch must
build the same body and the same *one-slash* URL for the same deployment, so
the doubled path can never be sent again; and the 404 that named no model must
be reported as the address answering, not as the provider retiring a model.
The server below repeats the *shape* of the two answers the provider gave when
the bisection was measured — a 200 with usage at one slash, the recorded 404
body at two — so the test spends no token, needs no key and touches no
network beyond ``127.0.0.1``. It carries the ``live`` marker because the
workflow tier is where the bisection is kept, not because it costs
anything — like every test here, it is reached only through
``TOMSQUAD_WORKFLOW=1``.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from agentctl import config, endpoints  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient  # noqa: E402
from _support import requires_workflow, start_server  # noqa: E402

pytestmark = [requires_workflow]

CATALOG = REPO / "config" / "providers.yaml"

MESSAGES = [{"role": "user", "content": "hi"}]
TOOLS = [{"type": "function", "function": {"name": "ping"}}]
MODEL = "a-model"
KEY = "sk-bisect-not-a-real-key"

#: The body the provider answered the doubled path with, byte for byte — the
#: one the 2026-09-27 run recorded in ``attempts.reason``.
RECORDED_404 = b'{"error":{"message":"Not Found","code":404}}'

#: A provider 404's own words: this one *does* name the model.
NAMED_404 = b'{"error":{"message":"No endpoints found for a-model.","code":404}}'

#: The reply the one-slash path answers: a well-formed completion with usage,
#: so the client's parse is exercised and not only its status handling.
ANSWER = {
    "id": "a-completion",
    "object": "chat.completion",
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
}

ANSWERED = "/v1/chat/completions"
DOUBLED = "/v1//chat/completions"


class BisectedEndpoint:
    """The provider's two answers, as the bisection measured them.

    ``POST /v1/chat/completions`` (one slash) answers 200 with a usage block;
    ``POST /v1//chat/completions`` (two) answers the recorded 404. A test may
    override ``answers`` to ask a different question — a 404 on the one-slash
    path, say, to drive the refusal classifier — and every request's path and
    body is kept, so a test can say which URL the client built.
    """

    def __init__(self, answers=None):
        self.answers = dict(answers or {
            ANSWERED: (200, json.dumps(ANSWER).encode("utf-8")),
            DOUBLED: (404, RECORDED_404),
        })
        self.requests = []  # [{"path": str, "body": dict}]
        self._httpd = None
        self._thread = None

    @property
    def base(self) -> str:
        """The address a deployment's base URL names — without the slash."""
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def start(self):
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) or b"{}"
                endpoint.requests.append({"path": self.path,
                                          "body": json.loads(raw)})
                status, body = endpoint.answers.get(self.path, (404, RECORDED_404))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = start_server(self._httpd)
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


@pytest.fixture
def server():
    """A server answering the measured pair; stopped however the test ends."""
    endpoint = BisectedEndpoint().start()
    yield endpoint
    endpoint.stop()


def settings(base_url, *, api_key=KEY):
    return config.ModelSettings(base_url=base_url, model_id=MODEL, api_key=api_key)


def test_the_two_branches_build_the_same_body_and_one_url(server, monkeypatch,
                                                          tmp_path):
    """The bisection, in one test: the body is identical, the URL is one slash.

    The endpoint the resolver hands a Worker for ``testwriter-small`` is the
    deployment's own (:func:`endpoints.default_endpoint`) — that is the branch
    the 2026-09-27 run took, and the profile named no settings file to change
    it. With the deployment's base URL ending in ``/``, the endpoint branch and
    the deployment branch must send the *same* payload to the *same*
    ``/v1/chat/completions``; before ``b26f86a`` the endpoint branch sent the
    same payload to ``/v1//chat/completions`` and the provider answered 404
    (see the module docstring, and ``RECORDED_404``). Without the ``rstrip``
    this test fails on the second path and on the refusal.
    """
    monkeypatch.setenv("WORKER_BASE_URL", server.base + "/")
    monkeypatch.setenv("WORKER_MODEL_ID", MODEL)
    monkeypatch.setenv("WORKER_API_KEY", KEY)

    resolved = endpoints.Resolver(tmp_path, CATALOG).resolve("testwriter-small")
    assert resolved.provider.name == endpoints.DEPLOYMENT
    assert resolved.model == MODEL
    assert resolved.api_key_env == endpoints.WORKER_KEY_ENV

    # The deployment branch reads its address and key from the client's own
    # settings; the endpoint branch from the resolved endpoint and WORKER_*.
    # Same base URL, trailing slash included — that is the deployment's shape.
    deployment = ModelClient(settings(server.base + "/"), timeout=5)
    first = deployment.chat(MESSAGES, TOOLS)
    second = deployment.chat(MESSAGES, TOOLS, endpoint=resolved)

    assert [request["path"] for request in server.requests] == [ANSWERED, ANSWERED], (
        "the endpoint branch built a path the provider does not route")
    assert server.requests[0]["body"] == server.requests[1]["body"], (
        "the two branches send different bodies, so this is no longer a "
        "bisection with one variable")
    # Both answers are the one-slash path's: the reply, its usage and the
    # absence of a doubled slash are what the fix has to keep.
    assert (first.tokens_in, first.tokens_out) == (11, 7)
    assert (second.tokens_in, second.tokens_out) == (11, 7)


def test_a_404_that_names_no_model_is_reported_as_the_address():
    """The recorded 404 is the address answering, and the client says so.

    ``EndpointRefused``'s reason word stays ``model`` — the vocabulary
    has no other, and the request reached no model — but the detail must not
    leave a reader believing the provider said its model was gone. This is the
    exact body of the 2026-09-27 refusals.
    """
    endpoint = BisectedEndpoint({ANSWERED: (404, RECORDED_404)}).start()
    try:
        with pytest.raises(EndpointRefused) as excinfo:
            ModelClient(settings(endpoint.base + "/"),
                        timeout=5).chat(MESSAGES, TOOLS)
    finally:
        endpoint.stop()

    error = excinfo.value
    assert error.reason == "model"          # still a refused endpoint, not a 5xx
    assert RECORDED_404.decode("utf-8") in error.detail
    assert "named no model" in error.detail
    assert "address" in error.detail


def test_a_404_that_names_the_model_keeps_the_providers_own_words():
    """The other side of the same status: a provider 404 is quoted unchanged.

    A body that names the model is the provider saying which model it does not
    serve; the client must not decorate it, or a reader loses the one sentence
    that says what to fix.
    """
    endpoint = BisectedEndpoint({ANSWERED: (404, NAMED_404)}).start()
    try:
        with pytest.raises(EndpointRefused) as excinfo:
            ModelClient(settings(endpoint.base + "/"),
                        timeout=5).chat(MESSAGES, TOOLS)
    finally:
        endpoint.stop()

    assert excinfo.value.reason == "model"
    assert excinfo.value.detail == NAMED_404.decode("utf-8")
