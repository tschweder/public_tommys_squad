"""tests/test_codegraph_deploy.py — nothing was installed.

The human chose to **port** the code graph's extraction rather than
carry the ``graphify`` library, and a choice is only real if it is enforced.
This file is what fails the gate when a part of the refused tool appears, or
when the port stops being a port.

Six things are asserted, each from the repository's own files and each with a
fixture beside it that proves the assertion can fail:

1. **No service.** No Compose service whose name, image, command, entrypoint or
   build context names graphify, and no Dockerfile under ``docker/`` that does.
2. **No requirement.** ``docker/app/requirements.txt`` — and every other
   requirements file under ``docker/`` — names no ``graphify``/``graphifyy``
   package and no tree-sitter grammar.
3. **No skill directory.** No ``.claude/`` directory, no ``skills/graphify/``,
   no tracked path that is one, and no file under ``agentctl/`` or
   ``planner_panel/`` that writes one or runs the tool (a module's prose credit
   of the ported idea, which is required, is not that).
4. **No always-on instruction block.** No tracked ``AGENTS.md``, ``CLAUDE.md``
   or ``GEMINI.md`` names graphify.
5. **No git hook.** Every ``hooksPath`` in the source is ``=/dev/null``, the
   checkout's git argv prefix still carries it, no source names a hook to
   install, and no hook file is tracked.
6. **The port stays a port.** ``agentctl/codegraph.py`` and
   ``agentctl/codegraph_store.py`` import the standard library and
   ``agentctl`` only — read from each module's own source with ``ast``, never
   by importing it.

And the idea that *was* ported is credited in ``THIRD_PARTY_NOTICES.md``:
every module the notices name is a file of this tree.

The trigger to reconsider the library is a measured
corpus. This
file does not measure it: it only asserts that nothing refused has appeared.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent

COMPOSE = REPO / "docker-compose.yml"
REQUIREMENTS_TXT = REPO / "docker" / "app" / "requirements.txt"
NOTICES = REPO / "THIRD_PARTY_NOTICES.md"

#: The refused tool, by the one spelling every part of it carries: the CLI and
#: the repository are ``graphify`` and the published package is ``graphifyy``.
REFUSED = "graphify"
#: A tree-sitter grammar or binding, however the distribution spells it
#: (``tree-sitter``, ``tree_sitter_python``, ``tree.sitter``).
GRAMMAR = re.compile(r"(?i)tree[-_.]?sitter")

#: The two modules whose import set is the port.
PORT_MODULES = ("agentctl/codegraph.py", "agentctl/codegraph_store.py")
#: What they may import beside the standard library: this repository.
OWN_PACKAGES = frozenset({"agentctl"})

#: The instruction files a harness reads on every turn.
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
#: Where the product's own code lives; "no file that writes one" is read here.
SOURCE_DIRS = ("agentctl", "planner_panel")
#: Where a git argv is built or a hook could be installed from.
HOOK_SOURCE_DIRS = ("agentctl", "planner_panel", "scripts", "docker")
#: The spells that mean "this source installs a git hook".
HOOK_INSTALLS = re.compile(
    r"\.git/hooks|\.githooks|\.husky|hook\W+install|"
    r"\b(?:post-commit|post-checkout|post-merge|pre-commit|pre-push)\b")
#: A ``hooksPath`` that is anything but the disabled one.
HOOKS_PATH_ELSEWHERE = re.compile(r"hooksPath(?!=/dev/null)")
HOOKS_OFF = "core.hooksPath=/dev/null"
#: A tracked path that is a git hook or a hook manager's directory.
TRACKED_HOOK = re.compile(
    r"(?:^|/)(?:\.githooks|\.husky)/|"
    r"(?:^|/)hooks/(?:post-commit|post-checkout|post-merge|pre-commit|pre-push)$|"
    r"(?:^|/)\.pre-commit-config\.ya?ml$")

#: The spells that mean "this source writes a skill directory of the refused
#: tool, or runs it": the directory names themselves, its output directory, the
#: tool as a quoted argv word, and its installing subcommands. A module's prose
#: credit of the ported idea (one is required at the top of the
#: module) is none of these, and is not an offender.
SKILL_WRITES = re.compile(
    r"""(?ix) \.claude | skills/graphify | graphify-out
        | ["']graphifyy?["']
        | \bgraphifyy?\s+(?:install|hook|claude|mcp|serve)\b
        | ^\s*(?:import|from)\s+graphifyy?\b""")

SKIPPED_DIRS = {"__pycache__", "node_modules", ".git"}


# ---------------------------------------------------------------------------
# Helpers — each takes what it reads, so a fixture can prove it fails


def tracked_names() -> list[str]:
    listed = subprocess.run(
        ["git", "-c", "safe.directory=*", "ls-files", "-z"],
        cwd=REPO, capture_output=True, text=True)
    assert listed.returncode == 0, listed.stderr
    return [name for name in listed.stdout.split("\0") if name]


def text_files(root: Path):
    """Every readable text file under ``root``, caches skipped."""
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if SKIPPED_DIRS & set(path.relative_to(root).parts):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        try:
            yield path, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue


def compose_offenders(text: str) -> list[str]:
    """What in a Compose file names the refused tool, service by service."""
    offenders = []
    compose = yaml.safe_load(text) or {}
    for name, service in (compose.get("services") or {}).items():
        service = service or {}
        if REFUSED in str(name).lower():
            offenders.append(f"service {name}: its name")
        for key in ("image", "command", "entrypoint", "build", "container_name",
                    "volumes", "environment"):
            if REFUSED in json.dumps(service.get(key), default=str).lower():
                offenders.append(f"service {name}: {key}")
    for section in ("volumes", "networks"):
        for key in (compose.get(section) or {}):
            if REFUSED in str(key).lower():
                offenders.append(f"{section}: {key}")
    if not offenders and REFUSED in text.lower():
        offenders.append("the file's text")
    return offenders


def requirement_offenders(text: str) -> list[str]:
    """The requirement lines that install the refused package or a grammar.

    A comment is not a requirement, so it is cut before the line is read.
    """
    offenders = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if REFUSED in line.lower() or GRAMMAR.search(line):
            offenders.append(f"line {line_no}: {line}")
    return offenders


def skill_directories(root: Path) -> list[str]:
    """The refused tool's skill directories that exist under ``root``."""
    candidates = [root / ".claude", root / "skills" / REFUSED]
    agents = root / ".agents" / "skills"
    if agents.is_dir():
        candidates += [path for path in agents.iterdir()
                       if REFUSED in path.name.lower()]
    else:
        candidates.append(agents / REFUSED)
    return sorted(path.relative_to(root).as_posix() for path in candidates
                  if path.exists() or path.is_symlink())


def skill_paths(names: list[str]) -> list[str]:
    """The tracked paths that are, or are inside, such a directory."""
    found = []
    for name in names:
        parts = [part.lower() for part in name.split("/")]
        if ".claude" in parts or any(REFUSED in part for part in parts[:-1]):
            found.append(name)
    return sorted(found)


def skill_writers(root: Path) -> list[str]:
    """The files under ``root`` that name a skill directory of the refused tool."""
    offenders = []
    for path, text in text_files(root):
        for line_no, line in enumerate(text.splitlines(), 1):
            if SKILL_WRITES.search(line):
                offenders.append(f"{path.relative_to(root).as_posix()}:{line_no}")
    return offenders


def instruction_offenders(files: dict[str, str]) -> list[str]:
    """The instruction files (name -> text) that carry the refused tool's block."""
    return sorted(name for name, text in files.items() if REFUSED in text.lower())


def hook_offenders(root: Path) -> list[str]:
    """The source lines under ``root`` that enable or install a git hook."""
    offenders = []
    for path, text in text_files(root):
        for line_no, line in enumerate(text.splitlines(), 1):
            if HOOKS_PATH_ELSEWHERE.search(line) or HOOK_INSTALLS.search(line):
                offenders.append(
                    f"{path.relative_to(root).as_posix()}:{line_no}: {line.strip()}")
    return offenders


def git_prefix(source: str) -> tuple:
    """``_GIT_PREFIX`` as ``agentctl/workspace.py`` states it, read with ``ast``."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "_GIT_PREFIX"
                for target in node.targets):
            return tuple(ast.literal_eval(node.value))
    return ()


def foreign_imports(source: str) -> list[str]:
    """The top-level packages a module imports that are neither the standard
    library nor this repository — every import statement, wherever it stands.

    Read from the source with ``ast``: the module is never imported to find out.
    """
    allowed = set(sys.stdlib_module_names) | OWN_PACKAGES
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # a relative import is this repository's own
                continue
            names = [node.module or ""]
        else:
            continue
        for name in names:
            top = name.split(".", 1)[0]
            if top not in allowed:
                found.add(top)
    return sorted(found)


def notice_paths(text: str) -> list[str]:
    """Every repository path the notices name in backticks."""
    return sorted(set(re.findall(
        r"`((?:agentctl|planner_panel|scripts|tests|docker)/[\w./-]+\.\w+)`", text)))


# ---------------------------------------------------------------------------
# 1. No service, no image


def test_no_compose_service_names_graphify():
    """The library and its MCP server are not a service."""
    assert compose_offenders(COMPOSE.read_text(encoding="utf-8")) == []


def test_no_dockerfile_installs_graphify_or_a_grammar():
    """The image the builder, the panel and the gate share installs neither."""
    offenders = []
    for path, text in text_files(REPO / "docker"):
        if path.name.startswith("requirements"):
            continue  # the requirement audit reads these, comments cut
        for line_no, line in enumerate(text.splitlines(), 1):
            if REFUSED in line.lower() or GRAMMAR.search(line):
                offenders.append(f"{path.relative_to(REPO).as_posix()}:{line_no}")
    assert offenders == [], offenders


@pytest.mark.parametrize("service, key", [
    ({"image": "ghcr.io/graphify-labs/graphify:0.9.107"}, "image"),
    ({"image": "tomsquad-app:latest",
      "command": ["python3", "-m", "graphify", "serve"]}, "command"),
    ({"image": "tomsquad-app:latest",
      "entrypoint": ["graphify", "mcp"]}, "entrypoint"),
    ({"build": {"context": "./vendor/Graphify", "dockerfile": "Dockerfile"}},
     "build"),
    ({"build": "./vendor/graphify"}, "build"),
])
def test_the_compose_audit_fails_on_a_graphify_service(service, key):
    """The assertion above can fail: a fixture service is named, key by key."""
    text = yaml.safe_dump({"services": {"codegraph": service,
                                        "builder": {"image": "tomsquad-app:latest"}}})
    assert compose_offenders(text) == [f"service codegraph: {key}"]


def test_the_compose_audit_fails_on_a_service_named_graphify():
    text = yaml.safe_dump({"services": {"graphify-mcp": {"image": "python:3.13"}}})
    assert compose_offenders(text) == ["service graphify-mcp: its name"]


# ---------------------------------------------------------------------------
# 2. No requirement, no grammar


def test_the_requirements_name_no_graphify_package_and_no_grammar():
    """`docker/app/requirements.txt` is the image's whole third-party set."""
    assert REQUIREMENTS_TXT.is_file()
    assert requirement_offenders(REQUIREMENTS_TXT.read_text(encoding="utf-8")) == []
    for path in sorted((REPO / "docker").rglob("requirements*.txt")):
        assert requirement_offenders(path.read_text(encoding="utf-8")) == [], path


@pytest.mark.parametrize("line", [
    "graphifyy==0.9.106",
    "graphify>=0.9",
    "Graphifyy[mcp]==0.9.106",
    "graphifyy @ git+https://github.com/Graphify-Labs/graphify@06aa51b",
    "tree-sitter==0.25.2",
    "tree_sitter_python>=0.23",
    "tree-sitter-typescript==0.23.2",
])
def test_the_requirement_audit_fails_on_a_refused_line(line):
    text = "psycopg[binary]>=3.2,<3.3\n# a comment naming graphify\n" + line + "\n"
    assert requirement_offenders(text) == [f"line 3: {line}"]


def test_the_requirement_audit_reads_a_comment_as_no_requirement():
    assert requirement_offenders("pyyaml>=6,<7  # not graphifyy, not tree-sitter\n") == []


# ---------------------------------------------------------------------------
# 3. No skill directory, and nothing that writes one


def test_no_skill_directory_of_the_refused_tool_exists():
    assert skill_directories(REPO) == []
    assert skill_paths(tracked_names()) == []


def test_no_source_file_writes_a_skill_directory():
    """Nothing under `agentctl/` or `planner_panel/` writes one or runs the tool."""
    for directory in SOURCE_DIRS:
        assert skill_writers(REPO / directory) == [], directory


@pytest.mark.parametrize("made", [
    ".claude", "skills/graphify", ".agents/skills/graphify",
])
def test_the_skill_directory_audit_fails_when_one_exists(tmp_path, made):
    (tmp_path / ".agents" / "skills" / "adr-discipline").mkdir(parents=True)
    assert skill_directories(tmp_path) == []
    (tmp_path / made).mkdir(parents=True)
    assert skill_directories(tmp_path) == [made]


def test_the_skill_path_audit_fails_on_a_tracked_skill_file():
    names = ["agentctl/skills.py", ".agents/skills/adr-discipline/SKILL.md",
             ".claude/skills/graphify/SKILL.md", "skills/graphify/SKILL.md",
             ".claude/settings.json"]
    assert skill_paths(names) == [".claude/settings.json",
                                  ".claude/skills/graphify/SKILL.md",
                                  "skills/graphify/SKILL.md"]


@pytest.mark.parametrize("line", [
    'TARGET = Path.home() / ".claude" / "skills"',
    'subprocess.run(["graphify", "install"])',
    "os.system('graphify install --platform claude')",
    'target = root / "skills/graphify" / "SKILL.md"',
    'report = checkout / "graphify-out" / "GRAPH_REPORT.md"',
    "from graphify import install",
])
def test_the_skill_writer_audit_fails_on_a_source_that_names_one(tmp_path, line):
    (tmp_path / "routes").mkdir()
    (tmp_path / "routes" / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert skill_writers(tmp_path) == []
    (tmp_path / "routes" / "setup.py").write_text("import x\n" + line + "\n",
                                                  encoding="utf-8")
    assert skill_writers(tmp_path) == ["routes/setup.py:2"]


def test_the_skill_writer_audit_reads_a_credit_as_no_writer(tmp_path):
    """The module that carries a ported idea names its source."""
    (tmp_path / "store.py").write_text(
        '"""The store.\n\nAn **idea ported from graphify** (Apache-2.0), rewritten'
        ' here; credited in ``THIRD_PARTY_NOTICES.md``.\n"""\n', encoding="utf-8")
    assert skill_writers(tmp_path) == []


# ---------------------------------------------------------------------------
# 4. No always-on instruction block


def instruction_texts() -> dict[str, str]:
    """Every tracked instruction file, and any at the root tracked or not."""
    names = {name for name in tracked_names()
             if name.rsplit("/", 1)[-1] in INSTRUCTION_FILES}
    names |= {name for name in INSTRUCTION_FILES if (REPO / name).is_file()}
    return {name: (REPO / name).read_text(encoding="utf-8")
            for name in names if (REPO / name).is_file()}


def test_no_instruction_file_carries_a_graphify_block():
    files = instruction_texts()
    assert "AGENTS.md" in files, "the repository's own AGENTS.md was not read"
    assert instruction_offenders(files) == []


def test_the_instruction_audit_fails_on_an_always_on_block():
    block = ("## graphify\n\nThis project has a knowledge graph at graphify-out/.\n"
             "Before answering architecture questions, read GRAPH_REPORT.md.\n")
    files = {"AGENTS.md": "# AGENTS.md\n\nRules.\n",
             "CLAUDE.md": "# Notes\n\n" + block,
             "docs/GEMINI.md": "<!-- Graphify:start -->\n"}
    assert instruction_offenders(files) == ["CLAUDE.md", "docs/GEMINI.md"]


# ---------------------------------------------------------------------------
# 5. No git hook


def test_the_checkout_argv_still_disables_hooks():
    """`core.hooksPath=/dev/null` must stay on every git call of a checkout."""
    workspace = (REPO / "agentctl" / "workspace.py").read_text(encoding="utf-8")
    assert HOOKS_OFF in git_prefix(workspace), git_prefix(workspace)
    public = (REPO / "agentctl" / "public_source.py").read_text(encoding="utf-8")
    assert HOOKS_OFF in public


def test_no_source_enables_or_installs_a_git_hook():
    for directory in HOOK_SOURCE_DIRS:
        assert hook_offenders(REPO / directory) == [], directory
    tracked = sorted(name for name in tracked_names() if TRACKED_HOOK.search(name))
    assert tracked == [], tracked


def test_the_argv_audit_fails_when_the_prefix_loses_the_setting():
    kept = '_GIT_PREFIX = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")\n'
    lost = '_GIT_PREFIX = ("-c", "core.fsmonitor=false")\n'
    assert HOOKS_OFF in git_prefix(kept)
    assert HOOKS_OFF not in git_prefix(lost)
    assert git_prefix("OTHER = 1\n") == ()


@pytest.mark.parametrize("line", [
    'argv = ["git", "-c", "core.hooksPath=.githooks", "commit"]',
    'run(["git", "config", "core.hooksPath", str(hooks)])',
    'hook = checkout / ".git/hooks" / "post-commit"',
    'subprocess.run(["graphify", "hook", "install"], cwd=checkout)',
    "RUN pip install pre-commit",
])
def test_the_hook_audit_fails_on_a_source_that_installs_one(tmp_path, line):
    (tmp_path / "ok.py").write_text(
        'PREFIX = ("-c", "core.hooksPath=/dev/null")\n', encoding="utf-8")
    assert hook_offenders(tmp_path) == []
    (tmp_path / "bad.py").write_text("x = 1\n" + line + "\n", encoding="utf-8")
    assert hook_offenders(tmp_path) == [f"bad.py:2: {line}"]


@pytest.mark.parametrize("name", [
    ".githooks/post-commit", ".husky/pre-commit", "scripts/hooks/post-checkout",
    ".pre-commit-config.yaml",
])
def test_the_tracked_hook_pattern_matches_a_hook_file(name):
    assert TRACKED_HOOK.search(name)
    assert not TRACKED_HOOK.search("agentctl/workspace.py")
    assert not TRACKED_HOOK.search("planner_panel/public/hooks.js")


# ---------------------------------------------------------------------------
# 6. The port stays a port


@pytest.mark.parametrize("module", PORT_MODULES)
def test_the_port_imports_the_standard_library_and_agentctl_only(module):
    """The import set, read from the module's own source and never imported."""
    path = REPO / module
    assert path.is_file(), f"{module} does not exist"
    foreign = foreign_imports(path.read_text(encoding="utf-8"))
    assert foreign == [], (
        f"{module} imports {foreign}: neither the standard library nor agentctl")


@pytest.mark.parametrize("source, found", [
    ("import tree_sitter\n", ["tree_sitter"]),
    ("from graphify.extract import extract\n", ["graphify"]),
    ("import os\n\ndef late():\n    import networkx as nx\n    return nx\n",
     ["networkx"]),
    ("try:\n    import tree_sitter_python\nexcept ImportError:\n    pass\n",
     ["tree_sitter_python"]),
    ("import json, yaml\n", ["yaml"]),
])
def test_the_import_audit_fails_on_a_third_party_import(source, found):
    assert foreign_imports(source) == found


def test_the_import_audit_accepts_the_standard_library_and_this_repository():
    source = ("from __future__ import annotations\n"
              "import ast, json, os.path\n"
              "from dataclasses import dataclass\n"
              "from agentctl import debuglog, gates\n"
              "import agentctl.repomap\n"
              "from . import outline\n"
              "from .gates import matches\n")
    assert foreign_imports(source) == []


# ---------------------------------------------------------------------------
# The ported idea is credited


def test_every_module_the_notices_credit_exists():
    """Credited-but-absent: a path the notices name is a file of this tree."""
    paths = notice_paths(NOTICES.read_text(encoding="utf-8"))
    assert "agentctl/codegraph.py" in paths
    missing = [path for path in paths if not (REPO / path).is_file()]
    assert missing == [], missing


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))
