"""tests/test_affected.py — the default gate's scope.

``scripts/affected.py`` picks the test files a change can break;
``scripts/run_checks.py`` (the card scope) runs every non-Docker test plus the Docker
tier of those files. Selecting too much only costs time; selecting too
little lets a change go green on a broken tree, so the rules checked here are
the ones that keep the selection wide enough.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import affected  # noqa: E402
import run_checks  # noqa: E402


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def tree(tmp_path):
    return _tree(tmp_path, {
        "agentctl/__init__.py": "",
        "agentctl/queue.py": "",
        "agentctl/sandbox.py": "",
        "agentctl/carry.py": "from agentctl import sandbox\n",
        "agentctl/builder.py": "def run():\n    from . import carry\n",
        "agentctl/agent/__init__.py": "",
        "agentctl/agent/loop.py": "from ..queue import claim\n",
        "planner_panel/__init__.py": "",
        "planner_panel/server.py": "import agentctl.queue\n",
        "prompts/testwriter.md": "",
        "tests/test_builder.py": "from agentctl import builder\n",
        "tests/test_carry.py": "import agentctl.carry as carry\n",
        "tests/test_loop.py": "from agentctl.agent.loop import run_worker\n",
        "tests/test_panel.py": "from planner_panel import server\n",
        "tests/test_prompts.py": "PROMPT = REPO / 'prompts' / 'testwriter.md'\n",
        "tests/e2e/test_tracer.py": "",
    })


def test_a_changed_test_file_selects_itself(tree):
    assert affected.select(["tests/test_panel.py"], tree) == ["tests/test_panel.py"]


def test_a_module_selects_every_test_that_reaches_it_through_imports(tree):
    # sandbox <- carry <- builder (a lazy, relative import inside a function)
    assert affected.select(["agentctl/sandbox.py"], tree) == [
        "tests/test_builder.py", "tests/test_carry.py"]


def test_relative_imports_resolve_to_the_package_module(tree):
    assert affected.select(["agentctl/queue.py"], tree) == [
        "tests/test_loop.py", "tests/test_panel.py"]


def test_a_package_init_reaches_the_importers_of_its_submodules(tree):
    assert affected.select(["agentctl/agent/__init__.py"], tree) == ["tests/test_loop.py"]


def test_a_data_file_selects_the_tests_that_name_it(tree):
    assert affected.select(["prompts/testwriter.md"], tree) == ["tests/test_prompts.py"]


def test_windows_separators_are_accepted(tree):
    assert affected.select(["tests\\test_panel.py"], tree) == ["tests/test_panel.py"]


@pytest.mark.parametrize("path", [
    "tests/conftest.py", "tests/_support.py", "scripts/run_checks.py",
    "docker/worker/Dockerfile.base", "docker-compose.yml",
    "agentctl/migrations/0001_init.sql", "agentctl/db.py",
])
def test_a_harness_change_means_everything(tree, path):
    assert affected.select([path], tree) is None


def test_an_unrelated_document_selects_nothing(tree):
    assert affected.select(["docs/notes/an-unrelated-note.md"], tree) == []


def test_the_real_tree_maps_the_sandbox_to_the_docker_tests():
    selected = affected.select(["agentctl/sandbox.py"])
    assert "tests/test_sandbox.py" in selected
    assert "tests/test_carry.py" in selected


# --- run_checks ----------------------------------------------------------------


def test_the_full_gate_is_the_whole_suite_then_every_checker(monkeypatch):
    # The live switches are the caller's; this test pins them off so it
    # reads the same under any gate.
    monkeypatch.setenv("CHECK_WORKERS", "0")
    for switch in run_checks.LIVE_SWITCHES:
        monkeypatch.delenv(switch, raising=False)
    steps = run_checks.steps(["--full"])
    assert steps[0] == [sys.executable, "-m", "pytest", "-q", "tests", "-m", "not (stack or e2e)"]
    # The browser pass is **out** of `--full` and its place in the
    # order is unchanged. It shares the running stack with the live tiers, so when it
    # does run it still follows them and still precedes the checkers — but it
    # runs only when a human asks, with `--browser`, because the pre-merge gate
    # is the one command run before every merge and the pass takes minutes.
    # A step, never a service: `docker compose up -d` must not start Chromium,
    # and the browser service's own profile already proves that.
    checkers = [s for s in steps
                if len(s) > 1 and s[1].startswith(str(REPO / "scripts"))]
    assert run_checks.browser_step() not in steps
    assert [Path(s[1]).name for s in checkers] == sorted(
        p.name for p in (REPO / "scripts").glob("check_*.py"))


def test_the_browser_pass_still_keeps_its_place_when_a_human_asks_for_it(monkeypatch):
    """Out of `--full` is not out of the order: given `--browser`, the pass runs
    after the live tiers and before the checkers, which is its place
    because it shares the running stack, and what it produces is
    what a reader looks at after the rest."""
    monkeypatch.setenv("CHECK_WORKERS", "0")
    for switch in run_checks.LIVE_SWITCHES:
        monkeypatch.delenv(switch, raising=False)
    steps = run_checks.steps(["--full", "--browser"])

    checkers = [s for s in steps
                if len(s) > 1 and s[1].startswith(str(REPO / "scripts"))]
    assert run_checks.browser_step() in steps
    assert steps.index(run_checks.browser_step()) < steps.index(checkers[0])
    assert steps.index(run_checks.browser_step()) == len(steps) - len(checkers) - 1


def test_the_default_gate_runs_the_fast_tier_then_the_affected_docker_tests(monkeypatch):
    monkeypatch.setenv("CHECK_WORKERS", "0")
    monkeypatch.setattr(affected, "changed_files", lambda base: ("HEAD", ["agentctl/sandbox.py"]))
    steps = run_checks.steps([])
    assert steps[0][-3:] == ["tests", "-m", run_checks.FAST_TIER]
    assert steps[1][-2:] == ["-m", "docker"]
    assert "tests/test_sandbox.py" in steps[1]


def test_the_card_gate_falls_back_to_full_on_a_harness_change(monkeypatch):
    monkeypatch.setenv("CHECK_WORKERS", "0")
    monkeypatch.setattr(affected, "changed_files", lambda base: ("HEAD", ["tests/conftest.py"]))
    assert run_checks.steps([]) == run_checks.full_steps()


def test_the_card_gate_falls_back_to_full_without_git(monkeypatch):
    def broken(base):
        raise RuntimeError("not a git repository")
    monkeypatch.setenv("CHECK_WORKERS", "0")
    monkeypatch.setattr(affected, "changed_files", broken)
    assert run_checks.steps([]) == run_checks.full_steps()


def test_workers_are_used_when_xdist_is_installed(monkeypatch):
    monkeypatch.setenv("CHECK_WORKERS", "4")
    monkeypatch.setattr(run_checks.importlib.util, "find_spec", lambda name: object())
    assert run_checks.full_steps()[0][4:6] == ["-n", "4"]


def test_changed_files_reads_uncommitted_work_then_the_last_commit(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "root")
    (tmp_path / "a.py").write_text("x = 1\n")
    git("add", "a.py")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "one")
    monkeypatch.setattr(affected, "ROOT", tmp_path)
    assert affected.changed_files(None) == ("HEAD~1", ["a.py"])
    (tmp_path / "b.md").write_text("new\n")
    assert affected.changed_files(None) == ("HEAD", ["b.md"])


def test_the_live_tiers_run_serially_after_the_parallel_steps(monkeypatch):
    # The stack and e2e tiers share the running stack with every other test,
    # so they never run beside them.
    monkeypatch.setenv("CHECK_WORKERS", "4")
    monkeypatch.setattr(run_checks.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(affected, "changed_files", lambda base: ("HEAD", ["agentctl/sandbox.py"]))
    for switch in run_checks.LIVE_SWITCHES:
        monkeypatch.delenv(switch, raising=False)
    for plan in (run_checks.steps([]), run_checks.steps(["--full"])):
        assert not any("stack or e2e" == step[-1] for step in plan)
        assert all("-n" in step for step in plan if "pytest" in step)
    monkeypatch.setenv("TOMSQUAD_E2E", "1")
    for plan in (run_checks.steps([]), run_checks.steps(["--full"])):
        pytest_steps = [step for step in plan if "pytest" in step]
        live = pytest_steps[-1]
        assert live[-2:] == ["-m", "stack or e2e"] and "-n" not in live
        assert all(step[-1] != "stack or e2e" for step in pytest_steps[:-1])
        assert all("stack or e2e" in step[-1] and "not" in step[-1]
                   for step in pytest_steps[:-1] if step[-2] == "-m" and step[-1] != "docker")


def test_a_crlf_checkout_is_not_a_change(tmp_path, monkeypatch):
    # A Windows working tree holds CRLF where the repository holds LF; that
    # alone must not count as a change, or every change would run in full.
    def git(*args):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                       cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "a.py").write_bytes(b"x = 1\ny = 2\n")
    (tmp_path / "b.py").write_bytes(b"z = 3\n")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    (tmp_path / "a.py").write_bytes(b"x = 1\r\ny = 2\r\n")
    (tmp_path / "b.py").write_bytes(b"z = 4\r\n")
    monkeypatch.setattr(affected, "ROOT", tmp_path)
    assert affected.changed_files(None) == ("HEAD", ["b.py"])
