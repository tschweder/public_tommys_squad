"""tests/test_no_old_engine.py — one engine, and no committed
endpoint or model id.

The label-based engine — its scheduler, runner, harnesses, status file,
legacy Forgejo client and every legacy function kept beside its replacement —
is deleted, not shimmed, renamed or commented out. What survives must
not import a deleted module, nothing may read a Forgejo
issue to decide anything, and no committed file outside a shrinking
legacy list may name an endpoint or a model id.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

REPO = Path(__file__).resolve().parent.parent


# --- what is deleted ------------------------------------------------------------

DELETED = [
    "agentctl/scheduler.py",
    "agentctl/runner.py",
    "agentctl/status_file.py",
    "agentctl/harnesses",
    "config/forgejo.yaml",
    "scripts/sandbox_bootstrap.py",
    "planner_panel/config.example.json",
    "templates/briefing.md",
    "templates/failure-report.md",
    "templates/success-report.md",
    "templates/success-report-worker.md",
    # the tests that only exercised them
    "tests/test_blocking_relations.py",
    "tests/test_dry_run.py",
    "tests/test_status_file.py",
    "tests/test_openai_harness.py",
    "tests/test_worker_config.py",
    "tests/test_workers.py",
    "tests/test_sandbox_seed.py",
    "tests/test_stages.py",
]

# What survives. `stages.parse_stages` is deleted but validate_plan is kept
# (covered by tests/test_board_mcp.py), and so are the templates.
KEPT = [
    "agentctl/status.py",
    "agentctl/stages.py",
    "agentctl/forgejo.py",
    "agentctl/briefing.py",
    "agentctl/reports.py",
    "templates/worker-briefing.md",
    "templates/report-failure.md",
    "templates/report-success.md",
]

# The deleted modules, and the bare names a relative import uses for them.
DELETED_MODULES = ("agentctl.scheduler", "agentctl.runner",
                   "agentctl.status_file", "agentctl.harnesses")
DELETED_MODULE_NAMES = frozenset({"scheduler", "runner", "status_file", "harnesses"})
DELETED_NAMES = frozenset({"parse_stages", "status_file", "harnesses"})

SCAN_ROOTS = ("agentctl", "planner_panel", "scripts")


def test_no_deleted_path_exists():
    for path in DELETED:
        assert not (REPO / path).exists(), f"{path} must be deleted, not kept or shimmed"


def test_the_kept_paths_exist():
    for path in KEPT:
        assert (REPO / path).exists(), f"{path} is part of what survives"


def test_stages_keeps_validate_plan_and_loses_parse_stages():
    """Only the fenced-YAML parser is removed; the Task plan stays."""
    from agentctl import stages

    assert callable(stages.validate_plan)
    assert not hasattr(stages, "parse_stages")


def _module_files():
    for area in SCAN_ROOTS:
        base = REPO / area
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            yield path


def _references(path: Path):
    """(module names imported, identifiers named) — comments and strings are not facts."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
            for alias in node.names:
                names.add(alias.name)
                if node.level and node.module is None:
                    modules.add(alias.name)  # `from . import scheduler`
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return modules, names


def _is_deleted_module(module: str) -> bool:
    if module in DELETED_MODULES or module.startswith(tuple(m + "." for m in DELETED_MODULES)):
        return True
    last = module.rsplit(".", 1)[-1]
    if last in DELETED_MODULE_NAMES and module.rsplit(".", 1)[0] in ("", "agentctl"):
        return True
    return False


def test_nothing_that_survives_imports_a_deleted_module():
    offenders = []
    for path in _module_files():
        modules, names = _references(path)
        for module in sorted(modules):
            if _is_deleted_module(module):
                offenders.append(f"{path.relative_to(REPO).as_posix()} imports {module}")
        for name in sorted(names & DELETED_NAMES):
            offenders.append(f"{path.relative_to(REPO).as_posix()} names {name}")
    assert offenders == []


def test_the_legacy_client_lives_on_in_exactly_one_class_with_no_merge():
    """The forge client the builder holds has no merge method, ever."""
    tree = ast.parse((REPO / "agentctl" / "forgejo.py").read_text(encoding="utf-8"))
    classes = [node for node in tree.body
               if isinstance(node, ast.ClassDef) and "Forgejo" in node.name]
    assert [node.name for node in classes] == ["ForgejoClient"]

    attributes = {node.name for node in ast.walk(classes[0])
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for node in classes[0].body:
        if isinstance(node, ast.Assign):
            attributes |= {target.id for target in node.targets
                           if isinstance(target, ast.Name)}
    assert [name for name in attributes if "merge" in name.lower()] == []


def test_the_legacy_module_helpers_are_gone():
    """parse_config/load_token/connect served config/forgejo.yaml, now deleted."""
    tree = ast.parse((REPO / "agentctl" / "forgejo.py").read_text(encoding="utf-8"))
    top_level = {node.name for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert top_level & {"parse_config", "load_token", "connect"} == set()


# --- the endpoint and model-id scan ---------------------------------------------

# The human's documents and the tests state these rules and quote the patterns;
# config/prices.yaml's keys are the models it prices, one
# exception, and the provider catalog's public addresses are another. A
# document that quotes a value in order to forbid it is not a violation: a rule's own
# text is not configuration, which is why the documents that state a rule
# are not scanned. The exclusion list is the rule, not a hint.
SCAN_EXCLUDED_PREFIXES = ("tests/", "docs/")
SCAN_EXCLUDED_FILES = frozenset({
    "AGENTS.md", "CONTEXT.md", "README.md",
    "config/prices.yaml",
})

ALLOWED_IPS = frozenset({"127.0.0.1", "0.0.0.0"})
FORBIDDEN_NAMES = ("MODEL_BASE_URL", "WORKER_OPENAI_BASE_URL")
_IPV4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
_MODEL_ID = re.compile(r"(?i)\b(qwen\d[\w.:-]*|llama\d[\w.:-]*|gpt-\d[\w.-]*)\b")

# Every path that still matches, mapped to the reason it is still here.
# A path that is gone, or no longer matches, fails the test: the list only
# shrinks. Do not add to it — fix or delete the file instead. It is empty,
# and so is the set of reasons it accepts: the list is closed.
LEGACY: dict[str, str] = {}
LEGACY_REASONS: frozenset[str] = frozenset()


def _hits_in_text(text: str) -> list[str]:
    hits = [match.group(0) for match in _IPV4.finditer(text)
            if match.group(0) not in ALLOWED_IPS]
    hits += [name for name in FORBIDDEN_NAMES if name in text]
    hits += [match.group(0) for match in _MODEL_ID.finditer(text)]
    return hits


def _committed_paths() -> list[str]:
    """The committed files, per ``git ls-files``, that still exist on disk."""
    proc = subprocess.run(["git", "-c", "safe.directory=*", "ls-files", "-z"],
                          cwd=REPO, capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return [path for path in proc.stdout.decode("utf-8").split("\0")
            if path and (REPO / path).is_file()]


def _is_scanned(path: str) -> bool:
    return (path not in SCAN_EXCLUDED_FILES
            and not path.startswith(SCAN_EXCLUDED_PREFIXES))


def test_the_scan_recognises_what_it_forbids():
    assert _hits_in_text("base = 'http://192.0.2.72:8000/v1'")
    assert _hits_in_text("MODEL_BASE_URL = 'x'")
    assert _hits_in_text("WORKER_OPENAI_BASE_URL")
    assert _hits_in_text("model: qwen2.5-coder:7b")
    assert _hits_in_text("llama3:8b")
    assert _hits_in_text("gpt-4o-mini")
    assert _hits_in_text("host 10.0.0.5") == ["10.0.0.5"]
    assert _hits_in_text("127.0.0.1 and 0.0.0.0") == []


def test_the_exemption_is_a_list_of_document_kinds_and_not_a_hole():
    """A rule's own text is not configuration.

    The documents whose job is to state a rule are not scanned, because a rule
    about a value has to be able to name the value. Everything else still is, so
    the exemption is a list of kinds and not a hole in the scan.
    """
    assert not _is_scanned("docs/MODULES.md")
    assert _is_scanned("config/projects/trivia-game.yaml")
    assert _is_scanned("agentctl/config.py")
    assert _hits_in_text("model: qwen2.5-coder:7b")


def test_no_committed_file_names_an_endpoint_or_a_model_id():
    offenders: dict[str, list[str]] = {}
    for path in _committed_paths():
        if not _is_scanned(path) or path in LEGACY:
            continue
        hits = _hits_in_text((REPO / path).read_text(encoding="utf-8", errors="replace"))
        if hits:
            offenders[path] = sorted(set(hits))
    assert offenders == {}, (
        "a committed file names an endpoint or a model id: fix the file in "
        f"place — {offenders}")


def test_the_legacy_list_only_shrinks():
    for path, reason in LEGACY.items():
        assert reason in LEGACY_REASONS, f"LEGACY[{path!r}] names {reason!r}"
        assert (REPO / path).is_file(), f"{path} is on the LEGACY list but is gone ({reason})"
        hits = _hits_in_text((REPO / path).read_text(encoding="utf-8", errors="replace"))
        assert hits, f"{path} no longer matches; drop it from LEGACY ({reason})"


@pytest.mark.parametrize("path", KEPT)
def test_a_kept_module_survives_the_scan(path):
    """The exclusion list covers tests/ and the human's documents — never the code."""
    assert _is_scanned(path)


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))
