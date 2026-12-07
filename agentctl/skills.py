"""agentctl/skills.py — the skill validator.

A skill is one short Markdown document of guidance and it grants nothing. It
reaches a model only after the human approved it, so the text is validated
twice: when the Planner drafts it and before it is stored, this module is the
part of that which needs no database. It splits the YAML front matter from the
body, refuses front matter outside the audience's key list, a name that is not
kebab-case or is too long or clashes with an approved or reserved skill, a
Worker skill whose ``stages`` is not a non-empty subset of the Stage types,
and any credential-shaped text or configured secret value.

It writes nothing, emits nothing and holds no state: it is pure validation,
and every refusal is a :class:`SkillError` naming the rule it broke.

The scan: a proposal is model-authored text the Planner reads back, so
``validate`` runs ``textscan.scan`` over its body before returning it.
The result's ``body`` is the cleaned one and its ``flags`` name whatever hidden
payload the scan found — an HTML comment, a long encoded blob, a network-fetching
token. **A flag is shown, never refused**: the refusals below are still the only
ones, and a flagged proposal validates exactly as an unmarked one does.

``text`` is the whole document with the invisible characters removed,
which is the one text a caller stores, and the ``sha256``/``bytes`` pair covers
it. The scan's flags name what that document contains, so the
stored proposal and the flags a human reads describe the same bytes.
"""

# debug: exempt — pure validation

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from . import debuglog, textscan

# The injected-size cap: the summed bytes of the active current
# versions a project receives for one Stage type. An approval past it is
# **reported, never refused** — the database raises a NOTICE and stores the
# version — and ``carry`` injects in name order up to it and reports every
# skill it leaves out. The database holds the same number
# (``tomsquad_approve_skill`` in ``0034_skill_caps.sql``).
WORKER_SKILL_CAP_BYTES = 32768

# The open-suggestion cap for one project or for the global scope.
# The database enforces it in ``tomsquad_raise_suggestion``; this is the same
# number, for a reader that has no database.
SUGGESTION_CAP = 20

# The front matter keys each audience may declare.
WORKER_KEYS = ("name", "description", "stages")
PLANNER_KEYS = ("name", "description", "whenToUse", "metadata",
                "disable-model-invocation", "user-invocable")

# The Stage types a Worker skill may name.
WORKER_STAGES = ("test", "implementation", "report", "docs")

MAX_NAME_CHARS = 64

_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# ``---`` on its own line, the front matter, then ``---`` on its own line.
_FRONT_MATTER = re.compile(
    r"\A---[ \t]*\r?\n(?P<front>.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


class SkillError(ValueError):
    """A skill text breaks one of the skill rules; the message names it."""


def parse(text: str) -> tuple[dict, str]:
    """Split ``text`` into its front matter and its body.

    A text with no front matter block is ``({}, text)``; front matter that is
    not YAML or not a mapping is a :class:`SkillError`, because a document
    whose keys cannot be read is not a skill, it is a mistake.
    """
    match = _FRONT_MATTER.match(text)
    if match is None:
        return {}, text
    try:
        front = yaml.safe_load(match.group("front"))
    except yaml.YAMLError as error:
        raise SkillError(f"the front matter does not parse: {error}") from error
    if front is None:
        front = {}
    if not isinstance(front, dict):
        raise SkillError("the front matter is not a mapping of keys to values")
    return front, text[match.end():]


def validate(text: str, *, audience: str, reserved, existing, secrets) -> dict:
    """The parsed skill, or a :class:`SkillError` naming the rule broken.

    ``audience`` is ``worker`` or ``planner`` and decides the allowed front
    matter keys; ``reserved`` and ``existing`` are the names already taken by
    the Manager Repo's own skills and by the approved ones; ``secrets`` is
    every configured secret value, which must appear nowhere in the text. The
    result carries the front matter's own keys plus ``audience``, ``body``,
    ``text``, ``sha256`` and ``bytes``, so a caller can store the row and its
    hash without re-reading the text.

    The text is scanned before it is returned. What comes back
    as ``body`` has lost its invisible characters and nothing else, ``flags``
    names the payloads the scan found — and is a report to the human, never a
    reason to refuse, because a flag cannot be allowed to decide anything.

    ``text`` is the **whole document** with the invisible characters
    removed, which is the one text a caller stores. The recorded
    ``sha256`` and ``bytes`` cover exactly that text, so a caller that keeps the
    hash and ``text`` keeps a matching pair — and the front matter is scanned
    with the body, because the document is what is stored and later approved.
    For a document with no invisible character in its front matter — the usual
    case — ``text`` is ``body``'s cleaned form beside the original
    front matter.
    """
    if audience not in ("worker", "planner"):
        raise SkillError(f"unknown audience {audience!r}")

    front, body = parse(text)

    allowed = WORKER_KEYS if audience == "worker" else PLANNER_KEYS
    unknown = sorted(key for key in front if key not in allowed)
    if unknown:
        raise SkillError(
            f"front matter keys outside {audience}'s list: {', '.join(unknown)}")

    name = _required_text(front, "name")
    description = _required_text(front, "description")

    if len(name) > MAX_NAME_CHARS:
        raise SkillError(f"the name {name!r} is over {MAX_NAME_CHARS} characters")
    if not _NAME.match(name):
        raise SkillError(f"the name {name!r} is not kebab-case")

    if name in set(reserved or ()):
        raise SkillError(f"the name {name!r} is reserved by the Manager Repo")
    if name in set(existing or ()):
        raise SkillError(f"the name {name!r} already exists")

    result = dict(front)
    result["name"] = name
    result["description"] = description
    result["audience"] = audience
    if audience == "worker":
        result["stages"] = _worker_stages(front.get("stages"))

    refused = _credential(text, secrets)
    if refused is not None:
        raise SkillError(refused)

    # The body is model-authored text the Planner reads back, so it is
    # scanned before it is returned. So is the whole
    # document, because the document is what is stored and approved, and its
    # hash must cover the bytes a caller files. Only the
    # invisible characters move; the front matter is still the document's
    # parsed keys, and the flags come back beside the cleaned text as a
    # report — never a refusal.
    cleaned, _body_flags = textscan.scan(body)
    stored, flags = textscan.scan(text)

    result["body"] = cleaned
    result["text"] = stored
    result["flags"] = flags
    result["sha256"] = sha256(stored)
    result["bytes"] = len(stored.encode("utf-8"))
    return result


def reserved_names(root) -> set[str]:
    """The name of every skill under ``root``, read from its front matter.

    The Planner's runtime discovers ``<root>/<dir>/SKILL.md`` and every
    top-level ``<root>/<name>.md``, so both are read. A file that cannot be
    read or carries no name is skipped: this is a name-clash check, never a
    validator, and one stray file must not fail every proposal.
    """
    root = Path(root)
    names: set[str] = set()
    if not root.is_dir():
        return names

    candidates = [entry / "SKILL.md" for entry in sorted(root.iterdir())
                  if entry.is_dir()]
    candidates += [entry for entry in sorted(root.glob("*.md")) if entry.is_file()]
    for path in candidates:
        try:
            front, _body = parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SkillError):
            continue
        name = front.get("name")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return names


def sha256(text: str) -> str:
    """hashlib's hex digest of the text's UTF-8 bytes — the recorded hash."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _required_text(front: dict, key: str) -> str:
    """A required, non-empty front matter string, or a refusal naming it."""
    value = front.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SkillError(f"{key} is required in the front matter")
    return value.strip()


def _worker_stages(value) -> list[str]:
    """A Worker skill's ``stages``: a non-empty subset of the Stage types."""
    if not isinstance(value, list) or not value:
        raise SkillError("a worker skill needs a non-empty stages list")
    stages: list[str] = []
    for stage in value:
        if not isinstance(stage, str) or stage not in WORKER_STAGES:
            raise SkillError(
                f"unknown stage {stage!r}: the stages are"
                f" {', '.join(WORKER_STAGES)}")
        stages.append(stage)
    return stages


def _credential(text: str, secrets) -> str | None:
    """The refusal message for credential-shaped text or a secret, or None.

    The credential patterns are ``agentctl/debuglog.py``'s own — the private
    name is deliberate, so the sink's redaction and this refusal can never
    drift apart — and ``secrets`` is ``config.secret_values()``, passed in
    rather than read here so a caller decides what this process can see.
    """
    for pattern, _replacement in debuglog._PATTERN_REDACTIONS:
        if pattern.search(text):
            return "credential-shaped text is refused in a skill"
    for value in secrets or ():
        if value and value in text:
            return "a configured secret value is refused in a skill"
    return None
