"""tests/test_merge_one.py — the human's merge tool takes one pull request.

`agentctl merge <project> <number>` has exactly one form: the human names one
pull request, the guard looks at it (``tests/test_merge.py``), and the one merge
request of this code base is sent with the human's token. Nothing in the
product walks a plan, a list or a queue of pull requests and merges them: every
merge is the owner's own action for that pull request, after reading it.

Proved here:

- **One form.** The command's help names no option but ``--help``, and a merge
  without a number is a usage error that sends nothing.
- **One caller.** In the product, only the command line calls ``merge.merge``,
  once, outside any loop; the merge module calls it nowhere itself and holds
  the guard and the one merge request and nothing else.
- **What the guard's caller is told.** A forge that answers HTTP 405 right
  after another merge, or cuts the connection, is a :class:`merge.ForgeBusy`
  refusal — the benchmark harness's own merge step asks again on it — and any
  other refusal of the forge is a plain one. Neither carries the human's token:
  not in an event's fields, not in the refusal's text.
- **The forge's address.** The tool reaches the forge at its address inside
  the stack, never at the address a person opens in a browser.

The forge is ``tests/test_merge.py``'s fake, a real HTTP server; the queue side
runs against a fresh, migrated throwaway database.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import merge  # noqa: E402
from _support import start_server  # noqa: E402
from test_merge import (  # noqa: E402,F401
    HUMAN_TOKEN, NUMBER, PROJECT, REPO, _Forge, _Handler, cli_env, client, emits,
    forge, seed_task,
)

#: What a person opens in a browser: on the test VM the `cli` service got
#: `http://127.0.0.1:3200/`, which inside the container is the container itself.
#: Port 9 (discard) answers nothing here either.
BROWSER_URL = "http://127.0.0.1:9/"


# --- one form --------------------------------------------------------------------


def test_the_merge_command_has_no_option_but_help(capsys):
    from agentctl import cli

    with pytest.raises(SystemExit) as stopped:
        cli.main(["merge", "--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    assert "project" in text and "number" in text
    assert set(re.findall(r"(?<![\w-])--[\w-]+", text)) == {"--help"}


def test_a_merge_without_a_number_is_a_usage_error_and_sends_nothing(
        conn, cli_env, capsys):
    from agentctl import cli

    seed_task(conn)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["merge", "tsq"], connect=lambda: conn)
    assert stopped.value.code == 2
    assert "number" in capsys.readouterr().err
    assert cli_env.merges == []


# --- one caller ------------------------------------------------------------------


def _calls_of_merge(tree) -> list:
    """Every call of ``merge.merge`` (or a name imported as it) in one module,
    each with whether a loop or a comprehension encloses it."""
    found = []

    def visit(node, looped):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "merge"
                    and isinstance(func.value, ast.Name) and func.value.id == "merge"):
                found.append((node.lineno, looped))
        inner = looped or isinstance(node, (
            ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp,
            ast.DictComp, ast.GeneratorExp))
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, False)
    return found


def test_only_the_command_line_calls_the_merge_once_and_outside_any_loop():
    callers = {}
    for area in ("agentctl", "planner_panel"):
        for path in sorted((REPO / area).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and (
                        node.module.endswith("merge")):
                    imported = [alias.name for alias in node.names]
                    assert "merge" not in imported, (
                        f"{path.relative_to(REPO)} imports the merge by name")
            calls = _calls_of_merge(tree)
            if calls:
                callers[path.relative_to(REPO).as_posix()] = calls
    assert list(callers) == ["agentctl/cli.py"]
    assert [looped for _line, looped in callers["agentctl/cli.py"]] == [False]


def test_the_merge_module_holds_the_guard_and_the_one_merge_and_nothing_else():
    path = REPO / "agentctl" / "merge.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = sorted(node.name for node in tree.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    assert functions == ["_field", "_head_sha", "_is_draft", "_merge_request",
                         "_refused", "_task_of_pull", "_unread", "guard", "merge"]
    classes = sorted(node.name for node in tree.body if isinstance(node, ast.ClassDef))
    assert classes == ["ForgeBusy", "MergeRefused"]
    # The merge is sent from `merge` alone: nothing in the module calls it.
    called = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == "merge"]
    assert called == []


def test_the_check_finds_a_merge_in_a_loop():
    """The lock above is only as good as its walk: a loop over pull requests
    that merges each is found."""
    tree = ast.parse("def walk(numbers):\n"
                     "    for number in numbers:\n"
                     "        merge.merge(conn, forge, project, number, token=t)\n"
                     "    [merge.merge(c, f, p, n, token=t) for n in numbers]\n")
    assert [looped for _line, looped in _calls_of_merge(tree)] == [True, True]


# --- what the guard's caller is told ---------------------------------------------


class _Cutting(_Handler):
    """The fake forge, except that a merge request gets no answer at all."""

    def do_POST(self):
        if self.server.forge.merge_status == "drop":
            self.server.forge.merges.append((NUMBER, "", {}))
            self.close_connection = True
            return
        super().do_POST()


@pytest.fixture()
def cutting_forge():
    state = _Forge()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Cutting)
    server.forge = state
    thread = start_server(server)
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def test_a_405_from_the_forge_is_a_busy_refusal(conn, forge):
    state, url = forge
    state.merge_status = 405
    seed_task(conn)
    with pytest.raises(merge.ForgeBusy, match="405"):
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)


def test_a_merge_with_no_answer_is_a_busy_refusal(conn, cutting_forge):
    state, url = cutting_forge
    state.merge_status = "drop"
    seed_task(conn)
    with pytest.raises(merge.ForgeBusy, match="no answer|could not be reached"):
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    assert len(state.merges) == 1


def test_any_other_refusal_of_the_forge_is_a_plain_one(conn, forge):
    state, url = forge
    state.merge_status = 409
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="409") as refused:
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    assert not isinstance(refused.value, merge.ForgeBusy)


@pytest.mark.parametrize("answer", [405, "drop"])
def test_a_busy_forge_never_puts_the_token_in_an_event_or_a_refusal(
        conn, cutting_forge, emits, answer):
    """The refusal ``merge.merge`` raises on a busy forge, and the
    ``merge.refused`` event it emits, name the pull request and the status or
    the lost answer — never the token the request carried."""
    state, url = cutting_forge
    state.merge_status = answer
    seed_task(conn)

    with pytest.raises(merge.ForgeBusy) as refused:
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)

    assert HUMAN_TOKEN not in str(refused.value)
    said = [fields for component, kind, fields in emits
            if (component, kind) == ("merge", "merge.refused")]
    assert said and said[-1]["reason"] == str(refused.value)
    for _component, _kind, fields in emits:
        assert HUMAN_TOKEN not in json.dumps(fields, default=str)


# --- the forge's address ---------------------------------------------------------


def test_the_merge_reaches_the_forge_with_a_loopback_root_url(conn, cli_env, capsys,
                                                             monkeypatch):
    """On the test VM `cli merge bmd2 14` answered "Connection refused": the
    `cli` service's FORGEJO_ROOT_URL is the host's `http://127.0.0.1:3200/`,
    and inside the container that is the container. The merge tool talks to
    the forge at its address inside the stack, as the builder does."""
    from agentctl import cli

    monkeypatch.setenv("FORGEJO_ROOT_URL", BROWSER_URL)
    seed_task(conn)

    code = cli.main(["merge", "tsq", str(NUMBER)], connect=lambda: conn)

    assert code == 0 and [entry[0] for entry in cli_env.merges] == [NUMBER]
    assert f"merged #{NUMBER}" in capsys.readouterr().out


def test_the_merge_tool_reads_the_internal_address_from_config(monkeypatch):
    from agentctl import cli, config

    monkeypatch.setenv("FORGEJO_ROOT_URL", BROWSER_URL)
    assert cli._forge_url() == config.forgejo_address() == "http://forgejo:3000"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
