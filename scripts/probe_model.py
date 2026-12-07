#!/usr/bin/env python3
"""probe_model.py — a one-shot probe of the configured model endpoint.

Answers two facts that can only be checked from a host that can reach the
endpoint, which is why this is a script a human runs rather than a service:

  1. What model id does the endpoint serve?  (GET /v1/models)
  2. Does that model return a well-formed OpenAI *tool call*?
     (POST /v1/chat/completions with a `tools` definition)

Fact 2 decides whether the agent loop's tool calling is usable at all.

The endpoint, the model id and the token are **deployment values** and are read
from `agentctl.config`: the Workers' with no flag, the Planner's with
`--planner`. Nothing here has a default address or a model id, and passing
`--base-url` or `--model` overrides the configured value for one run only.

    python3 scripts/probe_model.py
    python3 scripts/probe_model.py --planner
    python3 scripts/probe_model.py --base-url http://127.0.0.1:8000/v1 --model <id>

Stdlib only. Exits 0 if a tool call was produced, 2 if not, 1 on error.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import config  # noqa: E402

# One deliberately tool-shaped task: to answer it the model must CALL the
# tool, not describe it. A model with working tool support returns a
# `tool_calls` entry with valid JSON arguments.
TOOLS = [{
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Write text to a file in the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "relative file path"},
                "content": {"type": "string", "description": "file contents"},
            },
            "required": ["path", "content"],
        },
    },
}]

PROMPT = ("Create a file named hello.txt containing exactly the text "
          "'hello world'. Use the write_file tool to do it. Do not answer "
          "in prose.")


def settings(planner: bool) -> config.ModelSettings:
    """The endpoint to probe, from configuration and nothing else."""
    if planner:
        return config.ModelSettings(
            base_url=config.require("PLANNER_BASE_URL"),
            model_id=config.require("PLANNER_MODEL_ID"),
            api_key=config.optional("PLANNER_API_KEY"),
        )
    return config.worker_model()


def _headers(api_key: str | None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _post(url: str, payload: dict, api_key: str | None,
          timeout: int = 120) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers=_headers(api_key), method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _get(url: str, api_key: str | None, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers=_headers(api_key), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Probe the configured model endpoint.")
    ap.add_argument("--planner", action="store_true",
                    help="probe the Planner's endpoint (PLANNER_*) instead of "
                         "the Workers' (WORKER_*)")
    ap.add_argument("--base-url", default=None,
                    help="override the configured base URL for this run")
    ap.add_argument("--model", default=None,
                    help="override the configured model id for this run")
    args = ap.parse_args(argv)

    try:
        configured = settings(args.planner)
    except config.ConfigError as error:
        print(f"config error: {error}", flush=True)
        return 1

    base = (args.base_url or configured.base_url).rstrip("/")
    api_key = configured.api_key

    print(f"probing {base}")
    # -- Fact 1: served model id ------------------------------------------
    try:
        models = _get(f"{base}/models", api_key)
        ids = [m.get("id") for m in models.get("data", [])]
        print(f"\n[1] models served: {ids or '(none reported)'}")
    except urllib.error.HTTPError as e:
        print(f"\n[1] /models -> HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
        return 1
    except Exception as e:
        print(f"\n[1] could not reach {base}/models: {type(e).__name__}: {e}")
        print("    (run this ON the host that can see the endpoint)")
        return 1

    model = args.model or configured.model_id or (ids[0] if ids else None)
    if not model:
        print("    no model id to test; pass --model")
        return 1
    print(f"    testing model: {model}")

    # -- Fact 2: does it emit a tool call? --------------------------------
    print("\n[2] asking for a tool call ...")
    try:
        resp = _post(f"{base}/chat/completions", {
            "model": model,
            "messages": [{"role": "user", "content": PROMPT}],
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": 512,
        }, api_key)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:400]
        print(f"    HTTP {e.code}: {body}")
        if e.code == 400 and "tool" in body.lower():
            print("    -> backend rejects `tools`; this model cannot run the tool loop.")
            return 2
        return 1
    except Exception as e:
        print(f"    call failed: {type(e).__name__}: {e}")
        return 1

    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message", {})
    tool_calls = msg.get("tool_calls")
    finish = choice.get("finish_reason")

    if tool_calls:
        call = tool_calls[0]
        fn = call.get("function", {})
        name = fn.get("name")
        raw_args = fn.get("arguments", "")
        try:
            parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            ok_args = isinstance(parsed, dict) and "path" in parsed and "content" in parsed
        except json.JSONDecodeError:
            parsed, ok_args = None, False
        print(f"    finish_reason={finish!r}  tool={name!r}")
        print(f"    arguments: {raw_args}")
        if name == "write_file" and ok_args:
            print("\n    VERDICT: tool-calling WORKS cleanly.")
            return 0
        print("\n    VERDICT: a tool call came back but it is malformed / wrong.")
        print("    -> tool-calling is FLAKY; expect retries in the loop.")
        return 2

    print(f"    finish_reason={finish!r}; NO tool_calls in the reply.")
    print(f"    content was: {msg.get('content', '')[:300]!r}")
    print("\n    VERDICT: no tool call produced.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
