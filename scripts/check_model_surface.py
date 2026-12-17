"""check_model_surface.py — the model-facing surface is one tested contract.

Every role that receives model text — each Worker Stage's prompt, the
Planner's prompt, and the briefing template each Worker's prompt is rendered
into — is one surface. This checker holds that surface to four facts:

  1. a role in ``SURFACES`` names files that exist;
  2. every backticked tool name a prompt names resolves to a Worker tool
     (``agentctl.agent.tools.TOOLS``), a board tool
     (``agentctl.planner_tools.definitions()``) or one of the Planner's two
     research tools (``agentctl/tph/research.py``) — and, in the Planner's
     prompt alone, one of the tools its harness answers itself
     (``agentctl/tph/tools.py``: ``reply``, ``ask_user_question``,
     ``read_attachment``) — reported with the file, the line and the name;
  3. every environment variable, resource path and enum value a prompt or the
     template names is one ``agentctl/config.py``, ``templates/`` or the routes
     and tool schemas define;
  4. each role's assembled surface is under a ceiling written down here as a
     number, and under its recorded size — the ratchet: a surface may not grow
     past a size recorded beside its ceiling unless that size is raised in the
     same change.

Ceilings are the ``wc -c`` sizes measured on the day this checker was written
plus 512 bytes of headroom. They are numbers in this file, not numbers the
checker measures: a surface over its ceiling fails the first run.

Standard library plus the tree's own ``agentctl.agent.tools`` and
``agentctl.config`` (``planner_tools`` is read from source, because it needs a
database driver at import time). Exit 0 when the surface is whole, 1 otherwise.
"""

# debug: exempt — a gate checker, it reports through its exit status
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: The bytes of headroom every ceiling carried over its measured size.
HEADROOM = 512

#: The one prompt that is not a Worker's: the Planner is judged against
#: the board's tool list, not ``TOOLS``.
PLANNER_PROMPT = "prompts/planner.md"
TEMPLATE = "templates/worker-briefing.md"

#: The SURFACES table: every role that receives model text. ``files`` are the
#: prompt(s) a role instantiates; ``template`` is the briefing every Worker's
#: prompt is rendered into; ``ceiling`` is the role's size limit in bytes, and
#: ``recorded`` is today's measured surface beside it — the ratchet.
#:
#: A Worker Stage's surface is its prompt **plus** the template it is rendered
#: into, and its ceiling is that same sum plus ``HEADROOM``: prompt
#: bytes + template 444 + headroom 512. The measured prompt size is in
#: each Worker entry's comment, so the arithmetic is auditable. The Planner is
#: rendered into no template: its surface is its prompt alone.
SURFACES: dict[str, dict] = {
    "implementer": {
        "files": ("prompts/implementer.md",),
        "template": TEMPLATE,
        # prompt 1222 + template 444 + headroom 512 = 1734
        # → 1,684: the prompt says to change a passage of an existing file with `edit_file`
        # and to create a new file with `write_file`.
        "ceiling": 1734,
        "recorded": 1684,
    },
    "testwriter": {
        "files": ("prompts/testwriter.md",),
        "template": TEMPLATE,
        # prompt 1447 + template 444 + headroom 512 = 1959
        # → 1,903: the prompt says to change a passage of an existing file with `edit_file`
        # and to create a new file with `write_file`.
        "ceiling": 1959,
        "recorded": 1903,
    },
    "testwriter-security": {
        "files": ("prompts/testwriter-security.md",),
        "template": TEMPLATE,
        # prompt 2151 + template 444 + headroom 512 = 2663
        # → 2,625: the prompt says to change a passage of an existing file with `edit_file`
        # and to create a new file with `write_file`.
        "ceiling": 2663,
        "recorded": 2625,
    },
    "docwriter": {
        "files": ("prompts/docwriter.md",),
        "template": TEMPLATE,
        # prompt 2283 + template 444 + headroom 512 = 2795
        # → 2,752: the prompt says to change a passage of an existing file with `edit_file`
        # and to create a new file with `write_file`.
        # → 3,190: the prompt says the Worker also runs inside a code Task, where it
        # brings the units the change made stale up to date and writes the new ones
        # the Task names; ceiling 3,190 + headroom 512 = 3,702.
        "ceiling": 3702,
        "recorded": 3190,
    },
    "modelwriter": {
        "files": ("prompts/modelwriter.md",),
        "template": TEMPLATE,
        # The Model Worker's prompt, new: prompt 2,183 + template 414 = 2,597;
        # ceiling 2,597 + headroom 512 = 3,109.
        "ceiling": 3109,
        "recorded": 2597,
    },
    "reviewer": {
        "files": ("prompts/reviewer.md",),
        "template": TEMPLATE,
        # prompt 2354 + template 444 + headroom 512 = 2866
        "ceiling": 2866,
        "recorded": 2798,
    },
    "reporter": {
        "files": ("prompts/reporter.md",),
        "template": TEMPLATE,
        # prompt 2085 + template 444 + headroom 512 = 2597
        "ceiling": 2597,
        "recorded": 2529,
    },
    "planner": {
        "files": (PLANNER_PROMPT,),
        "template": None,
        # The Research, Specialists and Settings sections each raised this
        # surface deliberately (6,914 → 9,553 → 10,146 → 10,883): a tool the
        # briefing never names is a tool the model is not told it may use. The
        # Protected Paths line raised it again (→ 11,174): a Planner that is not
        # told them plans an `impl_paths` entry the filing now refuses. The
        # criteria line raised it once more (→ 11,364): every criterion needs a
        # test that carries its id, so a criterion no test can assert refuses
        # the Task's first attempt. The Task types raised it again (→ 11,811): a
        # Planner that does not know `refactor` and `protected` files a refactor
        # with tests it may not change, and a protected change that is refused.
        # Reading in pieces and filing a larger plan in parts raised it again
        # (→ 12,325): in the bmd comparison of 2026-12-09 the Planner saw a
        # contract's head and tail only, and wrote a ten-Task plan three times
        # because the one call that filed it was cut off at the output limit.
        # How the requester accepts the work raised it once more (→ 12,873):
        # the brief of that comparison said how the result would be checked,
        # none of the ten Specifications carried it, and the Workers built for
        # the examples they were shown. When to ask for a cross-check raised
        # it again (→ 13,244): the Planner is the one who knows which Task reads
        # input the project does not produce itself. The line on the tests
        # that were there lowered it (→ 13,085): it no longer teaches a list of
        # tests a Task may remove, which nothing reads, and says only what no
        # tool tells the Planner when it files — which test file goes in
        # `test_paths`, and that only a Task of `type: "change"` may change or
        # remove an existing test. What to do when a gate refuses a Task again
        # and again raised it once more (→ 13,214): on 2026-12-16 the Planner
        # answered such a gate by proposing it advisory.
        # The `replaces` sentence raised it again: a re-cut that does not name
        # the Task it replaces leaves the owner to cancel that Task and move its
        # dependents by hand, which five of the owner's 25 failure actions on
        # 2026-12-16 were; said in the glossary's terms — the Planner re-cuts,
        # the new Task is the Replacement (→ 13,252). The owner's re-plan of a
        # failed Task raised it to 13,305: after it the Planner may file the
        # re-cut with no yes asked first, and still asks when it cannot tell
        # what the owner wants; seven sentences were said in fewer words, with
        # no rule dropped, to keep the prompt under its size limit.
        # The prompt rewritten by case lowered it to 7,735: it states only what
        # a tool cannot check — the role, the flow, one table of types and
        # fields, one example per type, the limits — and the Research,
        # Specialists and Settings sections moved into the descriptions of the
        # tools of their groups, which a session holds once the owner switches
        # the group on; what a refusal, an answer or a hint says is not said
        # again. It says in one sentence that those groups exist and that the
        # Planner asks for them when a Task needs them, and every example
        # holds the fields its type requires.
        # Both
        # numbers move in the same change — the record is the measured size, the
        # ceiling is that size plus the headroom, which is the arithmetic
        # test_each_ceiling_is_its_recorded_size_plus_the_headroom asserts.
        "ceiling": 7735 + HEADROOM,
        "recorded": 7735,
    },
}

# ---------------------------------------------------------------------------
# Facts, read once from the tree

CODE_SPAN = re.compile(r"`([^`\n]+)`")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ENV_NAME = re.compile(r"(?<![A-Za-z0-9_])\$?\{?([A-Z][A-Z0-9]*_[A-Z0-9_]+)\}?(?![A-Za-z0-9_])")
#: A backticked path-shaped token: it has a slash or a file extension.
PATH_SHAPE = re.compile(r"(?:^|[\s(])([A-Za-z0-9_.*-]+/[A-Za-z0-9_.*/-]*|[A-Za-z0-9_-]+\.[a-z0-9]{2,4})\b")
#: A dotted name a prompt names as a resource: ``module.attr`` of four words.
DOTTED = re.compile(r"`([a-z_]+(?:\.[a-z_]+){2,})`")
#: A call written in a span — the first token is the tool name: ``run(...)``.
CALL = re.compile(r"^([a-z][a-z0-9_]*)\s*\(")


def worker_tool_names() -> frozenset[str]:
    """``TOOLS``' names, and nothing else: the Worker's whole capability."""
    from agentctl.agent.tools import TOOLS

    return frozenset(tool["function"]["name"] for tool in TOOLS)


def _module_name(node) -> str | None:
    """The literal first argument of a ``"name": ...`` key in a dict, or None."""
    if not isinstance(node, ast.Dict) or not node.keys:
        return None
    first = node.keys[0]
    value = node.values[0]
    if (isinstance(first, ast.Constant) and first.value == "name"
            and isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return value.value
    return None


def board_tool_names(source: Path | None = None) -> frozenset[str]:
    """Every board tool ``planner_tools.definitions()`` would list, read from source.

    ``planner_tools`` imports a database driver at module level, so the
    checker parses ``_definition_list``'s dict literals instead of importing
    it: every top-level ``{"name": <str>, "description": ...}`` literal is one
    tool. The tool's own argument names are not what a prompt names, so a
    dict of one ``name`` key is the whole of a tool.
    """
    source = source or ROOT / "agentctl" / "planner_tools.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            name = _module_name(node)
            if name is not None:
                names.add(name)
    return frozenset(names)


def planner_research_tool_names(source: Path | None = None) -> frozenset[str]:
    """The Planner's two research tools, read from their one owner.

    ``agentctl/tph/research.py`` declares ``WEB_SEARCH`` and ``WEB_READ``, and
    ``agentctl/tph/tools.py`` offers them on the Planner's profile when it names
    the ``research`` group. They are **not** board tools — no board MCP profile
    serves them (``tests/test_tph_research.py`` pins that) — so the Worker/board
    resolver above would refuse a Planner prompt that names its own tools, and
    the prompt's Research section names both by design. Read from source, like
    ``planner_tools``: that module's closure imports a database driver.
    """
    source = source or ROOT / "agentctl" / "tph" / "research.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in ("WEB_SEARCH", "WEB_READ")
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            continue
        names.add(node.value.value)
    return frozenset(names)


#: The constants ``agentctl/tph/tools.py`` names its own tools by: the tools
#: TPH answers itself and offers on every Planner turn, whatever groups the
#: profile names.
HARNESS_TOOL_CONSTANTS = ("REPLY", "ASK_USER_QUESTION", "READ_ATTACHMENT")


def planner_harness_tool_names(source: Path | None = None) -> frozenset[str]:
    """The tools the Planner's harness answers itself, read from their owner.

    ``reply`` ends a turn with the Planner's message, ``ask_user_question``
    ends it with a question and ``read_attachment`` reads a pasted message
    back. None is a board tool or a Worker tool, and only the Planner is
    offered them, so only the Planner's prompt may name them
    (:func:`surface_problems`). Read from source, like the research tools.
    """
    source = source or ROOT / "agentctl" / "tph" / "tools.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in HARNESS_TOOL_CONSTANTS
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            names.add(node.value.value)
    return frozenset(names)


def board_argument_names(source: Path | None = None) -> frozenset[str]:
    """Every argument name (and enum literal) a board tool schema declares.

    A prompt names a tool's fields — ``test_paths``, ``impl_paths`` — in a
    backtick as often as it names the tool, and a field the schema does not
    declare is the same drift. The keys of every ``inputSchema``'s
    ``properties`` are those fields.
    """
    source = source or ROOT / "agentctl" / "planner_tools.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    # Every dict that maps field names to ``{"type": ..., "description": ...}``
    # — ``"properties"``'s value, and the argument dicts that are latter
    # assigned into a schema (``update_parked_task``'s ``arguments``).
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        fields = [key.value for key, value in zip(node.keys, node.values)
                  if isinstance(key, ast.Constant) and isinstance(key.value, str)
                  and isinstance(value, ast.Dict)
                  and any(isinstance(k, ast.Constant) and k.value in
                          ("type", "description", "enum", "default", "items")
                          for k in value.keys)
                  or (isinstance(key, ast.Constant) and isinstance(key.value, str)
                      and isinstance(value, ast.Call)
                      and isinstance(value.func, ast.Name) and value.func.id == "dict")]
        if fields:
            names.update(fields)
    return frozenset(names)


#: The environment the Scheduler itself exports into a Worker's run — the
#: Approval Command's JUnit path, ``TOMSQUAD_JUNIT``. It is not read from
#: ``.env``, so ``config.py`` names it nowhere; it is the one environment
#: variable a briefing may name without a ``config.py`` definition, and each
#: is written down here rather than inferred.
CONTRACT_ENV = frozenset({"TOMSQUAD_JUNIT"})


def config_contract_env() -> frozenset[str]:
    """The environment names the contract defines outside ``config.py``."""
    return CONTRACT_ENV


def config_names(source: Path | None = None) -> dict[str, frozenset[str]]:
    """The names ``agentctl/config.py`` defines, by kind.

    ``env`` is every environment variable the module reads by its string
    literal (``require("X")``, ``optional("X")``, ``os.environ.get("X")``);
    ``paths`` is every string literal that looks like a resource path
    (absolute, or with a ``/`` in it); ``enums`` is every module-level tuple of
    string constants (``TASK_KINDS``, ``BOARD_STATES`` …) — a value a prompt
    may name as one the config defines.
    """
    source = source or ROOT / "agentctl" / "config.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    env: set[str] = set()
    paths: set[str] = set()
    enums: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.isupper()
                and "_" in node.args[0].value):
            env.add(node.args[0].value)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value.startswith("/") or ("/" in value and " " not in value):
                paths.add(value)
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name)
              and isinstance(node.value, (ast.Tuple, ast.List))
              and all(isinstance(item, ast.Constant) and isinstance(item.value, str)
                      for item in node.value.elts)):
            enums.update(item.value for item in node.value.elts)
    return {"env": frozenset(env), "paths": frozenset(paths),
            "enums": frozenset(enums)}


def template_paths(root: Path | None = None) -> frozenset[str]:
    """Every path ``templates/`` defines, relative to the root."""
    root = root or ROOT
    return frozenset(str(path.relative_to(root))
                     for path in sorted((root / "templates").rglob("*"))
                     if path.is_file())


def board_enum_values() -> frozenset[str]:
    """Every enum value the board's tool schemas and constants declare."""
    names = board_tool_names()
    source = (ROOT / "agentctl" / "planner_tools.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    values: set[str] = set(names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args:
            first = node.args[0]
            if (isinstance(first, ast.Constant) and isinstance(first.value, str)
                    and first.value == "enum"):
                for arg in node.args[1:]:
                    if isinstance(arg, (ast.Tuple, ast.List)):
                        values.update(item.value for item in arg.elts
                                      if isinstance(item, ast.Constant)
                                      and isinstance(item.value, str))
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name)
              and node.targets[0].id.isupper()
              and isinstance(node.value, (ast.Tuple, ast.List))
              and all(isinstance(item, ast.Constant) and isinstance(item.value, str)
                      for item in node.value.elts)):
            values.update(item.value for item in node.value.elts)
    return frozenset(values)


# ---------------------------------------------------------------------------
# The four resolvers

def resolve_tool_name(name: str, tools: frozenset[str] | None = None,
                      board: frozenset[str] | None = None,
                      research: frozenset[str] | None = None) -> bool:
    """Is ``name`` a Worker tool, a board tool or a Planner research tool?"""
    tools = worker_tool_names() if tools is None else tools
    board = board_tool_names() if board is None else board
    research = planner_research_tool_names() if research is None else research
    return name in tools or name in board or name in research


def tool_spans(text: str):
    """Yield ``(line_no, name)`` for every backticked identifier in a prompt.

    A span that is one identifier is a name; a span that opens with
    ``identifier(`` is a call and its callee is the name. Anything else in a
    span — a path, a sentence, a JSON fragment — is not a tool name.
    """
    for line_no, line in enumerate(text.splitlines(), 1):
        for span in CODE_SPAN.findall(line):
            span = span.strip()
            match = CALL.match(span)
            if match:
                yield line_no, match.group(1)
            elif IDENT.fullmatch(span):
                yield line_no, span


def resolve_env_names(text: str) -> set[str]:
    """Every environment variable name a text names (``$FOO_BAR`` and ``FOO_BAR``)."""
    return set(ENV_NAME.findall(text))


def env_problems(rel: str, text: str, defined: frozenset[str]) -> list[str]:
    """One line per environment variable a text names that ``config.py`` does not."""
    problems = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for name in sorted(resolve_env_names(line)):
            if name not in defined:
                problems.append(
                    f"{rel}:{line_no}: names the environment variable {name!r},"
                    f" which agentctl/config.py does not define")
    return problems


def _is_path_span(span: str) -> bool:
    span = span.strip()
    return bool(PATH_SHAPE.match(span)) and " " not in span


#: Words a prompt backticks that are neither a tool nor a field but English
#: the prompt itself is about (``prompts/docwriter.md``'s emphasis). Written
#: down so a new one is a deliberate addition, not an accidental pass.
PROSE_WORDS = frozenset()

#: The keys the Scheduler writes into a docs unit's own front matter
#: (``prompts/docwriter.md``, ``agentctl/carry.py``): a prompt names them as
#: the fields it must not write, and they are not tool arguments.
DOCS_FRONT_MATTER = frozenset({"covers", "stamp", "status", "stale_since"})

#: The exchange paths a Worker reads and writes: ``.tomsquad/facts.md`` in,
#: ``.tomsquad/note.md`` out. They are not ``templates/`` files because they
#: are written into a Worker's own tree at run time (``briefing.py``,
#: ``carry.py``) — and they are not the retired ``.tomsquad/`` paths
#: ``check_prompts.py`` already refuses.
EXCHANGE_PATHS = (".tomsquad/facts.md", ".tomsquad/note.md")


def resource_problems(rel: str, text: str, paths: frozenset[str]) -> list[str]:
    """One line per resource path a text names that no template or route defines."""
    problems = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for span in CODE_SPAN.findall(line):
            if not _is_path_span(span):
                continue
            token = span.strip()
            if token in paths or token in EXCHANGE_PATHS:
                continue
            problems.append(
                f"{rel}:{line_no}: names the resource path {token!r}, which no"
                f" template or route defines")
    return problems


def enum_problems(rel: str, text: str, values: frozenset[str],
                  known_tools: frozenset[str]) -> list[str]:
    """One line per enum value a text names that no tool schema declares.

    A prompt's backtick is not enough to say a token is an enum: the only
    enum-shaped tokens a prompt carries are the bare lowercase words it
    writes in a sentence, and those are prose. The checker therefore reads
    the values a prompt names as *one of* a schema's set — a token in a span
    next to "one of" or a quoted value that is not a tool, a path or prose —
    and resolves it against the board's ``enum`` literals and constants.
    """
    problems = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if not re.search(r"\b(one of|either|state|size)\b", line, re.IGNORECASE):
            continue
        for span in CODE_SPAN.findall(line):
            token = span.strip()
            if token in known_tools or _is_path_span(token) or " " in token:
                continue
            if (IDENT.fullmatch(token) and token not in values
                    and token not in DOCS_FRONT_MATTER):
                problems.append(
                    f"{rel}:{line_no}: names the enum value {token!r}, which no"
                    f" tool schema declares")
    return problems


# ---------------------------------------------------------------------------
# Sizes and the ratchet

def surface_size(files, template=None, root: Path | None = None) -> int:
    """The bytes of a role's assembled surface: its prompt(s) plus its template."""
    root = root or ROOT
    total = 0
    for rel in files:
        total += (root / rel).stat().st_size
    if template:
        total += (root / template).stat().st_size
    return total


def check_surface(sizes: dict, surfaces: dict | None = None) -> list[str]:
    """The ceiling and ratchet problems, for ``{role: size}``.

    Two checks per role, and they are deliberately separate: a size over its
    ``ceiling`` is a surface too large to ship; a size over its ``recorded``
    size is growth nobody raised on purpose, and the fix is to lower the
    prompt or raise ``recorded`` in the same change. ``recorded`` above its
    own ceiling is a table that has drifted apart from itself.
    """
    surfaces = SURFACES if surfaces is None else surfaces
    problems = []
    for role, entry in surfaces.items():
        size = sizes.get(role)
        if size is None:
            problems.append(f"{role}: no size measured for this surface")
            continue
        ceiling = entry["ceiling"]
        recorded = entry["recorded"]
        if recorded > ceiling:
            problems.append(
                f"{role}: recorded size {recorded} exceeds its own ceiling {ceiling}")
        if size > ceiling:
            problems.append(
                f"{role}: {size} bytes exceeds the ceiling {ceiling}")
        if size > recorded:
            problems.append(
                f"{role}: {size} bytes grew past its recorded size {recorded};"
                f" shrink the surface or raise the recorded size deliberately")
    return problems


def measured_sizes(root: Path | None = None) -> dict[str, int]:
    root = root or ROOT
    return {role: surface_size(entry["files"], entry["template"], root)
            for role, entry in SURFACES.items()}


# ---------------------------------------------------------------------------
# The whole check

def surface_problems(text: str, rel: str, *, worker_tools=None, board=None,
                     config=None, paths=None, enums=None,
                     arguments=None) -> list[str]:
    """Every unresolved token in one prompt or template, one line per problem."""
    worker_tools = worker_tool_names() if worker_tools is None else worker_tools
    board = board_tool_names() if board is None else board
    config = config_names() if config is None else config
    paths = frozenset({"templates/worker-briefing.md"}) | (
        template_paths() if paths is None else paths
    ) | config["paths"]
    enums = board_enum_values() | config["enums"] if enums is None else enums
    research = planner_research_tool_names()
    if rel == PLANNER_PROMPT:
        # The tools TPH answers itself are the Planner's alone.
        research = research | planner_harness_tool_names()
    problems = []
    arguments = (board_argument_names() | config["enums"] | DOCS_FRONT_MATTER
                 if arguments is None else arguments)
    for line_no, name in tool_spans(text):
        if resolve_tool_name(name, worker_tools, board, research) \
                or name in arguments:
            continue
        if name in EXCHANGE_PATHS[-1:] or name in PROSE_WORDS:
            continue
        problems.append(
            f"{rel}:{line_no}: names the unknown tool {name!r};"
            f" neither TOOLS, the board tool definitions nor the Planner's"
            f" research tools hold it")
    problems += env_problems(rel, text, config["env"] | config_contract_env())
    problems += resource_problems(rel, text, paths)
    problems += enum_problems(rel, text, enums,
                              worker_tools | board | research)
    return problems


def problems(root: Path | None = None) -> list[str]:
    root = root or ROOT
    found: list[str] = []
    for role, entry in SURFACES.items():
        for rel in entry["files"]:
            if not (root / rel).is_file():
                found.append(f"{role}: names {rel}, which does not exist")
        if entry["template"] and not (root / entry["template"]).is_file():
            found.append(f"{role}: names {entry['template']}, which does not exist")
    if found:
        return found
    worker_tools = worker_tool_names()
    board = board_tool_names()
    config = config_names()
    paths = template_paths(root) | config["paths"] | {TEMPLATE}
    enums = board_enum_values() | config["enums"]
    seen: set[str] = set()
    for role, entry in SURFACES.items():
        for rel in entry["files"]:
            if rel in seen:
                continue
            seen.add(rel)
            text = (root / rel).read_text(encoding="utf-8")
            found += surface_problems(text, rel, worker_tools=worker_tools,
                                      board=board, config=config, paths=paths,
                                      enums=enums)
    for rel in sorted({entry["template"] for entry in SURFACES.values()
                       if entry["template"]}):
        if rel in seen:
            continue
        seen.add(rel)
        found += surface_problems((root / rel).read_text(encoding="utf-8"), rel,
                                  worker_tools=worker_tools, board=board,
                                  config=config, paths=paths, enums=enums)
    found += check_surface(measured_sizes(root))
    return found


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    found = problems(ROOT)
    if found:
        for line in found:
            print(line, file=sys.stderr)
        return 1
    print("check_model_surface OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
