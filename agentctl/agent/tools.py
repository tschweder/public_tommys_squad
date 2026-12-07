"""agentctl/agent/tools.py — the four Worker tools.

Every tool executes inside the Sandbox with ``sandbox.exec``; paths are
relative and are refused before the Sandbox is touched. An unknown tool
or bad arguments return an error string, never raise.

This module adds the one rule a machine can check about a blind overwrite:
``write_file`` to a path that already exists in the Sandbox is
refused unless this attempt has already read that path with ``read_file``.
The set of read paths lives on the Sandbox — one Sandbox is one attempt —
and the rule is not a gate: the refusal is an ordinary tool result, and it
changes no verdict. Creating a new file is never refused.
"""

from __future__ import annotations

import shlex
from pathlib import PurePosixPath

from .. import debuglog

COMPONENT = "agent"

# Where one Sandbox keeps the paths this attempt has read. It is set on the
# Sandbox itself, so a second attempt (a second Sandbox) starts with none.
_READ_PATHS = "_tomsquad_read_paths"

# The guarded write: one shell command that tests and writes, so a refusal
# never races the write. The marker and the exit code say which happened.
_REFUSED_MARK = "tomsquad:refused"
_REFUSED_EXIT = 3

_TOOLS_PARAM_OBJECT = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "relative path"}},
}

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file's text (capped at 64 KiB).",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    }},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a file with UTF-8 content.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    }},
    {"type": "function", "function": {
        "name": "list_dir",
        "description": "List a directory with `ls -la`.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "defaults to '.'"}},
        },
    }},
    {"type": "function", "function": {
        "name": "run",
        "description": "Run a shell command in /workspace (120 s limit).",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    }},
]


def _check_path(path) -> str:
    """Refuse absolute paths and `..` before the Sandbox is touched."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    posix = PurePosixPath(path)
    if posix.is_absolute() or ".." in posix.parts or path.startswith("/"):
        raise ValueError(f"refused path {path!r}: not a relative path")
    return path


def _read_paths(sandbox) -> set | None:
    """The paths this attempt has read out of the Sandbox, or None.

    ``None`` means this Sandbox will not hold the set (an object with no
    ``__dict__``): nothing is then refused, because a rule that cannot be
    remembered must never block a write (the refusal is a courtesy
    to the Worker, not a gate).
    """
    paths = getattr(sandbox, _READ_PATHS, None)
    if paths is not None:
        return paths
    paths = set()
    try:
        setattr(sandbox, _READ_PATHS, paths)
    except (AttributeError, TypeError):
        return None
    return paths


def _write(sandbox, path: str, content: str, *, guarded: bool) -> tuple[str, bool]:
    """Write one file; return ``(result, refused)``.

    A guarded write tests for the path's existence and writes in the same
    command, so the file is either refused untouched or replaced whole.
    """
    quoted = shlex.quote(path)
    parent = shlex.quote(str(PurePosixPath(path).parent))
    if guarded:
        command = (f"mkdir -p {parent} && if [ -e {quoted} ]; then"
                   f" echo {_REFUSED_MARK}; exit {_REFUSED_EXIT};"
                   f" else cat > {quoted}; fi")
    else:
        command = f"mkdir -p {parent} && cat > {quoted}"
    result = sandbox.exec(command, timeout=30, stdin=content.encode("utf-8"))
    if guarded and result.exit_code == _REFUSED_EXIT and _REFUSED_MARK in result.output:
        return "", True
    if result.exit_code != 0:
        return f"exit {result.exit_code}\n{result.output}", False
    return "ok", False


def execute(sandbox, name, args) -> str:
    """Run one tool; the return value is always a string."""
    args = args if isinstance(args, dict) else {}
    try:
        if name == "read_file":
            path = _check_path(args.get("path"))
            result = sandbox.exec(f"cat {shlex.quote(path)}", timeout=30)
            if result.exit_code != 0:
                return f"exit {result.exit_code}\n{result.output}"
            # Only a read that found the file licenses a later overwrite: a
            # Worker that saw "no such file" has read no content.
            paths = _read_paths(sandbox)
            if paths is not None:
                paths.add(path)
            return result.output
        if name == "write_file":
            path = _check_path(args.get("path"))
            content = args.get("content")
            if not isinstance(content, str):
                return "error: write_file needs string content"
            paths = _read_paths(sandbox)
            guarded = paths is not None and path not in paths
            outcome, refused = _write(sandbox, path, content, guarded=guarded)
            if refused:
                debuglog.emit(COMPONENT, "agent.write_refused", path=path)
                return f"refused: read {path} before overwriting it"
            return outcome
        if name == "list_dir":
            path = _check_path(args.get("path") or ".")
            result = sandbox.exec(f"ls -la {shlex.quote(path)}", timeout=30)
            return result.output if result.exit_code == 0 else \
                f"exit {result.exit_code}\n{result.output}"
        if name == "run":
            command = args.get("command")
            if not isinstance(command, str) or not command.strip():
                return "error: run needs a command string"
            # The Acceptance Command writes its report to $TOMSQUAD_JUNIT, the
            # same path the Scheduler's own run uses — so a Worker can
            # run it exactly as its briefing shows it.
            result = sandbox.exec(
                "mkdir -p /tmp/tomsquad && export TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml"
                " && " + command, timeout=120)
            return f"exit {result.exit_code}\n{result.output[-16 * 1024:]}"
        return f"error: unknown tool {name!r}"
    except Exception as error:  # a tool failure is a message to the model
        return f"error: {type(error).__name__}: {error}"