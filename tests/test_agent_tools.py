"""tests/test_agent_tools.py — a Worker reads before it overwrites.

The first ``write_file`` to a path that already exists in the
Sandbox is refused, unless the same attempt has already read that path with
``read_file``; the refusal is an ordinary tool result that names the path;
creating a new file is never refused. The rule is per attempt and lives in the
builder's memory — one Sandbox is one attempt — and it is not a gate: it
changes no verdict.

``read_file`` reads a range of lines, and an answer that is cut says how many
lines the file has and where to read on; ``edit_file`` replaces one exact
passage that occurs exactly once, under the same path rules as ``write_file``.

The double runs the tool's own command with a real ``sh`` in a temporary
directory, because the guard is a shell test: a Python re-implementation of it
would only test itself.
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, sandbox  # noqa: E402
from agentctl.agent import tools  # noqa: E402
from agentctl.agent.tools import execute  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402
from _support import requires_docker  # noqa: E402


class LocalSandbox:
    """A Sandbox double: the tool's command, run by ``sh`` in a temp directory.

    ``/workspace`` is this directory; every command the tools issue is a plain
    shell command, so running it here is what the Sandbox would do. The docker
    plumbing (``timeout``, the uid, the read-only root) is not modelled: none of
    it is what these tests are about.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.calls = []

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        proc = subprocess.run(["sh", "-c", command], cwd=self.root, input=stdin,
                              capture_output=True)
        # The Sandbox keeps at most MAX_OUTPUT_BYTES of a command's output for
        # the model and says so; so does this double.
        raw = proc.stdout + proc.stderr
        truncated = len(raw) > sandbox.MAX_OUTPUT_BYTES
        output = raw[:sandbox.MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
        return ExecResult(proc.returncode, output, truncated, False)

    def read_file(self, path, **_limits):
        """``Sandbox.read_file``: the real read script, run by ``sh`` here.

        The file's exact bytes, ``None`` for a path that is not there, and the
        Sandbox's own refusal for anything that is not a regular file.
        """
        proc = subprocess.run(["sh", "-c", sandbox._READ_SCRIPT, "tomsquad-read",
                               str(path)], cwd=self.root, capture_output=True)
        if proc.returncode == sandbox._READ_REFUSED:
            raise sandbox.UnsafeOutput(
                f"{path} is refused: {proc.stderr.decode().strip()}")
        if proc.returncode != 0:
            return None
        return proc.stdout


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return LocalSandbox(root)


def _write(box, path, content):
    return execute(box, "write_file", {"path": path, "content": content})


def _read(box, path):
    return execute(box, "read_file", {"path": path})


# --- creating a file is never refused ------------------------------------------


def test_creating_a_new_file_is_never_refused(box):
    assert _write(box, "src/new.py", "print(1)\n") == "ok"
    assert (box.root / "src" / "new.py").read_text() == "print(1)\n"


def test_a_second_write_to_a_file_this_attempt_created_is_refused(box):
    """It exists now, and this attempt has not read it."""
    assert _write(box, "src/new.py", "first\n") == "ok"
    assert _write(box, "src/new.py", "second\n") == "refused: read src/new.py before overwriting it"
    assert (box.root / "src" / "new.py").read_text() == "first\n"


# --- reading before overwriting -------------------------------------------------


def test_a_write_to_an_existing_unread_file_is_refused_and_writes_nothing(box):
    (box.root / "src").mkdir()
    (box.root / "src" / "x.py").write_text("original\n")
    assert _write(box, "src/x.py", "replaced\n") == \
        "refused: read src/x.py before overwriting it"
    assert (box.root / "src" / "x.py").read_text() == "original\n"


def test_a_write_after_a_read_succeeds(box):
    (box.root / "src").mkdir()
    (box.root / "src" / "x.py").write_text("original\n")
    assert _read(box, "src/x.py") == "original\n"
    assert _write(box, "src/x.py", "replaced\n") == "ok"
    assert (box.root / "src" / "x.py").read_text() == "replaced\n"


def test_a_read_that_found_nothing_does_not_license_an_overwrite(box):
    """A failed ``cat`` is not a read of a file: the Worker saw no content."""
    assert _read(box, "src/x.py").startswith("exit 1")
    assert _write(box, "src/x.py", "created\n") == "ok"      # a new path
    assert _write(box, "src/x.py", "blind\n") == \
        "refused: read src/x.py before overwriting it"
    assert (box.root / "src" / "x.py").read_text() == "created\n"


# --- the rule is per Sandbox ----------------------------------------------------


def test_the_read_set_is_per_sandbox(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "x.py").write_text("original\n")
    first, second = LocalSandbox(root), LocalSandbox(root)
    assert _read(first, "x.py") == "original\n"
    assert _write(first, "x.py", "replaced\n") == "ok"
    # a second Sandbox — a second attempt — starts with nothing read
    assert _write(second, "x.py", "blind\n") == \
        "refused: read x.py before overwriting it"


# --- instrumentation ------------------------------------------------------------


def test_the_refusal_is_emitted(box, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))

    (box.root / "x.py").write_text("original\n")
    assert _write(box, "x.py", "blind\n").startswith("refused")
    assert ("agent", "agent.write_refused", {"path": "x.py"}) in emitted


def test_an_allowed_write_emits_no_refusal(box, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))

    assert _write(box, "x.py", "new\n") == "ok"
    assert [kind for _c, kind, _f in emitted] == []


# --- The profile gate does not replace the read-before-write rule ------


def test_an_offered_write_file_still_obeys_read_before_write(tmp_path):
    """A profile that offers ``write_file`` gets the tool's own refusal for a
    blind overwrite: the profile gate refuses only what was not offered."""
    from agentctl.agent.loop import run_worker
    from agentctl.agent.model import ModelClient
    from agentctl.config import ModelSettings
    from agentctl.testing.fake_model import FakeModel

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "x.py").write_text("original\n", encoding="utf-8")
    box = LocalSandbox(root)
    prompt = tmp_path / "sys.md"
    prompt.write_text("YOU ARE A WORKER", encoding="utf-8")
    profile = {"name": "test-profile", "stage": "test",
               "system_prompt": str(prompt), "allowed_tools": ["write_file"],
               "max_turns": 4, "timeout": 60}
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return {"content": "",
                    "tool_calls": [{"name": "write_file",
                                    "arguments": {"path": "x.py",
                                                  "content": "blind\n"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return {"content": "done", "tool_calls": [],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        result = run_worker(sandbox=box, briefing="overwrite x.py",
                            profile=profile,
                            client=ModelClient(
                                ModelSettings(base_url=base_url,
                                              model_id="fake-model", api_key=None),
                                timeout=10),
                            correlation={"project": 1, "task": 7, "epoch": 2},
                            deadline_s=30)
    finally:
        fake.stop()

    assert result.stop_reason == "done"
    assert seen[1]["messages"][-1]["content"] == \
        "refused: read x.py before overwriting it"
    assert (root / "x.py").read_text(encoding="utf-8") == "original\n"


# --- read_file in pieces ------------------------------------------------------
#
# A Worker could not read a long file with read_file: a result over 12,000
# characters reached it as its first 8,000 and last 2,000, so it read the file
# in `sed -n` ranges through `run`, again and again. read_file now takes a
# first line and a number of lines, and an answer that is cut — by the
# caller's range or by the conversation's cap — says how many lines the file
# has and which line to read on from. Without a range it answers as before.

TEN = "".join(f"line {n}\n" for n in range(1, 11))


def _lines(first, last):
    return "".join(f"line {n}\n" for n in range(first, last + 1))


def _piece(box, path, **range_):
    return execute(box, "read_file", {"path": path, **range_})


def test_the_read_schema_offers_a_first_line_and_a_number_of_lines():
    schema = next(tool["function"] for tool in tools.TOOLS
                  if tool["function"]["name"] == "read_file")
    properties = schema["parameters"]["properties"]
    assert properties["first_line"]["type"] == "integer"
    assert properties["line_count"]["type"] == "integer"
    assert schema["parameters"]["required"] == ["path"]


def test_a_range_read_answers_the_first_piece_and_names_the_next_line(box):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line=1, line_count=3) == (
        _lines(1, 3) + "[lines 1–3 of 10. Read on with first_line 4.]")


def test_a_range_read_answers_a_later_piece(box):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line=4, line_count=3) == (
        _lines(4, 6) + "[lines 4–6 of 10. Read on with first_line 7.]")


def test_a_range_read_that_reaches_the_end_says_so(box):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line=8) == (
        _lines(8, 10) + "[lines 8–10 of 10: the end of the file.]")
    assert _piece(box, "ten.txt", first_line=8, line_count=50) == (
        _lines(8, 10) + "[lines 8–10 of 10: the end of the file.]")


def test_a_number_of_lines_alone_reads_from_the_first_line(box):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", line_count=2) == (
        _lines(1, 2) + "[lines 1–2 of 10. Read on with first_line 3.]")


def test_a_range_read_past_the_end_names_the_files_length(box):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line=11) == (
        "ten.txt has 10 lines: line 11 is past its end.")
    (box.root / "empty.txt").write_text("")
    assert _piece(box, "empty.txt", first_line=1) == (
        "empty.txt has 0 lines: line 1 is past its end.")


def test_a_last_line_without_a_newline_is_a_line(box):
    (box.root / "short.txt").write_text("one\ntwo")
    assert _piece(box, "short.txt", first_line=2) == (
        "two\n[lines 2–2 of 2: the end of the file.]")


def test_line_numbers_count_newlines_only(box):
    """A form feed or a carriage return inside a line is not a line break for
    ``sed`` and ``tail``, so it is none for the line numbers either."""
    (box.root / "odd.txt").write_text("a\fb\r\nc\n")
    assert _piece(box, "odd.txt", first_line=2) == (
        "c\n[lines 2–2 of 2: the end of the file.]")


def test_a_range_of_a_missing_file_is_the_same_error_and_licenses_nothing(box):
    answer = _piece(box, "src/x.py", first_line=2)
    assert answer.startswith("exit 1") and "src/x.py" in answer
    assert _write(box, "src/x.py", "created\n") == "ok"
    assert _write(box, "src/x.py", "blind\n") == \
        "refused: read src/x.py before overwriting it"


def test_a_range_read_licenses_an_overwrite_like_a_whole_read(box):
    (box.root / "ten.txt").write_text(TEN)
    _piece(box, "ten.txt", first_line=4, line_count=1)
    assert _write(box, "ten.txt", "replaced\n") == "ok"


@pytest.mark.parametrize("range_", [
    {"first_line": 0}, {"first_line": -3}, {"first_line": True},
    {"first_line": "x"}, {"first_line": 1.5}, {"line_count": 0},
    {"line_count": False}])
def test_a_range_that_is_not_a_whole_number_from_one_is_an_error(box, range_):
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", **range_).startswith("error: ")


def test_a_range_written_as_digits_is_read_as_its_number(box):
    """A model that writes the number as a string gets the piece, not a
    refusal that costs it a turn."""
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line="4", line_count="1") == (
        _lines(4, 4) + "[lines 4–4 of 10. Read on with first_line 5.]")


def test_a_range_still_refuses_an_absolute_or_escaping_path(box):
    assert _piece(box, "/etc/passwd", first_line=1).startswith("error")
    assert _piece(box, "a/../b", first_line=1).startswith("error")


# --- an answer cut by the cap -------------------------------------------------


def _numbered(count, width=40):
    return "".join(f"{n:06d} " + "x" * (width - 8) + "\n" for n in range(1, count + 1))


def _shown_lines(answer):
    body, _, note = answer.rpartition("[")
    return body, "[" + note


def test_without_a_range_a_file_under_the_cap_is_answered_as_it_is(box):
    (box.root / "ten.txt").write_text(TEN)
    assert execute(box, "read_file", {"path": "ten.txt"}, cap=12_000) == TEN
    assert execute(box, "read_file", {"path": "ten.txt"}) == TEN


def test_without_a_cap_a_long_file_is_answered_whole_as_before(box):
    text = _numbered(1000)                       # 40,000 characters
    (box.root / "long.txt").write_text(text)
    assert execute(box, "read_file", {"path": "long.txt"}) == text


@pytest.mark.parametrize("cap", [12_000, 3_000])
def test_a_long_file_cut_by_the_cap_names_its_lines_and_where_to_read_on(box, cap):
    text = _numbered(1000)                       # 1,000 lines of 40 characters
    (box.root / "long.txt").write_text(text)
    answer = execute(box, "read_file", {"path": "long.txt"}, cap=cap)
    assert len(answer) <= cap, "the loop's cap would cut the answer again"
    body, note = _shown_lines(answer)
    shown = body.count("\n")
    assert shown > 0 and body == _numbered(shown)
    assert note == f"[lines 1–{shown} of 1000. Read on with first_line {shown + 1}.]"

    # and the line it names is where the next piece starts
    following = execute(box, "read_file",
                        {"path": "long.txt", "first_line": shown + 1}, cap=cap)
    assert len(following) <= cap
    assert following.startswith(f"{shown + 1:06d} ")


def test_a_range_read_is_kept_under_the_cap_too(box):
    (box.root / "long.txt").write_text(_numbered(1000))
    answer = execute(box, "read_file",
                     {"path": "long.txt", "first_line": 101, "line_count": 900},
                     cap=3_000)
    assert len(answer) <= 3_000
    body, note = _shown_lines(answer)
    shown = body.count("\n")
    assert body.startswith("000101 ")
    assert note == (f"[lines 101–{100 + shown} of 1000."
                    f" Read on with first_line {101 + shown}.]")


def test_a_file_past_the_sandboxs_output_bound_is_counted_whole(box):
    """Over 64 KiB the Sandbox keeps only the start of `cat`; the number of
    lines is still the whole file's."""
    text = _numbered(5000)                       # 200,000 characters
    (box.root / "huge.txt").write_text(text)
    answer = execute(box, "read_file", {"path": "huge.txt"}, cap=12_000)
    body, note = _shown_lines(answer)
    shown = body.count("\n")
    assert note == f"[lines 1–{shown} of 5000. Read on with first_line {shown + 1}.]"
    late = execute(box, "read_file", {"path": "huge.txt", "first_line": 4999},
                   cap=12_000)
    assert late == _numbered(5000)[-80:] + "[lines 4999–5000 of 5000: the end of the file.]"


def test_a_single_line_longer_than_the_cap_is_cut_and_says_so(box):
    (box.root / "min.js").write_text("a" * 20_000 + "\nsecond\n")
    answer = execute(box, "read_file", {"path": "min.js"}, cap=12_000)
    assert len(answer) <= 12_000
    assert answer.startswith("a" * 1000)
    assert answer.endswith(
        "[line 1 is longer than 11800 characters and only its start is shown;"
        " the file has 2 lines. Read on with first_line 2.]")


# --- edit_file ----------------------------------------------------------------
#
# A Worker could only write a file whole. edit_file replaces one exact passage
# when it occurs exactly once; when it occurs never or more than once it
# changes nothing and says which. Its paths follow write_file's rules.

SOURCE = "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n"


def _edit(box, path, old_text, new_text):
    return execute(box, "edit_file",
                   {"path": path, "old_text": old_text, "new_text": new_text})


def _read_source(box, name="calc.py", text=SOURCE):
    (box.root / name).write_text(text)
    assert _read(box, name) == text


def test_the_edit_schema_takes_a_path_a_passage_and_its_replacement():
    schema = next(tool["function"] for tool in tools.TOOLS
                  if tool["function"]["name"] == "edit_file")
    assert schema["parameters"]["required"] == ["path", "old_text", "new_text"]
    for name in ("path", "old_text", "new_text"):
        assert schema["parameters"]["properties"][name]["type"] == "string"


def test_a_passage_that_occurs_once_is_replaced(box):
    _read_source(box)
    assert _edit(box, "calc.py", "def add(a, b):\n    return a - b",
                 "def add(a, b):\n    return a + b") == "ok"
    assert (box.root / "calc.py").read_text() == SOURCE.replace(
        "return a - b", "return a + b", 1)


def test_an_edit_leaves_every_other_byte_as_it_was(box):
    """Not UTF-8 around the passage, no newline at the end: untouched."""
    data = b"\xff\xfe header\r\nkeep = 1\r\nold = 2\r\n\x00tail"
    (box.root / "blob.dat").write_bytes(data)
    _read(box, "blob.dat")
    assert _edit(box, "blob.dat", "old = 2", "new = 3") == "ok"
    assert (box.root / "blob.dat").read_bytes() == data.replace(b"old = 2", b"new = 3")


def test_a_passage_that_never_occurs_changes_nothing_and_says_so(box):
    _read_source(box)
    answer = _edit(box, "calc.py", "return a * b", "return a + b")
    assert answer == "unchanged: the passage to replace does not occur in calc.py."
    assert (box.root / "calc.py").read_text() == SOURCE


def test_a_passage_that_occurs_twice_changes_nothing_and_says_so(box):
    _read_source(box)
    answer = _edit(box, "calc.py", "return a - b", "return a + b")
    assert answer == ("unchanged: the passage to replace occurs 2 times in calc.py;"
                      " give a longer passage that occurs exactly once.")
    assert (box.root / "calc.py").read_text() == SOURCE


def test_overlapping_occurrences_count_as_more_than_once(box):
    _read_source(box, "a.txt", "aaa\n")
    assert _edit(box, "a.txt", "aa", "b").startswith(
        "unchanged: the passage to replace occurs 2 times")
    assert (box.root / "a.txt").read_text() == "aaa\n"


@pytest.mark.parametrize("path", ["/etc/passwd", "/workspace/calc.py",
                                  "a/../../calc.py", "", "   "])
def test_a_path_outside_the_workspace_is_refused_as_write_file_refuses_it(box, path):
    _read_source(box)
    assert _edit(box, path, "a", "b") == \
        execute(box, "write_file", {"path": path, "content": "b"})
    assert _edit(box, path, "a", "b").startswith("error: ")
    assert (box.root / "calc.py").read_text() == SOURCE


def test_an_edit_to_a_file_this_attempt_has_not_read_is_refused(box, monkeypatch):
    """The read-before-overwrite rule is a rule for the path: it holds for
    an edit as it holds for a write."""
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))
    (box.root / "calc.py").write_text(SOURCE)
    assert _edit(box, "calc.py", "return a - b\n\n", "return a + b\n\n") == \
        "refused: read calc.py before editing it"
    assert (box.root / "calc.py").read_text() == SOURCE
    assert ("agent", "agent.edit_refused",
            {"path": "calc.py", "reason": "unread"}) in emitted


def test_an_edit_to_a_file_that_does_not_exist_says_to_create_it(box):
    answer = _edit(box, "src/new.py", "a", "b")
    assert answer == ("unchanged: src/new.py does not exist;"
                      " create a new file with write_file.")
    assert not (box.root / "src" / "new.py").exists()


def test_an_edit_through_a_symlink_or_of_a_directory_is_refused(box):
    _read_source(box)
    (box.root / "link.py").symlink_to("calc.py")
    _read(box, "link.py")
    assert _edit(box, "link.py", "def add", "def plus").startswith("error: ")
    (box.root / "pkg").mkdir()
    assert _edit(box, "pkg", "a", "b").startswith("error: ")
    assert (box.root / "calc.py").read_text() == SOURCE


@pytest.mark.parametrize("arguments", [
    {"path": "calc.py", "old_text": "", "new_text": "x"},
    {"path": "calc.py", "new_text": "x"},
    {"path": "calc.py", "old_text": "a"},
    {"path": "calc.py", "old_text": 3, "new_text": "x"},
    {"path": "calc.py", "old_text": "a", "new_text": None}])
def test_an_edit_without_a_passage_and_a_replacement_is_an_error(box, arguments):
    _read_source(box)
    assert execute(box, "edit_file", arguments).startswith("error: ")
    assert (box.root / "calc.py").read_text() == SOURCE


def test_an_edit_can_delete_a_passage(box):
    _read_source(box)
    assert _edit(box, "calc.py", "\n\ndef sub(a, b):\n    return a - b\n", "\n") == "ok"
    assert (box.root / "calc.py").read_text() == "def add(a, b):\n    return a - b\n\n"


def test_a_profile_may_name_exactly_the_tools_the_sandbox_implements():
    """``profiles.TOOLS`` is the vocabulary a profile is validated against:
    a tool the Sandbox implements and no profile may name is no tool, and a
    name a profile may carry that no tool answers to builds no schema."""
    from agentctl import profiles

    assert set(profiles.TOOLS) == {tool["function"]["name"] for tool in tools.TOOLS}
    assert "edit_file" in profiles.TOOLS


@pytest.mark.parametrize("tail,total,closing", [
    ("\nsecond\n", 2, "Read on with first_line 2.]"),
    ("\n", 1, "It is the last line.]"),
    ("", 1, "It is the last line.]")])
def test_a_first_line_past_the_sandboxs_output_bound_shows_its_start(
        box, tail, total, closing):
    """A minified bundle or a one-line JSON fixture: the Sandbox keeps only the
    first 64 KiB of `cat`, all of it inside the first line. The answer is the
    start of that line and the closing line that says so — never an empty
    range."""
    (box.root / "bundle.js").write_text("a" * 100_000 + tail)
    answer = execute(box, "read_file", {"path": "bundle.js"}, cap=12_000)
    assert len(answer) <= 12_000
    assert answer.startswith("a" * 11_000)
    closing_line = answer.rpartition("\n")[2]
    assert "only its start is shown" in closing_line, closing_line
    assert f"the file has {total} line" in closing_line, closing_line
    assert closing_line.endswith(closing), closing_line
    assert "lines 1–0" not in answer


@pytest.mark.parametrize("cap", [12_000, 3_000])
def test_a_long_line_on_a_range_read_states_no_length_it_does_not_know(box, cap):
    """The range arrives through a byte bound, so the code never sees the whole
    of a line longer than it: the closing line names the bound the answer
    keeps to, which is true, and not a length it measured on a cut line."""
    (box.root / "data.json").write_text("{}\n" + "b" * 100_000 + "\n{}\n")
    answer = execute(box, "read_file", {"path": "data.json", "first_line": 2},
                     cap=cap)
    budget = cap - tools.READ_NOTE_ROOM
    assert len(answer) <= cap
    assert answer == ("b" * budget + "\n"
                      f"[line 2 is longer than {budget} characters and only its"
                      " start is shown; the file has 3 lines. Read on with"
                      " first_line 3.]")
    assert str(4 * budget + 4) not in answer


def test_a_read_past_the_end_shows_no_content_and_licenses_no_overwrite(box):
    """A Worker that saw no content has read none: "past its end" is not a
    read of the file, so a blind overwrite after it is still refused."""
    (box.root / "ten.txt").write_text(TEN)
    assert _piece(box, "ten.txt", first_line=11).endswith("is past its end.")
    assert _write(box, "ten.txt", "blind\n") == \
        "refused: read ten.txt before overwriting it"
    assert (box.root / "ten.txt").read_text() == TEN


def test_a_file_of_one_line_is_said_to_have_one_line(box):
    (box.root / "one.txt").write_text("only\n")
    assert _piece(box, "one.txt", first_line=2) == (
        "one.txt has 1 line: line 2 is past its end.")
    (box.root / "wide.txt").write_text("c" * 20_000 + "\n")
    answer = execute(box, "read_file", {"path": "wide.txt"}, cap=12_000)
    assert answer.endswith("the file has 1 line. It is the last line.]"), answer[-120:]


# --- in a real Sandbox --------------------------------------------------------


@requires_docker
def test_a_range_read_and_an_edit_in_a_real_sandbox(tmp_path):
    """The doubles above run the tools' commands with a local ``sh``; here they
    run in a Sandbox of the Worker base image. ``edit_file`` reads its file with
    ``Sandbox.read_file``, a ``docker exec`` without ``-w``: a relative path
    lands in ``/workspace`` only because the container is created with that
    working directory, and this test is what holds the two together."""
    import uuid

    from agentctl.sandbox import BASE_IMAGE, Sandbox, ensure_base_image

    ensure_base_image()
    box = Sandbox.create(BASE_IMAGE, name=f"sbx-tools-{uuid.uuid4().hex[:10]}",
                         labels={"tomsquad.role": "worker"})
    try:
        text = "".join(f"{n:06d} " + "x" * 32 + "\n" for n in range(1, 2001))
        assert execute(box, "write_file", {"path": "src/x.py", "content": text}) == "ok"
        lines = text.splitlines(keepends=True)

        assert execute(box, "read_file",
                       {"path": "src/x.py", "first_line": 5, "line_count": 2},
                       cap=12_000) == (
            lines[4] + lines[5] + "[lines 5–6 of 2000. Read on with first_line 7.]")
        assert execute(box, "read_file", {"path": "src/x.py", "first_line": 2001},
                       cap=12_000) == "src/x.py has 2000 lines: line 2001 is past its end."
        whole = execute(box, "read_file", {"path": "src/x.py"}, cap=12_000)
        shown = whole.rpartition("[")[0].count("\n")
        assert whole.endswith(f"[lines 1–{shown} of 2000. Read on with"
                              f" first_line {shown + 1}.]")

        assert execute(box, "edit_file", {"path": "src/x.py", "old_text": "000007 ",
                                          "new_text": "SEVEN "}) == "ok"
        assert execute(box, "edit_file", {"path": "src/x.py", "old_text": "000007 ",
                                          "new_text": "SEVEN "}) == \
            "unchanged: the passage to replace does not occur in src/x.py."
        assert execute(box, "edit_file", {"path": "new.py", "old_text": "a",
                                          "new_text": "b"}) == \
            "unchanged: new.py does not exist; create a new file with write_file."

        dest = tmp_path / "out"
        box.copy_out(dest)
        assert (dest / "src" / "x.py").read_text() == text.replace("000007 ", "SEVEN ", 1)
        assert not (dest / "new.py").exists()
    finally:
        box.destroy()
