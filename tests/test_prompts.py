"""tests/test_prompts.py - the prompt checker's failure modes.

``scripts/check_prompts.py`` judges every file in ``prompts/`` against the tool
list and the briefing. Each case here builds a throwaway tree of its own (the
checker, one candidate prompt, a real briefing template and the real tool
list), so no case edits a shipped prompt; the one case that runs against the
repository itself is the one that proves the six shipped prompts pass.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

#: A prompt that states the contract and nothing else, so a case fails for the
#: one line it adds and not for anything else on the page.
CLEAN = """\
# Candidate

You are a coding Worker. Work from the workspace root with `read_file`,
`write_file`, `list_dir` and `run`.

Rules:
- Change only the paths listed under "You may change".
- If you cannot finish, write what you tried to `.tomsquad/note.md` and stop.
"""


def make_tree(tmp_path, text=CLEAN, name="candidate.md") -> Path:
    """The checker, one candidate prompt, one template and the real tool list.

    ``prompts/`` holds the candidate alone, so no case can pass or fail because
    of a prompt it did not write, and the tool list is the repository's own.
    """
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(REPO / "scripts" / "check_prompts.py", scripts / "check_prompts.py")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / name).write_text(text, encoding="utf-8")
    templates = tmp_path / "templates"
    templates.mkdir()
    shutil.copy2(REPO / "templates" / "worker-briefing.md",
                 templates / "worker-briefing.md")
    agentctl = tmp_path / "agentctl"
    (agentctl / "agent").mkdir(parents=True)
    (agentctl / "__init__.py").write_text("", encoding="utf-8")
    (agentctl / "agent" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(REPO / "agentctl" / "agent" / "tools.py",
                 agentctl / "agent" / "tools.py")
    shutil.copy2(REPO / "agentctl" / "debuglog.py", agentctl / "debuglog.py")
    # The docs Task's briefing is not a template file: it is
    # DOCS_BRIEFING in agentctl/carry.py, and its section names are real ones.
    shutil.copy2(REPO / "agentctl" / "carry.py", agentctl / "carry.py")
    return tmp_path


def run_checker(tree) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(tree / "scripts" / "check_prompts.py")],
        capture_output=True, text=True, encoding="utf-8", errors="replace")


def candidate(tmp_path, line: str) -> subprocess.CompletedProcess:
    """The clean prompt plus one line, run in a throwaway tree of its own."""
    return run_checker(make_tree(tmp_path, text=CLEAN + line))


# --- the shipped prompts, judged by the shipped checker -----------------------


#: The first line every shipped prompt opens with. A prompt the panel restored
#: for a human-approved project-scoped profile carries no such line, because
#: nothing in this repository wrote it.
SHIPPED_MARKER = "<!-- audience:"


def test_the_six_shipped_prompts_pass():
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_prompts.py")],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(REPO))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "prompts: OK" in result.stdout
    # The six Worker prompts, plus prompts/planner.md — the Planner's own,
    # checked by its own gate rather than this one. Custom prompts
    # for the human-approved project-scoped profiles live in the same directory
    # and pass the checker too, but they are not shipped files, so the count is
    # the marker's own set.
    shipped = [path for path in (REPO / "prompts").glob("*.md")
               if path.read_text(encoding="utf-8").startswith(SHIPPED_MARKER)]
    # the holdout Worker's and the cross-check's joined them, then the Model Worker's
    assert len(shipped) == 10


def test_the_clean_candidate_passes(tmp_path):
    result = candidate(tmp_path, "")
    assert result.returncode == 0, result.stdout + result.stderr


# --- a tool the tool list does not define -------------------------------------


def test_a_prompt_naming_bash_fails(tmp_path):
    result = candidate(tmp_path, "Run it with `bash` if you must.\n")
    assert result.returncode == 1, result.stdout
    assert "bash" in result.stdout


def test_a_prompt_naming_the_read_tool_fails(tmp_path):
    result = candidate(tmp_path, "Use the read tool to inspect a file.\n")
    assert result.returncode == 1, result.stdout
    assert "the read tool" in result.stdout


def test_a_prompt_naming_the_write_tool_fails(tmp_path):
    result = candidate(tmp_path, "Use the write tool to change a file.\n")
    assert result.returncode == 1, result.stdout
    assert "the write tool" in result.stdout


def test_a_prompt_naming_an_unknown_tool_fails(tmp_path):
    result = candidate(tmp_path, "Use `patch_file` to change a file.\n")
    assert result.returncode == 1, result.stdout
    assert "patch_file" in result.stdout


# --- the exchange directory ---------------------------------------------------


def test_a_prompt_naming_note_md_fails(tmp_path):
    result = candidate(tmp_path, "If you cannot finish, write NOTE.md and stop.\n")
    assert result.returncode == 1, result.stdout
    assert "NOTE.md" in result.stdout


def test_a_prompt_naming_the_note_path_passes(tmp_path):
    result = candidate(tmp_path, "If you cannot finish, write .tomsquad/note.md.\n")
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_prompt_naming_another_exchange_path_fails(tmp_path):
    result = candidate(tmp_path, "Write your answer to .tomsquad/report.md.\n")
    assert result.returncode == 1, result.stdout
    assert ".tomsquad/report.md" in result.stdout


# --- a briefing section name --------------------------------------------------


def test_a_prompt_quoting_a_retired_section_name_fails(tmp_path):
    result = candidate(tmp_path, 'Edit only the files under "You may edit".\n')
    assert result.returncode == 1, result.stdout
    assert "You may edit" in result.stdout
    assert "You may change" in result.stdout


def test_a_prompt_quoting_the_real_section_name_passes(tmp_path):
    result = candidate(tmp_path, 'Edit only the paths under "You may change".\n')
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_quoted_name_inside_a_code_span_is_still_checked(tmp_path):
    result = candidate(tmp_path, 'The section `"You may edit"` does not exist.\n')
    assert result.returncode == 1, result.stdout
    assert "You may edit" in result.stdout


def test_a_curly_quoted_section_name_is_checked_too(tmp_path):
    curly = "\u201cYou may edit\u201d"
    result = candidate(tmp_path, f"Edit only the files under {curly}.\n")
    assert result.returncode == 1, result.stdout
    assert "You may edit" in result.stdout


def test_a_name_the_docs_briefing_really_has_passes(tmp_path):
    """The docs Task is briefed from ``DOCS_BRIEFING`` in ``agentctl/carry.py``,
    not from a template file, so its section names are real ones too."""
    result = candidate(tmp_path, 'Describe the unit under "Unit" and its globs under "Covers".\n')
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_checker_judges_against_the_repositorys_own_tool_list():
    """The names it judges against come from ``TOOLS``, not from a copy."""
    spec = importlib.util.spec_from_file_location(
        "check_prompts_under_test", REPO / "scripts" / "check_prompts.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    from agentctl.agent.tools import TOOLS

    assert module.TOOL_NAMES == tuple(tool["function"]["name"] for tool in TOOLS)
