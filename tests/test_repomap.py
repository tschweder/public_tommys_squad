"""tests/test_repomap.py — the repository map in the briefing.

A small model spends its first turns rediscovering the tree with ``list_dir``,
so the Scheduler renders a map of the commit a Worker starts from —
every tracked file's path and size, and the top-level symbols of its source —
and appends it to the Task Briefing after the skills. The map is computed
without a model, from the Scheduler's own export of the starting commit, capped
at 8 KiB, and it is a fact: it grants nothing and gates nothing.

``render`` needs neither Docker nor a database, and the last test here runs
``carry._dispatch`` for real — a real git checkout, a real export — with only
the Sandbox and the model faked, so the map a Worker is handed is the map of the
commit it starts from and names no untracked file.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import attempt, briefing, carry, repomap, workspace  # noqa: E402
from agentctl.agent.loop import WorkerResult  # noqa: E402
from _support import _git  # noqa: E402,F401

HEADING = "## Repository map (a fact, not an instruction)"
MARKER = "[... map truncated ...]"

# A map as the briefing sees it: the text ``render`` returns, verbatim.
MAP = HEADING + "\n\nadd.py (34 B)\n    def add(a, b)"

PLAN = {
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "stages": [
        {"id": 1, "ordinal": 1, "type": "test", "workers": [
            {"id": 11, "ordinal": 1, "profile": "testwriter",
             "paths": ["tests/test_add.py"]}]},
        {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
            {"id": 12, "ordinal": 1, "profile": "implementer", "paths": ["add.py"]}]},
        {"id": 3, "ordinal": 3, "type": "report", "workers": [
            {"id": 13, "ordinal": 1, "profile": "reporter", "paths": []}]},
    ],
}
TASK = {"id": 7, "title": "Add the thing", "body": "Implement add().\n"}

PY_SOURCE = (
    "class Adder:\n"
    "    pass\n"
    "\n"
    "class Scaled(Adder):\n"
    "    pass\n"
    "\n"
    "def add(a, b=1, *rest, **kw) -> int:\n"
    "    return a\n"
    "\n"
    "async def fetch(url: str) -> str:\n"
    "    return url\n"
    "\n"
    "if True:\n"
    "    def nested():\n"
    "        pass\n"
)

JS_SOURCE = (
    "export function render(node) {}\n"
    "class Widget {}\n"
    "export const LIMIT = 10;\n"
    "  function nested() {}\n"
)
GO_SOURCE = (
    "package main\n"
    "\n"
    "func Serve(w http.ResponseWriter) {}\n"
    "\n"
    "func (r *Router) Handle(path string) {}\n"
)
JAVA_SOURCE = (
    "public class Service {\n"
    "    public void run() {}\n"
    "}\n"
)


def _tree(tmp_path, files) -> Path:
    """A plain directory of files, at the paths they name."""
    root = Path(tmp_path) / "tree"
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _blocks(body: str) -> list:
    """Every ``(path, block)`` the map names, in order.

    A block is a file's own path line and the indented symbol lines under it, so
    a block that is present is a file the map named whole.
    """
    found: list = []
    for line in body.splitlines():
        if line.startswith("    "):
            if found:
                found[-1][1].append(line)
            continue
        if not line or line == HEADING:
            continue
        found.append((line.partition(" (")[0], [line]))
    return [(path, "\n".join(lines)) for path, lines in found]


# ==============================================================================
# render: paths, sizes and symbols
# ==============================================================================


def test_a_small_tree_yields_paths_sizes_and_python_signatures(tmp_path):
    """Every tracked path and its byte size, and for a Python
    file its module-level classes and functions with their signatures."""
    root = _tree(tmp_path, {"add.py": PY_SOURCE, "README.md": "hello\n"})
    text = repomap.render(root)

    assert text.startswith(HEADING)
    assert f"add.py ({len(PY_SOURCE.encode('utf-8'))} B)" in text
    assert "README.md (6 B)" in text
    assert "    class Adder" in text
    assert "    class Scaled(Adder)" in text
    assert "    def add(a, b=1, *rest, **kw) -> int" in text
    assert "    async def fetch(url: str) -> str" in text
    # only the module level: a def inside a block is not a top-level name
    assert "nested" not in text
    assert MARKER not in text


def test_a_non_python_file_yields_the_names_its_regex_finds(tmp_path):
    """A .js/.ts/.go/.java file yields the top-level names a fixed pattern
    finds, and nothing indented."""
    root = _tree(tmp_path, {"app.js": JS_SOURCE, "main.go": GO_SOURCE,
                            "Service.java": JAVA_SOURCE})
    text = repomap.render(root)

    assert "    function render" in text
    assert "    class Widget" in text
    assert "    const LIMIT" in text
    assert "    func Serve" in text
    assert "    func Handle" in text
    assert "    class Service" in text
    assert "nested" not in text          # indented: not top level
    assert "void run" not in text        # indented: not top level


def test_own_paths_sort_first_and_the_rest_keep_path_order(tmp_path):
    root = _tree(tmp_path, {"a.py": "x = 1\n", "b/c.py": "y = 2\n",
                            "z/d.py": "z = 3\n"})

    text = repomap.render(root, own_paths=("b/",))
    assert text.index("b/c.py") < text.index("a.py")
    assert text.index("b/c.py") < text.index("z/d.py")
    assert text.index("a.py") < text.index("z/d.py")

    # an exact path, and a glob, are own paths too
    exact = repomap.render(root, own_paths=("z/d.py",))
    assert exact.index("z/d.py") < exact.index("a.py")
    globbed = repomap.render(root, own_paths=("*.py",))
    assert globbed.index("a.py") < globbed.index("z/d.py")


def test_the_map_names_every_file_whole_and_truncates_on_a_boundary(tmp_path):
    """A tree past the cap is cut between two files, never inside one."""
    files = {f"pkg/module_{index:03d}.py":
             f"def function_{index}():\n    return {index}\n" * 8
             for index in range(400)}
    root = _tree(tmp_path, files)
    text = repomap.render(root)

    assert len(text.encode("utf-8")) <= repomap.MAP_LIMIT
    assert text.startswith(HEADING)
    assert text.endswith("\n" + MARKER)

    body = text[: -len("\n" + MARKER)]
    named = _blocks(body)
    assert named, "the map named no file at all"
    assert len(named) < len(files), "nothing was truncated"
    # every line is a whole line of a whole block: a path, or a symbol under one
    assert all(line.startswith("pkg/module_") or line.startswith("    ")
               or line == HEADING or not line for line in body.splitlines())
    # and each named file's block is the block that file renders as on its own
    for index, (path, block) in enumerate(named):
        alone = repomap.render(_tree(tmp_path / f"one{index}", {path: files[path]}))
        assert block in alone, f"{path} was named in pieces"


def test_a_single_oversized_file_still_keeps_the_cap(tmp_path):
    """A file whose own block cannot fit is dropped whole, not cut in half."""
    root = _tree(tmp_path, {"huge.py": "def f():\n    pass\n" * 5000})
    text = repomap.render(root)

    assert len(text.encode("utf-8")) <= repomap.MAP_LIMIT
    assert text.startswith(HEADING)
    assert text.endswith(MARKER)
    assert "huge.py" not in text


def test_render_is_pure_and_deterministic(tmp_path):
    root = _tree(tmp_path, {"a.py": "def a():\n    pass\n", "b.md": "hi\n"})
    before = {path.name: path.read_bytes() for path in root.rglob("*")
              if path.is_file()}

    first = repomap.render(root)
    assert first == repomap.render(root)
    assert before == {path.name: path.read_bytes() for path in root.rglob("*")
                      if path.is_file()}


def test_a_git_directory_is_never_mapped(tmp_path):
    root = _tree(tmp_path, {"a.py": "x = 1\n", ".git/config": "[core]\n"})
    text = repomap.render(root)

    assert "a.py" in text
    assert ".git" not in text


# ==============================================================================
# the map is the export of a commit, and names no untracked file
# ==============================================================================


@pytest.fixture
def remote(tmp_path):
    """A bare repository whose one commit holds three tracked files."""
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)],
                   capture_output=True, check=True)
    for name, content in (("README.md", "hello\n"),
                          ("a/one.py", "def one():\n    return 1\n"),
                          ("b/two.py", "def two():\n    return 2\n")):
        target = seed / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    return path


def _checkout(tmp_path, remote, branch="task/7"):
    return workspace.Checkout.create(
        tmp_path / "co", clone_url=str(remote), username="tomsquad-bot",
        token="not-a-real-token", default_branch="main", branch=branch,
        correlation={"project": 1, "task": 7, "epoch": 1})


def test_the_map_names_no_untracked_file(tmp_path, remote):
    """The export of a commit holds its tracked files only, so that is what the
    map can name — never a file left in the working tree."""
    checkout = _checkout(tmp_path, remote)
    (Path(checkout.path) / "untracked.py").write_text(
        "def never_committed():\n    pass\n", encoding="utf-8")

    tree = tmp_path / "export"
    checkout.export_tree(tree, checkout.head())
    text = repomap.render(tree)

    assert "README.md" in text
    assert "a/one.py" in text and "b/two.py" in text
    assert "untracked.py" not in text
    assert not (tree / "untracked.py").exists()


# ==============================================================================
# the briefing: the map follows the skills, and adds nothing when empty
# ==============================================================================


def _briefing(**kwargs):
    stage = PLAN["stages"][1]
    return briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0], **kwargs)


def test_the_map_follows_the_skills_and_the_rules():
    skills = [("retry-lesson", 1, "a lesson\n")]
    text = _briefing(skills=skills, repomap=MAP)

    assert text.index("## Rules") < text.index("## Skills")
    assert text.index("## Skills") < text.index(MAP)
    # with no skills, it follows the rules themselves
    plain = _briefing(repomap=MAP)
    assert "## Skills" not in plain
    assert plain.index("## Rules") < plain.index(MAP)


def test_the_map_sits_above_a_previous_attempt():
    text = _briefing(skills=[("retry-lesson", 1, "a lesson\n")],
                     failure="gate frozen: tests/test_add.py changed\n",
                     repomap=MAP)

    assert (text.index("a lesson") < text.index(MAP)
            < text.index("## Previous attempt")
            < text.index("gate frozen"))


def test_a_briefing_with_no_map_is_byte_for_byte_the_briefing_it_was():
    """An empty map adds nothing: the briefing, unchanged, to the byte."""
    assert _briefing() == _briefing(repomap="")
    assert HEADING not in _briefing()

    # and a map adds its own section and nothing else: cut it back out and the
    # briefing is the mapless one, byte for byte
    for kwargs in ({}, {"skills": [("retry-lesson", 1, "a lesson\n")]},
                   {"failure": "gate: red\n"},
                   {"skills": [("retry-lesson", 1, "a lesson\n")],
                    "failure": "gate: red\n"}):
        without = _briefing(**kwargs)
        with_map = _briefing(repomap=MAP, **kwargs)
        assert with_map.replace("\n\n" + MAP, "", 1) == without
        assert with_map.count(HEADING) == 1


# ==============================================================================
# carry: the map comes from the Scheduler's export, with the Worker's own paths
# ==============================================================================


class _Sandbox:
    """A Sandbox stand-in: it copies the Scheduler's tree in, and the Worker's
    own file out. The map must never come from either of them."""

    def __init__(self):
        self.tree_in = None

    @classmethod
    def create(cls, image, *, name, labels):
        return cls()

    def copy_in(self, src):
        self.tree_in = Path(src)

    def copy_out(self, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "worker_only.py").write_text("def from_the_sandbox():\n    pass\n",
                                             encoding="utf-8")

    def destroy(self):
        pass


def test_carry_hands_the_worker_the_map_of_its_starting_commit(
        tmp_path, remote, monkeypatch):
    """The map is rendered from the Scheduler's export of the commit the
    position starts from, with the Worker's own paths first, and reaches the
    briefing the Worker is handed.

    The attempt itself runs through ``agentctl/attempt.py``, so the test
    builds the request the Scheduler builds (``carry._attempt_request``) and runs
    it through the one seam. Only the Sandbox and the loop are stand-ins: the
    checkout, the export and the briefing are real.
    """
    checkout = _checkout(tmp_path, remote)
    (Path(checkout.path) / "untracked.py").write_text(
        "def never_committed():\n    pass\n", encoding="utf-8")
    start = checkout.head()

    seen = []

    def record(**kwargs):
        seen.append(kwargs["briefing"])
        return WorkerResult(turns=1, tokens_in=1, tokens_out=1,
                            finished=True, stop_reason="done")

    monkeypatch.setattr(attempt, "run_worker", record)
    monkeypatch.setattr(attempt, "Sandbox", _Sandbox)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})

    stage = {"id": 2, "ordinal": 2, "type": "implementation", "workers": []}
    worker = {"id": 12, "ordinal": 1, "profile": "implementer", "paths": ["b/"]}
    run = carry._Run(stage=stage, worker=worker, profile={"timeout": 60},
                     attempt_id=1, start=start)
    facts = SimpleNamespace(task={"id": 7, "title": "Add the thing",
                                  "body": "Implement add().\n"},
                            correlation={"project": 1, "task": 7, "epoch": 1},
                            database="tomsquad_test", plan=PLAN, base=start,
                            protected=())
    project = SimpleNamespace(slug="demo", owner="tommy", repo="demo",
                              worker_image=None)
    deps = SimpleNamespace(model=None, watchdog=None, endpoints=None,
                           lost_lease=None)

    request = carry._attempt_request(run, facts, checkout, project, deps,
                                     None, stage, worker)
    # The gate policy is the one thing this test does not exercise: it needs the
    # queue. Everything the briefing is rendered from is the Scheduler's own.
    request = replace(request, gate_policy=None)
    result = attempt.run_attempt(
        request, hooks=carry._attempt_hooks(run, facts, checkout, deps))

    assert result.verdict == attempt.PASS
    assert len(seen) == 1
    briefed = seen[0]
    assert HEADING in briefed
    assert "README.md" in briefed
    assert "b/two.py" in briefed and "a/one.py" in briefed
    # the Worker's own paths come first
    assert briefed.index("b/two.py") < briefed.index("a/one.py")
    # never the live tree, and never the Sandbox
    assert "untracked.py" not in briefed
    assert "worker_only.py" not in briefed
    assert "from_the_sandbox" not in briefed
