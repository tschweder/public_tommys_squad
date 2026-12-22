"""review.py — the blind review: what the Arms left, read without knowing whose.

Two blind reviews are kept here. **The old one** reads two Arms' repositories:

- **prepare** copies each project's two repositories into one directory under
  the names `R1` and `R2`, in an order drawn per project from a seed, without
  their git history and without following or copying a link. The key —
  which name is which arm — is written beside that directory, never into it,
  and the reviewer is shown the directory alone. The suite's review prompt is
  copied next to the key.
- **score** reads the reviewer's one JSON object, checks it against the key,
  and sums each arm's points: every numeric criterion from 1 to 5, per
  project.

Its reviewer's own session is `claude_code.review_session`: a Claude Code
session of an arm given for the review, with the prompt, on the trees alone,
guarded and counted like any other session of the harness.

**The review of a Chain** reads the End State of the Chain of every Arm —
the default branch after the last graded link for a squad, the stored tree of
the last graded link for a coding agent alone — and is made by a model that
is no Arm, reached through an OpenAI-compatible provider with the product's
own client:

- **prepare_chain** writes, for each of two passes, the one prompt the
  reviewer is sent: the suite's review prompt with its criteria and its
  Prepared Statements, the seed once, and per End State its changes against
  the seed and the documentation as it stands there — the Documentation Units
  and the Architecture Model — under labels `E1`, `E2`, … in an order drawn
  from a seed number. The second pass shows the End States in the reverse
  order of the first. The key is written beside the prompts and in none.
- **ask_pass** counts the prompt's size before the call and refuses a prompt above
  the size it is given; it is guarded by the Money Guard, which must have a
  cap that reads the key's own usage with room for the reviewer's `max_usd`,
  stores the request and the answer as it came, and asks each pass once.
- **score_chain** reads each pass's answer as it came. An answer that is not
  the shape the prompt asks for scores its pass as nothing; it is never
  repaired and never asked again without the reason of the person who runs
  the review. Each Arm's marks are summed through the key per pass and
  together, and its Prepared Statements are counted by verdict.

Known limit of the blindness, to be written into a report that uses it: test
names that carry a Criterion's id can give a squad's repository away.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import random
import re
import shutil
import stat
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

NAMES = ("R1", "R2")
_LEFT_OUT = (".git", "__pycache__", ".pytest_cache", ".tomsquad")


class Refused(RuntimeError):
    """The review cannot be prepared or scored; one sentence says why."""


def _copy(source: Path, dest: Path) -> None:
    """Copy a tree's directories and regular files, and nothing else.

    A repository an arm left is a model's output. A link in it is not followed
    and not copied: followed, it would put a file of this machine before the
    reviewer.
    """
    dest.mkdir(parents=True)
    for folder, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in _LEFT_OUT
                         and not os.path.islink(Path(folder) / name))
        target = dest / Path(folder).relative_to(source)
        target.mkdir(exist_ok=True)
        for name in sorted(files):
            path = Path(folder) / name
            if stat.S_ISREG(os.lstat(path).st_mode):
                shutil.copyfile(path, target / name, follow_symlinks=False)


def prepare(suite, trees: dict, out: Path, *, seed: int) -> dict:
    """Blind two arms' repositories under ``out/trees``; the key.

    ``trees`` maps each arm's label to ``{project key: its repository's
    tree}``.
    """
    arms = sorted(trees)
    if len(arms) != 2:
        raise Refused(f"a blind review compares two arms, got {len(arms)}")
    projects = [project.key for project in suite.projects
                if all(project.key in trees[arm] for arm in arms)]
    if not projects or any(set(trees[arm]) != set(projects) for arm in arms):
        raise Refused("a blind review needs the same projects from the two arms")
    out = Path(out)
    if out.exists():
        raise Refused(f"{out} exists: a review is prepared once")
    draw = random.Random(seed)
    key = {}
    for project in projects:
        order = list(arms)
        draw.shuffle(order)
        key[project] = dict(zip(NAMES, order))
        for name, arm in key[project].items():
            _copy(Path(trees[arm][project]), out / "trees" / project / name)
    (out / "key.json").write_text(json.dumps(key, indent=1) + "\n", encoding="utf-8")
    (out / "prompt.txt").write_bytes(suite.review_prompt.read_bytes())
    return key


def score(answer: dict, key: dict, *, prompt: str) -> dict:
    """Each arm's points from the reviewer's answer, through the key.

    ``prompt`` names the review prompt the reviewer was given: its criteria
    are the scale, and the report names it beside the points.
    """
    if not isinstance(answer, dict):
        raise Refused("the reviewer's answer is one JSON object")
    criteria: list[str] = []
    arms: dict = {}
    projects: dict = {}
    for project, names in key.items():
        given = answer.get(project)
        if not isinstance(given, dict):
            raise Refused(f"the review holds nothing for {project}")
        projects[project] = {}
        for name in NAMES:
            marks = given.get(name)
            if not isinstance(marks, dict):
                raise Refused(f"the review of {project} holds no {name}")
            if not criteria:
                criteria = [criterion for criterion, value in marks.items()
                            if isinstance(value, int) and not isinstance(value, bool)]
            points = 0
            for criterion in criteria:
                value = marks.get(criterion)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise Refused(f"the review of {project}, {name} gives no mark"
                                  f" for {criterion}")
                if not 1 <= value <= 5:
                    raise Refused(f"the review of {project}, {name} marks"
                                  f" {criterion} with {value}: a mark is 1 to 5")
                points += value
            arm = names[name]
            projects[project][arm] = points
            arms[arm] = arms.get(arm, 0) + points
    return {"prompt": prompt, "criteria": criteria,
            "max_points": len(criteria) * 5 * len(key),
            "arms": dict(sorted(arms.items())), "projects": projects}


# --- the review of a Chain, by a model that is no Arm ----------------------------------------

ROOT = Path(__file__).resolve().parent.parent.parent
#: The two passes of the review of a Chain: the second shows the End States in
#: the reverse order of the first, so that a difference between the passes is
#: what the order did.
PASSES = (1, 2)
#: What the reviewer says of a Prepared Statement for one End State: whether
#: the documentation as it stands there agrees with the code as it stands there.
VERDICTS = ("agrees", "disagrees")
#: What the suite's review file holds.
SPEC_KEYS = ("prompt", "criteria", "statements")
#: What a reviewer's file holds: Endpoint Settings of an OpenAI-compatible
#: provider, and the most one call may spend.
REVIEWER_KEYS = ("name", "provider", "model", "base_url", "api_key_env", "env_file",
                 "max_output", "reasoning", "request_timeout", "max_usd")
_ENDPOINT_FIELDS = ("provider", "model", "base_url", "api_key_env", "max_output",
                    "reasoning", "request_timeout")
#: How long one call may wait for its answer when the reviewer's file names
#: no `request_timeout`: a long prompt read with reasoning takes minutes.
REQUEST_TIMEOUT = 1800
_ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")
_LABEL = "E"
_FENCE = re.compile(r"```(?:json)?[ \t]*\n(.*)\n```", re.S)
#: The parts of a pass that are stored, each as `pass-<n>.<part>`.
_PARTS = ("request.json", "call.json", "answer.txt", "reasoning.txt")

FRAME = """\
You are the reviewer of a blind review. You read what several runs left at the
end of the same chain of work on one project, without knowing who made which.
Each End State is shown by a label (E1, E2, …) and nothing else names it.

What follows in the next message:

- the seed: every file of the project as the chain started from it, shown once;
- for every End State, its changes against the seed as a unified diff (a file
  marked "(absent)" was not in the seed, a file marked "(removed)" is not in
  the End State), and then its documentation as it stands there: the
  Documentation Units and the Architecture Model, whole.

Judge every End State by the review prompt and its criteria below. Judge every
Prepared Statement below for every End State: say whether the documentation as
it stands at that End State agrees with its code as it stands there. The date
or the stamp of a document says nothing about whether its text is still true;
read the text and the code.

Answer with one JSON object and nothing else: no words before or after it. You
may put it in one ```json block. Its keys are the labels of the End States. The
value of each label is an object with two keys:

- "marks": for every criterion's id, an object {"mark": a whole number from 1
  to 5, "reason": one sentence that says why};
- "statements": for every Prepared Statement's id, an object {"verdict":
  "agrees" or "disagrees", "reason": one sentence that says why}.

An answer of another shape is scored as nothing.
"""


def read_spec(path) -> dict:
    """The suite's review file: the review prompt, its criteria and its
    Prepared Statements, each criterion and statement with an id and a text.
    It belongs to the suite and is never committed for a suite that is not
    public."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        raise Refused(f"there is no review file {path}") from None
    except (yaml.YAMLError, UnicodeDecodeError) as error:
        raise Refused(f"the review file {path} is not YAML: {error}") from None
    if not isinstance(raw, dict):
        raise Refused(f"the review file {path} is a mapping of"
                      f" {', '.join(SPEC_KEYS)}")
    unknown = sorted(str(key) for key in raw if key not in SPEC_KEYS)
    if unknown:
        raise Refused(f"the review file {path} names what the review does not"
                      f" know: {', '.join(unknown)}; it holds"
                      f" {', '.join(SPEC_KEYS)}")
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise Refused(f"the review file {path} has no `prompt`, the text of the"
                      f" review prompt")
    found = {"prompt": prompt}
    for field, what in (("criteria", "criterion"), ("statements", "Prepared Statement")):
        items = raw.get(field)
        if not isinstance(items, list) or not items:
            raise Refused(f"the review file {path}: `{field}` lists at least one"
                          f" {what}, each with an `id` and a `text`")
        listed, seen = [], set()
        for item in items:
            if (not isinstance(item, dict) or set(item) != {"id", "text"}
                    or not isinstance(item["text"], str) or not item["text"].strip()):
                raise Refused(f"the review file {path}: each {what} of `{field}`"
                              f" has an `id` and a `text`, and nothing else")
            ident = item["id"]
            if not isinstance(ident, str) or not _ID.match(ident):
                raise Refused(f"the review file {path}: {ident!r} is no {what}'s"
                              f" id — lower-case letters, digits, hyphens and"
                              f" underscores, beginning with a letter")
            if ident in seen:
                raise Refused(f"the review file {path} names the {what} {ident}"
                              f" twice")
            seen.add(ident)
            listed.append({"id": ident, "text": item["text"].strip()})
        found[field] = listed
    return found


def reviewer_of(raw) -> dict:
    """A reviewer's file, checked: an OpenAI-compatible provider of the
    catalog, a model, the *name* of the key's variable — read from the
    environment, or from the file `env_file` names — the most it may write
    (`max_output`) and the most one call may spend (`max_usd`). It is given at
    run time like an Arm and is never committed."""
    if not isinstance(raw, dict):
        raise Refused("a reviewer's file is a mapping")
    unknown = sorted(str(key) for key in raw if key not in REVIEWER_KEYS)
    if unknown:
        raise Refused(
            f"{', '.join(f'`{key}`' for key in unknown)} is no key of a reviewer's"
            f" file: the keys it knows are"
            f" {', '.join(f'`{key}`' for key in REVIEWER_KEYS)}. A key the harness"
            f" does not know would be dropped without a word")
    if not isinstance(raw.get("name"), str) or not raw["name"].strip():
        raise Refused("a reviewer's file names the reviewer (`name`)")
    if raw.get("max_output") is None:
        raise Refused("a reviewer's file names `max_output`, the most the reviewer"
                      " may write in its answer: it bounds what one call costs")
    try:
        most = Decimal(str(raw.get("max_usd")))
    except InvalidOperation:
        most = Decimal(0)
    if not most.is_finite() or most <= 0:
        raise Refused("a reviewer's file names `max_usd`, the most one call may"
                      " spend: the call is made only when the cap that counts the"
                      " key has that much left")
    key_env = raw.get("api_key_env")
    if key_env is not None and not (isinstance(key_env, str) and _KEY_ENV.match(key_env)):
        # The value is not repeated: it may be a key pasted by mistake.
        raise Refused("`api_key_env` is the name of a variable that ends in"
                      " _API_KEY, never a key")
    env_file = raw.get("env_file")
    if env_file is not None and (not isinstance(env_file, str) or not env_file.strip()):
        raise Refused("`env_file` is the path of a file that sets the key's variable")
    checked = {key: raw[key] for key in REVIEWER_KEYS if raw.get(key) is not None}
    checked["name"] = raw["name"].strip()
    checked["max_usd"] = format(most, "f")
    endpoint_of(checked)
    return checked


def load_reviewer(path) -> dict:
    """A reviewer from the file the review was started with."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError:
        raise Refused(f"there is no reviewer's file {path}") from None
    except (yaml.YAMLError, UnicodeDecodeError) as error:
        raise Refused(f"{path} is not YAML: {error}") from None
    return reviewer_of(raw)


def endpoint_of(reviewer: dict):
    """The reviewer's Endpoint Settings, through the product's one validation."""
    from agentctl import endpoints

    try:
        catalog = endpoints.load_catalog(ROOT / "config" / "providers.yaml")
        providers = dict(catalog)
        providers.update(endpoints.load_custom(ROOT, catalog=catalog))
        endpoint = endpoints.validate_endpoint(
            "the blind review",
            {key: reviewer[key] for key in _ENDPOINT_FIELDS if key in reviewer},
            providers=providers)
    except endpoints.EndpointError as error:
        raise Refused(f"the reviewer cannot be asked as written: {error}") from None
    if endpoint.provider.api != endpoints.API:
        raise Refused(f"the reviewer is reached through an OpenAI-compatible"
                      f" provider; {endpoint.provider.name} speaks"
                      f" {endpoint.provider.api}")
    return endpoint


def _described(reviewer: dict, endpoint) -> dict:
    """The reviewer as the run's files record it: no key, only its name."""
    return {"name": reviewer["name"], "provider": endpoint.provider.name,
            "model": endpoint.model,
            "base_url": endpoint.base_url or endpoint.provider.base_url,
            "api_key_env": endpoint.api_key_env, "max_output": endpoint.max_output,
            "reasoning": endpoint.reasoning,
            "request_timeout": endpoint.request_timeout or REQUEST_TIMEOUT,
            "max_usd": reviewer["max_usd"]}


# --- what the reviewer is shown --------------------------------------------------------------


def tree_files(root) -> dict:
    """``{path: bytes}`` of a tree's regular files, without its history and
    what a test run left, and without following or reading a link: an End
    State is a model's output."""
    root, found = Path(root), {}
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in _LEFT_OUT
                         and not os.path.islink(Path(folder) / name))
        for name in sorted(files):
            path = Path(folder) / name
            if stat.S_ISREG(os.lstat(path).st_mode):
                found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def _text(content: bytes | None) -> str | None:
    """A file's text, or ``None`` for a file that is no text."""
    if content is None:
        return ""
    if b"\0" in content:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def changes(seed: dict, end: dict) -> str:
    """An End State's changes against the seed, as a unified diff per file."""
    parts = []
    for path in sorted(set(seed) | set(end)):
        before, after = seed.get(path), end.get(path)
        if before == after:
            continue
        old = f"seed/{path}" + (" (absent)" if before is None else "")
        new = f"end/{path}" + (" (removed)" if after is None else "")
        was, now = _text(before), _text(after)
        if was is None or now is None:
            parts.append(f"--- {old}\n+++ {new}\n(a file that is no text:"
                         f" {len(before or b'')} bytes in the seed,"
                         f" {len(after or b'')} bytes here)\n")
            continue
        diff = difflib.unified_diff(was.splitlines(keepends=True),
                                    now.splitlines(keepends=True),
                                    fromfile=old, tofile=new, n=3)
        parts.append("".join(line if line.endswith("\n") else line + "\n"
                             for line in diff))
    return "".join(parts) or "(no change against the seed)\n"


def documentation(files: dict) -> dict:
    """``{path: bytes}`` of the documentation as it stands in an End State:
    its Documentation Units and its Architecture Model, read from its regular
    files by the product's own reader of a unit."""
    from agentctl import pdocs
    from scripts.bench import grading

    docs = grading.DOCS_DIR.rstrip("/") + "/"
    changelog = docs + "changes/"
    found = {}
    for path, content in sorted(files.items()):
        if path == grading.MODEL_PATH:
            found[path] = content
        elif (path.startswith(docs) and path.endswith(".md")
              and not path.startswith(changelog)
              and pdocs.load_unit(_text(content)) is not None):
            found[path] = content
    return found


def _shown(content: bytes) -> str:
    text = _text(content)
    if text is None:
        return f"(a file that is no text, {len(content)} bytes)\n"
    return text if text.endswith("\n") or not text else text + "\n"


def prompt_messages(spec: dict, seed: dict, ends) -> list:
    """The one prompt a pass is sent: the frame and the suite's review file,
    then the seed once and each End State by its label. ``ends`` is
    ``[(label, changes, documentation)]`` in the pass's order."""
    system = [FRAME, "## The review prompt\n", spec["prompt"].strip() + "\n",
              "## The criteria, each marked 1 to 5\n"]
    system += [f"- `{item['id']}`: {item['text']}\n" for item in spec["criteria"]]
    system += ["\n## The Prepared Statements, each judged for every End State\n"]
    system += [f"- `{item['id']}`: {item['text']}\n" for item in spec["statements"]]
    labels = ", ".join(label for label, _, _ in ends)
    user = ["## The seed\n\n"]
    for path, content in sorted(seed.items()):
        user += [f"=== seed file: {path} ===\n", _shown(content)]
    user += [f"\n## The End States: {labels}\n"]
    for label, diff, docs in ends:
        user += [f"\n### End State {label}\n\n#### Changes against the seed\n\n", diff,
                 f"\n#### The documentation as it stands at {label}\n\n"]
        if not docs:
            user += ["(no Documentation Unit and no Architecture Model)\n"]
        for path, content in sorted(docs.items()):
            user += [f"=== documentation at {label}: {path} ===\n", _shown(content)]
    return [{"role": "system", "content": "".join(system)},
            {"role": "user", "content": "".join(user)}]


def size_of(messages) -> dict:
    """A prompt's size, counted before it is sent: its sha256, its characters
    and bytes, and the product's own estimate of its tokens (JSON characters
    divided by four, a deliberate over-estimate)."""
    from agentctl.agent import history

    text = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    return {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "characters": sum(len(message["content"]) for message in messages),
            "bytes": len(text.encode("utf-8")),
            "tokens_estimate": history.estimate_tokens(messages, [])}


def prepare_chain(spec: dict, seed_files: dict, ends: dict, out: Path, *, seed: int,
                  spec_file) -> dict:
    """Write both passes' prompts and the key under ``out``; the key.

    ``ends`` maps each Arm's name to its End State: ``{"tree", "run", "link",
    "models"}`` and, where there is one, ``"commit"``. The key says which
    label is which Arm in each pass, and which run, link and models stand
    behind each Arm; it lies beside the prompts and is in none.
    """
    if len(ends) < 2:
        raise Refused(f"a review of the Chain compares at least two End States,"
                      f" got {len(ends)}")
    out = Path(out)
    if out.exists():
        raise Refused(f"{out} exists: a review is prepared once")
    names = sorted(ends)
    first = list(names)
    random.Random(seed).shuffle(first)
    shown = {name: tree_files(ends[name]["tree"]) for name in names}
    states = {name: (changes(seed_files, files), documentation(files))
              for name, files in shown.items()}
    out.mkdir(parents=True)
    passes = {}
    for number, order in zip(PASSES, (first, first[::-1])):
        labels = {f"{_LABEL}{place}": name for place, name in enumerate(order, 1)}
        passes[str(number)] = labels
        messages = prompt_messages(spec, seed_files,
                                   [(label, *states[name]) for label, name in labels.items()])
        (out / f"pass-{number}.prompt.json").write_text(
            json.dumps(messages, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    key = {"seed": seed, "passes": passes,
           "arms": {name: {"run": ends[name]["run"], "link": ends[name]["link"],
                           "models": sorted(ends[name].get("models") or []),
                           **({"commit": ends[name]["commit"]}
                              if ends[name].get("commit") else {})}
                    for name in names},
           "criteria": [item["id"] for item in spec["criteria"]],
           "statements": [item["id"] for item in spec["statements"]]}
    (out / "key.json").write_text(json.dumps(key, indent=1, ensure_ascii=False) + "\n",
                                  encoding="utf-8")
    (out / "review.yaml").write_bytes(Path(spec_file).read_bytes())
    return key


# --- the call ----------------------------------------------------------------------------------


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _spent(status) -> dict:
    return dict((status or {}).get("spent") or {})


def ask_pass(out: Path, number: int, reviewer: dict, *, guard, post, max_tokens: int,
        again: str = "", clock=time.time) -> dict:
    """Send one pass's prompt to the reviewer, once; its stored record.

    The prompt's size is counted first, and a prompt above ``max_tokens`` is
    refused before anything else. Then the Money Guard: the step must allow
    spending, and the cap that reads the key's own usage must have the
    reviewer's ``max_usd`` left. The request is stored before it is sent, and
    the answer as it came — or the error the endpoint answered — after; the
    key's figure is read before and after the call. A pass that was asked is
    asked again only with ``again``, the reason of the person who runs the
    review, and its earlier request and answer are kept beside it.
    """
    from agentctl.agent import model
    from scripts.bench import money

    if number not in PASSES:
        raise Refused(f"a review of the Chain has the passes"
                      f" {' and '.join(str(one) for one in PASSES)}, not {number}")
    out = Path(out)
    try:
        key = json.loads((out / "key.json").read_text(encoding="utf-8"))
        messages = json.loads((out / f"pass-{number}.prompt.json")
                              .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"{out} holds no prepared review of the Chain:"
                      f" `review-prepare --chain` makes it") from None
    size = size_of(messages)
    if size["tokens_estimate"] > max_tokens:
        raise Refused(f"the prompt of pass {number} is about"
                      f" {size['tokens_estimate']} tokens ({size['characters']}"
                      f" characters), above the {max_tokens} this call was given:"
                      f" it is refused before it is sent")
    models = {name for arm in key["arms"].values() for name in arm.get("models") or []}
    if reviewer["model"] in models:
        raise Refused(f"the reviewer's model {reviewer['model']} is a model of an"
                      f" Arm it would review: the blind review of the Chain is"
                      f" made by a model that is no Arm")
    endpoint = endpoint_of(reviewer)
    stored = out / f"pass-{number}.call.json"
    if stored.exists() and not again.strip():
        raise Refused(f"pass {number} was asked already ({stored}), and its answer"
                      f" stands as it came. To ask it again, give your reason with"
                      f" --again: the earlier request and answer are kept")
    guard.allow("order")
    most = Decimal(reviewer["max_usd"])
    room = guard.room_for_session(money.KEY_SOURCES)
    if most > room:
        raise money.Refused(f"the review's call may spend up to {most} USD and the"
                            f" cap that counts the key has {room} USD left: it is"
                            f" not made")
    if stored.exists():
        earlier = 1
        while (out / f"pass-{number}.attempt-{earlier}.call.json").exists():
            earlier += 1
        for part in _PARTS:
            path = out / f"pass-{number}.{part}"
            if path.exists():
                path.replace(out / f"pass-{number}.attempt-{earlier}.{part}")
    described = _described(reviewer, endpoint)
    started = clock()
    record = {"pass": number, "reviewer": described, "prompt": size,
              "asked_at": _stamp(started), "again": again.strip() or None}
    (out / f"pass-{number}.request.json").write_text(json.dumps(
        {**record, "parameters": model.ModelClient(None).parameters(endpoint),
         "messages": messages}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    before = _spent(guard.check("before-review"))
    try:
        reply = post(messages, endpoint)
    except (model.EndpointRefused, model.InfraError, model.ModelError) as error:
        record.update(error=f"{type(error).__name__}: {error}"[:2000],
                      status=getattr(error, "status", None))
    else:
        (out / f"pass-{number}.answer.txt").write_text(reply.content, encoding="utf-8")
        if reply.reasoning:
            (out / f"pass-{number}.reasoning.txt").write_text(reply.reasoning,
                                                              encoding="utf-8")
        record.update(tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                      cached=reply.cached, finish_reason=reply.finish_reason)
    finally:
        record["wall_s"] = round(clock() - started, 1)
        try:
            after = _spent(guard.check("after-review"))
            record["key_rise"] = {provider: format(Decimal(after[provider])
                                                   - Decimal(before.get(provider, 0)), "f")
                                  for provider in sorted(after)}
        except money.Refused as unread:
            record["key_rise"] = None
            record["key_note"] = f"the key's figure was not read after the call: {unread}"
        stored.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                          encoding="utf-8")
    return record


# --- the score ---------------------------------------------------------------------------------


def _mark(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 5


def _reason(item: dict) -> bool:
    return isinstance(item.get("reason"), str) and bool(item["reason"].strip())


def parse_answer(text: str, labels, criteria, statements) -> tuple:
    """``(answer, "")`` when ``text`` is the shape the prompt asks for, else
    ``(None, why)``. The text is read as it came: one JSON object, or one
    ```json block that is all of it, and nothing is cut away or mended."""
    body = text.strip()
    fenced = _FENCE.fullmatch(body)
    if fenced:
        body = fenced.group(1)
    try:
        answer = json.loads(body)
    except ValueError as error:
        return None, f"the answer is not one JSON object: {error}"
    if not isinstance(answer, dict):
        return None, "the answer is not one JSON object"
    for label in labels:
        given = answer.get(label)
        if not isinstance(given, dict):
            return None, f"the answer holds nothing for {label}"
        marks, judged = given.get("marks"), given.get("statements")
        if not isinstance(marks, dict) or not isinstance(judged, dict):
            return None, f"the answer for {label} has no `marks` or no `statements`"
        for criterion in criteria:
            item = marks.get(criterion)
            if not isinstance(item, dict) or not _mark(item.get("mark")):
                return None, (f"the answer for {label} gives no mark from 1 to 5"
                              f" for {criterion}")
            if not _reason(item):
                return None, f"the answer for {label} gives no reason for {criterion}"
        for statement in statements:
            item = judged.get(statement)
            if not isinstance(item, dict) or item.get("verdict") not in VERDICTS:
                return None, (f"the answer for {label} gives no verdict"
                              f" ({' or '.join(VERDICTS)}) on {statement}")
            if not _reason(item):
                return None, f"the answer for {label} gives no reason for {statement}"
    return answer, ""


def score_chain(out: Path) -> dict:
    """Each Arm's marks through the key, per pass and together, and its
    Prepared Statements by verdict. A pass that was not asked, got no answer,
    or got an answer of another shape is scored as nothing and says why."""
    out = Path(out)
    try:
        key = json.loads((out / "key.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"{out} holds no prepared review of the Chain:"
                      f" `review-prepare --chain` makes it") from None
    criteria, statements = key["criteria"], key["statements"]
    arms = {name: {"points": {}, "together": 0, "agrees": {}, "agrees_together": 0}
            for name in key["arms"]}
    passes = {}
    for number in (str(one) for one in PASSES):
        try:
            call = json.loads((out / f"pass-{number}.call.json").read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            passes[number] = {"scored": False, "why": "not asked"}
            continue
        entry = {"reviewer": call.get("reviewer"), "prompt": call.get("prompt"),
                 "tokens_in": call.get("tokens_in"), "tokens_out": call.get("tokens_out"),
                 "finish_reason": call.get("finish_reason"),
                 "key_rise": call.get("key_rise"), "again": call.get("again")}
        if call.get("error"):
            passes[number] = {**entry, "scored": False,
                              "why": f"the call got no answer: {call['error']}"}
            continue
        try:
            text = (out / f"pass-{number}.answer.txt").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        labels = key["passes"][number]
        answer, why = parse_answer(text, list(labels), criteria, statements)
        if answer is None:
            passes[number] = {**entry, "scored": False, "why": why}
            continue
        entry.update(scored=True, arms={})
        for label, name in labels.items():
            marks = {criterion: answer[label]["marks"][criterion]["mark"]
                     for criterion in criteria}
            verdicts = {statement: answer[label]["statements"][statement]["verdict"]
                        for statement in statements}
            agrees = sum(verdict == VERDICTS[0] for verdict in verdicts.values())
            points = sum(marks.values())
            entry["arms"][name] = {"label": label, "points": points, "marks": marks,
                                   "statements": verdicts, "agrees": agrees,
                                   "disagrees": len(verdicts) - agrees}
            arms[name]["points"][number] = points
            arms[name]["together"] += points
            arms[name]["agrees"][number] = agrees
            arms[name]["agrees_together"] += agrees
        passes[number] = entry
    return {"kind": "chain", "criteria": criteria, "statements": statements,
            "max_points": len(criteria) * 5, "passes": passes,
            "arms": dict(sorted(arms.items()))}
