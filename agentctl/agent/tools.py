"""agentctl/agent/tools.py — the five Worker tools.

Every tool executes inside the Sandbox with ``sandbox.exec`` — ``edit_file``
reads the file it changes with ``sandbox.read_file``, which returns its exact
bytes; paths are relative and are refused before the Sandbox is touched. An
unknown tool or bad arguments return an error string, never raise.

This module adds the one rule a machine can check about a blind overwrite:
``write_file`` — and ``edit_file``, which follows every rule ``write_file``
follows for paths — to a path that already exists in the Sandbox is
refused unless this attempt has already read that path with ``read_file``.
The set of read paths lives on the Sandbox — one Sandbox is one attempt —
and the rule is not a gate: the refusal is an ordinary tool result, and it
changes no verdict. Creating a new file is never refused.

``read_file`` reads a file whole, or a range of its lines from ``first_line``
on, ``line_count`` of them. A long file cannot reach the model whole: the loop
keeps a result whole only up to its cap, so the caller passes that cap and a
read that would be longer is answered in whole lines from its first, below it.
An answer that is cut — by the caller's range or by the cap — ends in one line
that says how many lines the file has and which line to read on from, the way
the Planner's ``read_file`` names the offset of its next piece. A read with no
range that fits under the cap is the file's text and nothing else, as it always
was.

``edit_file`` replaces one exact passage of a file with its replacement, when
the passage occurs exactly once; when it occurs never or more than once nothing
changes and the answer says which. It works on the file's bytes, so nothing
around the passage changes, whatever its encoding.
"""

from __future__ import annotations

import re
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

# The room a read keeps below the caller's cap for the line that ends a cut
# answer. That line names line numbers only, never the path, so it is short.
READ_NOTE_ROOM = 200

# A digit string is read as its number: a model that writes "40" for a line
# number gets the piece, not a refusal that costs it a turn.
_DIGITS = re.compile(r"^[0-9]+$")

_TOOLS_PARAM_OBJECT = {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "relative path"}},
}

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": ("Read a file's text, whole or from first_line on,"
                        " line_count lines. A long file comes in pieces of whole"
                        " lines; a piece that is cut ends by saying how many"
                        " lines the file has and the first_line to read on from."),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "first_line": {"type": "integer",
                               "description": "the first line to read, from 1"},
                "line_count": {"type": "integer",
                               "description": "how many lines to read"},
            },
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
        "name": "edit_file",
        "description": ("Change a passage of an existing file: old_text is"
                        " replaced by new_text when it occurs exactly once."
                        " When it occurs never or more than once nothing changes"
                        " and the answer says which. Read the file first; create"
                        " a new file with write_file."),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string",
                             "description": "the exact passage to replace"},
                "new_text": {"type": "string",
                             "description": "what replaces it"},
            },
            "required": ["path", "old_text", "new_text"],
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


def _licence(sandbox, path: str) -> None:
    """Record that this attempt has read ``path`` — it was shown its content.

    Only a read that showed the file licenses a later overwrite: a Worker that
    saw "no such file", or a line past the file's end, has read no content.
    """
    paths = _read_paths(sandbox)
    if paths is not None:
        paths.add(path)


def _line_number(args: dict, key: str) -> int | None:
    """``first_line`` or ``line_count`` as a whole number from 1, or None."""
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, str) and _DIGITS.match(value.strip()):
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{key} must be a whole number from 1 up, not {value!r}")
    return value


def _split_lines(text: str) -> list[str]:
    """``text`` as its lines, each with its newline; only ``\\n`` ends a line.

    The line numbers are ``sed``'s and ``tail``'s, so a form feed or a carriage
    return inside a line does not start a new one, as it would for
    ``str.splitlines``. A last line without a newline is a line.
    """
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _whole_lines(text: str) -> str:
    """``text`` without its last line, which an output bound may have cut.

    Unless that line is the only one: a first line longer than the bound is
    then all there is, and its start is what the answer shows.
    """
    lines = _split_lines(text)
    return "".join(lines[:-1] if len(lines) > 1 else lines)


def _line_total(text: str) -> int:
    """How many lines ``text`` holds, counted the way ``sed -n '$='`` counts."""
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def _lines_word(count: int) -> str:
    """``count`` with "line" or "lines", as a sentence says it."""
    return f"{count} line" if count == 1 else f"{count} lines"


def _piece(path: str, text: str, first: int, total: int, budget: int | None) -> str:
    """One answer of a read that is cut: whole lines, and where to read on.

    ``text`` is the file from line ``first`` on, as far as the caller's range
    reaches; ``total`` is the whole file's number of lines. Whole lines are kept
    while they fit ``budget`` characters; the last line of the answer says
    which lines these are of how many, and the line to read on from — or that
    the file ends here. A single line longer than the budget is cut, and the
    answer says so.
    """
    if first > total:
        return f"{path} has {_lines_word(total)}: line {first} is past its end."
    lines = _split_lines(text)
    shown: list[str] = []
    size = 0
    for line in lines:
        if budget is not None and size + len(line) > budget:
            break
        shown.append(line)
        size += len(line)
    if not shown and lines:
        # The line may have arrived cut by a byte bound, so its own length is
        # not known here: the answer names the budget it keeps to, which is.
        note = (f"[line {first} is longer than {budget} characters and only its"
                f" start is shown; the file has {_lines_word(total)}.")
        note += (f" Read on with first_line {first + 1}.]" if first < total
                 else " It is the last line.]")
        return f"{lines[0][:budget]}\n{note}"
    end = first + len(shown) - 1
    body = "".join(shown)
    if end < total:
        note = f"[lines {first}–{end} of {total}. Read on with first_line {end + 1}.]"
    else:
        note = f"[lines {first}–{end} of {total}: the end of the file.]"
    return body + ("" if body.endswith("\n") or not body else "\n") + note


def _read(sandbox, path: str, args: dict, cap: int | None) -> str:
    """``read_file``: the file whole, or a piece that says where to read on."""
    first = _line_number(args, "first_line")
    count = _line_number(args, "line_count")
    budget = None if cap is None else max(cap - READ_NOTE_ROOM, 1)
    if first is None and count is None:
        result = sandbox.exec(f"cat {shlex.quote(path)}", timeout=30)
        if result.exit_code != 0:
            return f"exit {result.exit_code}\n{result.output}"
        _licence(sandbox, path)
        if cap is None or (len(result.output) <= cap and not result.truncated):
            return result.output
        if not result.truncated:
            return _piece(path, result.output, 1, _line_total(result.output), budget)
        # Past the Sandbox's output bound `cat` was kept only in part: the
        # number of lines is asked of the file itself.
        counted = sandbox.exec(f"sed -n '$=' {shlex.quote('./' + path)}", timeout=30)
        if counted.exit_code != 0:
            return f"exit {counted.exit_code}\n{counted.output}"
        total = int(counted.output.strip() or 0)
        return _piece(path, _whole_lines(result.output), 1, total, budget)
    first = first or 1
    # One command: anything but a regular file gets `cat`'s own answer; then
    # the file's number of lines on a line of its own, then the range. The
    # range is bounded in bytes so that every character the budget can hold
    # arrives, and no more than that.
    quoted = shlex.quote("./" + path)
    take = f" | head -n {count}" if count is not None else ""
    bound = f" | head -c {4 * budget + 4}" if budget is not None else ""
    result = sandbox.exec(
        f"[ -f {quoted} ] || exec cat {quoted}; "
        f"printf '%s\\n' \"$(sed -n '$=' {quoted})\"; "
        f"tail -n +{first} {quoted}{take}{bound}", timeout=30)
    if result.exit_code != 0:
        return f"exit {result.exit_code}\n{result.output}"
    header, _, text = result.output.partition("\n")
    header = header.strip()
    # `sed` names no line of an empty file; anything else that is not a
    # number is not a regular file's answer, and is passed on as it came.
    if header and not header.isdigit():
        return f"exit {result.exit_code}\n{result.output}"
    total = int(header or 0)
    # A piece shows content and licenses an overwrite; a line past the end
    # shows none, and a Worker that saw no content has read none.
    if first <= total:
        _licence(sandbox, path)
    if result.truncated:
        text = _whole_lines(text)
    return _piece(path, text, first, total, budget)


def _occurrences(data: bytes, passage: bytes) -> int:
    """How often ``passage`` occurs in ``data``, overlapping ones included."""
    count, at = 0, data.find(passage)
    while at != -1:
        count += 1
        at = data.find(passage, at + 1)
    return count


def _edit(sandbox, path: str, args: dict) -> str:
    """``edit_file``: replace one exact passage that occurs exactly once."""
    old_text, new_text = args.get("old_text"), args.get("new_text")
    if not isinstance(old_text, str) or not old_text:
        return "error: edit_file needs old_text, the passage to replace, as a non-empty string"
    if not isinstance(new_text, str):
        return "error: edit_file needs new_text, what replaces the passage, as a string"
    data = sandbox.read_file(path)
    if data is None:
        debuglog.emit(COMPONENT, "agent.edit_refused", path=path, reason="no_file")
        return f"unchanged: {path} does not exist; create a new file with write_file."
    paths = _read_paths(sandbox)
    if paths is not None and path not in paths:
        debuglog.emit(COMPONENT, "agent.edit_refused", path=path, reason="unread")
        return f"refused: read {path} before editing it"
    passage = old_text.encode("utf-8")
    found = _occurrences(data, passage)
    if found == 0:
        debuglog.emit(COMPONENT, "agent.edit_refused", path=path, reason="never")
        return f"unchanged: the passage to replace does not occur in {path}."
    if found > 1:
        debuglog.emit(COMPONENT, "agent.edit_refused", path=path, reason="many",
                      occurrences=found)
        return (f"unchanged: the passage to replace occurs {found} times in {path};"
                f" give a longer passage that occurs exactly once.")
    at = data.find(passage)
    changed = data[:at] + new_text.encode("utf-8") + data[at + len(passage):]
    outcome, _refused = _write(sandbox, path, changed, guarded=False)
    return outcome


def _write(sandbox, path: str, content: str | bytes, *,
           guarded: bool) -> tuple[str, bool]:
    """Write one file; return ``(result, refused)``.

    A guarded write tests for the path's existence and writes in the same
    command, so the file is either refused untouched or replaced whole.
    ``content`` is text, written as UTF-8, or the exact bytes an edit made.
    """
    quoted = shlex.quote(path)
    parent = shlex.quote(str(PurePosixPath(path).parent))
    if guarded:
        command = (f"mkdir -p {parent} && if [ -e {quoted} ]; then"
                   f" echo {_REFUSED_MARK}; exit {_REFUSED_EXIT};"
                   f" else cat > {quoted}; fi")
    else:
        command = f"mkdir -p {parent} && cat > {quoted}"
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    result = sandbox.exec(command, timeout=30, stdin=data)
    if guarded and result.exit_code == _REFUSED_EXIT and _REFUSED_MARK in result.output:
        return "", True
    if result.exit_code != 0:
        return f"exit {result.exit_code}\n{result.output}", False
    return "ok", False


def execute(sandbox, name, args, *, cap: int | None = None) -> str:
    """Run one tool; the return value is always a string.

    ``cap`` is how many characters of a result the conversation keeps whole
    (the loop's cap for this endpoint); ``read_file`` keeps its answer under it.
    ``None`` caps nothing, and a read with no range is then the file whole.
    """
    args = args if isinstance(args, dict) else {}
    try:
        if name == "read_file":
            return _read(sandbox, _check_path(args.get("path")), args, cap)
        if name == "edit_file":
            return _edit(sandbox, _check_path(args.get("path")), args)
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