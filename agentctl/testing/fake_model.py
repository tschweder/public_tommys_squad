"""agentctl/testing/fake_model.py — a scripted OpenAI-compatible server.
A test double: it lets the agent loop run against canned
replies with no model and no network beyond 127.0.0.1.
"""

# debug: exempt — test double

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeModel:
    """Serves GET /v1/models and POST /v1/chat/completions on 127.0.0.1:0.

    The responder receives the request JSON and returns a simplified
    reply body ``{"content": ..., "tool_calls": [{"name", "arguments"}],
    "usage": {...}}``, an int HTTP status to fail with, or ``bytes`` to answer
    200 with exactly those bytes (a malformed reply).

    ``model_fields`` is added to the model's entry in ``/v1/models`` (vLLM
    names its ``max_model_len`` there), and ``routes`` answers other paths a
    local server serves — ``{"GET /props": {...}, "POST /api/show": {...}}``.
    """

    def __init__(self, responder):
        self.responder = responder
        self.requests = 0
        self.model_fields: dict = {}
        self.routes: dict = {}
        self._httpd = None
        self._thread = None

    def start(self) -> str:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                pass

            def do_GET(self):
                if self.path.rstrip("/") == "/v1/models":
                    body = json.dumps({
                        "object": "list",
                        "data": [{"id": "fake-model", "object": "model",
                                  **fake.model_fields}],
                    }).encode("utf-8")
                    self._send(200, body)
                elif f"GET {self.path.rstrip('/')}" in fake.routes:
                    self._send(200, json.dumps(
                        fake.routes[f"GET {self.path.rstrip('/')}"]).encode("utf-8"))
                else:
                    self._send(404, b'{"error": "not found"}')

            def do_POST(self):
                if f"POST {self.path.rstrip('/')}" in fake.routes:
                    self._send(200, json.dumps(
                        fake.routes[f"POST {self.path.rstrip('/')}"]).encode("utf-8"))
                    return
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, b'{"error": "not found"}')
                    return
                length = int(self.headers.get("Content-Length", 0))
                request = json.loads(self.rfile.read(length) or b"{}")
                fake.requests += 1
                body = fake.responder(request)
                if isinstance(body, int):
                    self._send(body, b'{"error": "scripted failure"}')
                    return
                if isinstance(body, bytes):
                    # A reply the client cannot read: sent as it is, with 200.
                    self._send(200, body)
                    return
                tool_calls = []
                for index, call in enumerate(body.get("tool_calls") or []):
                    tool_calls.append({
                        "id": f"call_{index}",
                        "type": "function",
                        "function": {"name": call["name"],
                                     "arguments": json.dumps(call.get("arguments", {}))},
                    })
                response = {
                    "object": "chat.completion",
                    "model": "fake-model",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": body.get("content", ""),
                            "tool_calls": tool_calls,
                        },
                        # A responder may say how the reply ended — "length"
                        # is a reply cut off at the output limit.
                        "finish_reason": body.get("finish_reason") or (
                            "tool_calls" if tool_calls else "stop"),
                    }],
                    "usage": body.get("usage") or {"prompt_tokens": 10,
                                                   "completion_tokens": 5},
                }
                self._send(200, json.dumps(response).encode("utf-8"))

            def _send(self, code: int, body: bytes):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None