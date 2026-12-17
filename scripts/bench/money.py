"""money.py — the money guard: a paid step has a go, a cap, and a sum that is checked.

A benchmark that asks real models spends money, and every paid step needs the
owner's go beforehand, with a hard cap named in the request. The guard makes
that part of the harness instead of somebody's memory:

- **A step is opened with its go and its caps.** Who gave the go, when, and
  the cap per provider are written into the run's directory (`money.json`)
  before anything is spent. Without an open step nothing that can spend is
  done.
- **The provider's own usage figure is read** before the step, before every
  action that can spend, after every Task and after the step. Every reading is
  one line of `usage.jsonl`.
- **At the cap the step is stopped — with room for what is in flight.** A
  provider's figure is read after the spending, and a Planner turn or a
  Worker's attempt may still be running when it reaches the cap. So each cap
  has an **allowance**, and the step stops when what is spent plus the
  allowance reaches the cap. The allowance is given at the go per provider,
  or else is :data:`DEFAULT_ALLOWANCE_SHARE` of the cap; the step records it
  and how it was set. The allowance is sized from one recorded checkpoint
  and does not bound a step: a provider that posts its figure later, or in
  larger lumps, can still close a step above its cap. Whoever must never
  exceed a figure opens the step with a cap below it. The guard records where it stopped, refuses every
  further action that can spend, and counts what it refused; the report
  says so, and says in words by how much a closed step overran its cap when
  what was in flight cost more than its allowance. A stopped step is not
  reopened by a figure that falls: a new step needs a new go.
- **A figure that cannot be read refuses spending too.** The guard never
  assumes that nothing was spent. When the watcher cannot read a figure, the
  step is **halted**: marked so, with the reason, and nothing spends until
  `resume` has read every figure again and found it under its cap. A halted
  step can also be closed, with what could not be read written down.

A usage source is named by a word, never by a key:

    openrouter-key:<ENV NAME>[@<env file>]   the key's own usage at the provider
    queue[:<model>,<model>…]                 the tokens the queue recorded for the
                                             run's projects, priced with
                                             config/prices.yaml
    claude-code                              what each Claude Code session of the
                                             run reported for itself

A provider's figure is the sum of its sources. A key is read from the
environment, or from the env file whose path is given, at the moment of each
reading, and is never stored or printed.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from scripts.bench import actions

ZERO = Decimal(0)
#: The allowance for what may be in flight when none is given at the go:
#: 15 % of the cap. It is sized from one record, that of the first paid
#: checkpoint (cap 8 USD): the provider posted its figure in lumps, and the
#: largest rise between two consecutive readings was 0.91 USD — 11.4 % of the
#: cap — besides a Planner turn still in flight when the step stopped, which
#: closed it 0.0458 USD over. 15 % holds that lump with room for what was in
#: flight. It does not bound a step: a provider that posts later, or in larger
#: lumps, can still close a step above its cap. Whoever must never exceed a
#: figure opens the step with a cap below that figure.
DEFAULT_ALLOWANCE_SHARE = Decimal("0.15")
DEFAULT_ALLOWANCE = "default: 15 % of the cap"
GIVEN_ALLOWANCE = "given at the go"
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_READ_TIMEOUT = 30


class Refused(RuntimeError):
    """The guard will not let this happen; one sentence says why."""


class CapReached(Refused):
    """A cap of the open step is reached: nothing more that spends is done."""


class Halted(Refused):
    """The open step is halted because a figure could not be read: nothing
    that spends is done until the step is resumed on a figure that reads."""


def _text(value: Decimal) -> str:
    return format(value, "f")


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


# --- the usage sources ---------------------------------------------------------------------


def parse_source(spec: str) -> dict:
    """A source's word as a mapping; a refusal for anything else."""
    kind, _, rest = (spec or "").partition(":")
    if kind == "openrouter-key":
        name, _, path = rest.partition("@")
        if _ENV_NAME.match(name):
            return {"kind": kind, "env": name, "file": path}
    elif kind == "queue":
        return {"kind": kind, "models": [model for model in rest.split(",") if model]}
    elif kind == "claude-code" and not rest:
        return {"kind": kind}
    raise Refused(
        f"{spec!r} is not a usage source: write openrouter-key:<ENV NAME>[@<env"
        f" file>], queue[:<model>,…] or claude-code — the name of a variable,"
        f" never a key")


def catalog_base(provider: str) -> str:
    """A provider's public address, from the committed provider catalog."""
    from agentctl import endpoints

    root = Path(__file__).resolve().parent.parent.parent
    catalog = endpoints.load_catalog(root / "config" / "providers.yaml")
    found = catalog.get(provider)
    if found is None or not getattr(found, "base_url", ""):
        raise Refused(f"the provider catalog names no address for {provider}")
    return found.base_url


def _fetch(url: str, headers: dict) -> dict:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_READ_TIMEOUT) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as error:
        raise Refused(f"the usage endpoint answered HTTP {error.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise Refused(f"the usage endpoint could not be read"
                      f" ({type(error).__name__})") from None


def _key(name: str, path: str, environ) -> str:
    value = (environ.get(name) or "").strip()
    if not value and path:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            left, _, right = line.partition("=")
            if left.strip() == name:
                value = right.strip().strip("'\"")
    if not value:
        where = f" and {path} does not set it" if path else ""
        raise Refused(f"{name} is not set in the environment{where}")
    return value


def openrouter_key(env: str, path: str = "", *, fetch=_fetch, environ=None,
                   base: str | None = None) -> Callable[[], Decimal]:
    """The usage of one OpenRouter key in USD, as OpenRouter itself counts it."""
    import os

    def read() -> Decimal:
        key = _key(env, path, os.environ if environ is None else environ)
        address = (base or catalog_base("openrouter")).rstrip("/") + "/key"
        answer = fetch(address, {"Authorization": "Bearer " + key})
        usage = ((answer or {}).get("data") or {}).get("usage")
        if isinstance(usage, bool) or not isinstance(usage, (int, float)):
            raise Refused("the usage endpoint's answer holds no usage figure")
        return Decimal(str(usage))

    return read


def queue_priced(models, *, spent) -> Callable[[], Decimal]:
    """What the queue's recorded tokens cost, for the run's projects.

    ``spent(models)`` answers ``{"usd", "unpriced"}`` for the Tasks and the
    Planner sessions of the run's projects, counting only ``models`` when the
    list names any. A model without a price is a refusal: its tokens were
    spent, and a guard that counted them as nothing would be blind.
    """
    wanted = list(models)

    def read() -> Decimal:
        counted = spent(wanted)
        if counted.get("unpriced"):
            raise Refused(
                "config/prices.yaml names no price for "
                + ", ".join(str(model) for model in counted["unpriced"])
                + " — the guard cannot count what it cannot price")
        return Decimal(str(counted["usd"]))

    return read


def claude_code_reported(directory: Path) -> Callable[[], Decimal]:
    """The sum of what the run's Claude Code sessions reported for themselves."""
    def read() -> Decimal:
        total = ZERO
        for path in sorted(Path(directory).glob("*.json")):
            try:
                reported = json.loads(path.read_text(encoding="utf-8")).get(
                    "reported_usd")
                total += Decimal(str(reported))
            except (ValueError, InvalidOperation, AttributeError):
                raise Refused(f"{path.name} reports no cost for its session —"
                              f" the guard cannot count it") from None
        return total

    return read


# --- the readings ---------------------------------------------------------------------------


def readings(path: Path) -> list[dict]:
    """Every line of `usage.jsonl`; an absent file is empty."""
    path = Path(path)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def plan_delta(lines, project: str, wave: int) -> dict:
    """What a provider's figure rose by between a plan's first and last reading.

    It is the plan's cost only when nothing else ran in between: the report
    says so beside the number.
    """
    found: dict = {}
    for line in lines:
        if (line.get("project") != project or line.get("wave") != wave
                or "usage" not in line):
            continue
        usage = Decimal(line["usage"])
        first, _last = found.get(line["provider"], (usage, usage))
        found[line["provider"]] = (first, usage)
    return {provider: last - first for provider, (first, last) in found.items()}


# --- the guard ------------------------------------------------------------------------------


class Guard:
    """The steps of one run, their caps, and the readings.

    ``resolve(spec)`` turns a source's word into a function that reads its
    figure; a test hands in a fake, the run hands in the real sources.
    """

    def __init__(self, path: Path, usage_log: Path, *, resolve, clock=time.time):
        self.path, self.usage_log = Path(path), Path(usage_log)
        self.resolve, self.clock = resolve, clock

    # the file

    def _load(self) -> dict:
        if not self.path.is_file():
            return {"steps": []}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, doc: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n",
                             encoding="utf-8")

    @contextlib.contextmanager
    def _locked(self):
        """One command at a time reads, decides and writes the file: two
        commands of one run may be started side by side."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.path) + ".lock", "w", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def step(self) -> dict | None:
        """The open step, or None."""
        steps = self._load()["steps"]
        return steps[-1] if steps and steps[-1]["closed_at"] is None else None

    def summary(self) -> list[dict]:
        """Every step of the run, for the report."""
        return self._load()["steps"]

    # the readings

    def _read(self, sources: dict) -> dict:
        figures = {}
        for provider, specs in sources.items():
            figures[provider] = sum((self.resolve(spec)() for spec in specs), ZERO)
        return figures

    def _note(self, line: dict) -> None:
        self.usage_log.parent.mkdir(parents=True, exist_ok=True)
        with self.usage_log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(line, ensure_ascii=False) + "\n")

    # the step

    def open_step(self, name: str, *, by: str, at: str, caps: dict, sources: dict,
                  note: str = "", allowances: dict | None = None) -> dict:
        """Record the go, the caps and their allowances, read every figure,
        and open the step."""
        with self._locked():
            return self._open_step(name, by=by, at=at, caps=caps,
                                   sources=sources, note=note,
                                   allowances=allowances or {})

    def _open_step(self, name: str, *, by: str, at: str, caps: dict, sources: dict,
                   note: str = "", allowances: dict) -> dict:
        doc = self._load()
        if doc["steps"] and doc["steps"][-1]["closed_at"] is None:
            raise Refused(f"step {doc['steps'][-1]['name']} is open: close it"
                          f" before the next one starts")
        if not (name or "").strip():
            raise Refused("a step has a name")
        if not (by or "").strip():
            raise Refused("a paid step records who gave the go")
        if not (at or "").strip():
            raise Refused("a paid step records when the go was given")
        if not caps:
            raise Refused("a paid step has a cap per provider")
        for provider, cap in caps.items():
            if not isinstance(cap, Decimal) or cap <= 0:
                raise Refused(f"the cap for {provider} is an amount above 0")
            if not sources.get(provider):
                raise Refused(f"there is no usage source for {provider}: a cap"
                              f" nobody can check is no cap")
        for provider in sources:
            if provider not in caps:
                raise Refused(f"there is no cap for {provider}")
        kept, how = {}, {}
        for provider, allowance in allowances.items():
            if provider not in caps:
                raise Refused(f"there is no cap for {provider}: an allowance is"
                              f" room under a cap")
            if not isinstance(allowance, Decimal) or allowance < 0:
                raise Refused(f"the allowance for {provider} is an amount of 0 or"
                              f" more")
            if allowance >= caps[provider]:
                raise Refused(f"the allowance for {provider} is below the cap: one"
                              f" at the cap would stop the step before it starts")
        for provider, cap in caps.items():
            if provider in allowances:
                kept[provider], how[provider] = allowances[provider], GIVEN_ALLOWANCE
            else:
                kept[provider] = cap * DEFAULT_ALLOWANCE_SHARE
                how[provider] = DEFAULT_ALLOWANCE
        now = self.clock()
        before = self._read({provider: sources[provider] for provider in caps})
        step = {"name": name.strip(),
                "go": {"by": by.strip(), "at": at.strip(), "note": note},
                "caps": {provider: _text(cap) for provider, cap in caps.items()},
                "allowances": {provider: _text(kept[provider]) for provider in caps},
                "allowance_set": {provider: how[provider] for provider in caps},
                "sources": {provider: list(sources[provider]) for provider in caps},
                "opened_at": _stamp(now),
                "before": {provider: _text(figure)
                           for provider, figure in before.items()},
                "after": None, "spent": None, "closed_at": None,
                "stopped": None, "halted": None, "halts": [], "refused": [],
                "paused": []}
        doc["steps"].append(step)
        self._save(doc)
        for provider, figure in before.items():
            self._note({"at": _stamp(now), "step": step["name"],
                        "when": "before-step", "provider": provider,
                        "usage": _text(figure), "spent": "0",
                        "cap": step["caps"][provider]})
        return step

    def check(self, when: str, **where) -> dict:
        """Read every figure of the open step and stop it at a cap.

        ``{"step", "stopped", "reason", "spent"}``. ``where`` — a project, a
        wave, a Task — is written beside the reading.
        """
        with self._locked():
            return self._check(when, **where)

    def _check(self, when: str, **where) -> dict:
        doc = self._load()
        step = doc["steps"][-1] if doc["steps"] else None
        if step is None or step["closed_at"] is not None:
            raise Refused("no paid step is open: every paid step needs a"
                          " recorded go and a cap before anything is spent")
        now = self.clock()
        try:
            figures = self._read(step["sources"])
        except Refused as blind:
            self._note({"at": _stamp(now), "step": step["name"], "when": when,
                        "error": str(blind), **where})
            raise
        spent = {}
        for provider, figure in figures.items():
            spent[provider] = figure - Decimal(step["before"][provider])
            self._note({"at": _stamp(now), "step": step["name"], "when": when,
                        "provider": provider, "usage": _text(figure),
                        "spent": _text(spent[provider]),
                        "cap": step["caps"][provider], **where})
            allowance = allowance_of(step, provider)
            if step["stopped"] is None and spent[provider] + allowance >= Decimal(
                    step["caps"][provider]):
                step["stopped"] = {"provider": provider,
                                   "spent": _text(spent[provider]),
                                   "cap": step["caps"][provider],
                                   "allowance": _text(allowance),
                                   "at": _stamp(now), "when": when}
        self._save(doc)
        return {"step": step["name"], "stopped": step["stopped"] is not None,
                "reason": _reason(step), "spent": spent}

    def allow(self, kind: str, **where) -> None:
        """Let an action that can spend go ahead, or refuse it."""
        if kind not in actions.SPENDING:
            return
        step = self.step()
        if step is None:
            raise Refused("no paid step is open: every paid step needs a"
                          " recorded go and a cap before anything is spent")
        if step["stopped"] is None and not step.get("halted"):
            self.check("before-action", **where)
            step = self.step()
        if step["stopped"] is not None or step.get("halted"):
            with self._locked():
                doc = self._load()
                doc["steps"][-1]["refused"].append({"at": _stamp(self.clock()),
                                                    "kind": kind})
                self._save(doc)
            if step["stopped"] is not None:
                raise CapReached(_reason(step))
            raise Halted(
                f"step {step['name']} is halted — {step['halted']['reason']} —"
                f" and nothing that can spend is done: `resume` reads the figures"
                f" again and, when they read under their caps, goes on")

    def room_for_session(self) -> Decimal:
        """What a Claude Code session may still spend under the open step.

        It is the cap less what is spent, not narrowed by the cap's
        allowance: each session is held by its own ``max_usd``, which must
        fit in that room before it starts. A step that counts only Claude
        Code sessions may be opened with an allowance of 0.

        A session is read only when it has ended, so before one starts the
        caller compares the most it may spend with this: what is left of the
        cap whose sources count Claude Code sessions. A step that counts none
        has no room for one.
        """
        step = self.step()
        if step is None:
            raise Refused("no paid step is open: every paid step needs a"
                          " recorded go and a cap before anything is spent")
        counting = [provider for provider, specs in step["sources"].items()
                    if "claude-code" in specs]
        if not counting:
            raise Refused(
                f"no cap of the open step {step['name']} counts Claude Code"
                f" sessions: give the provider the session spends at a"
                f" `claude-code` source, so that its cost is in a figure and"
                f" under a cap")
        spent = self.check("before-session")["spent"]
        return min(Decimal(step["caps"][provider]) - spent[provider]
                   for provider in counting)

    def halt(self, reason: str) -> dict:
        """Mark the open step halted: a figure could not be read."""
        with self._locked():
            doc = self._load()
            step = doc["steps"][-1] if doc["steps"] else None
            if step is None or step["closed_at"] is not None:
                raise Refused("no paid step is open")
            if not step.get("halted"):
                step["halted"] = {"at": _stamp(self.clock()), "reason": reason}
                self._save(doc)
            return step

    def resume(self) -> dict:
        """Take a halted step up again, on figures that read under their caps.

        ``{"step", "paused"}``: the projects the halt paused, for the caller
        to set running. A figure that still cannot be read leaves the step
        halted; one at its cap stops the step, and that needs a new go.
        """
        step = self.step()
        if step is None:
            raise Refused("no paid step is open")
        if step["stopped"] is None and not step.get("halted"):
            raise Refused(f"step {step['name']} is not halted")
        if step["stopped"] is None:
            self.check("resume")
            step = self.step()
        if step["stopped"] is not None:
            raise CapReached(_reason(step))
        with self._locked():
            doc = self._load()
            step = doc["steps"][-1]
            paused, step["paused"] = step.get("paused") or [], []
            step.setdefault("halts", []).append(
                {**step["halted"], "resumed_at": _stamp(self.clock())})
            step["halted"] = None
            self._save(doc)
        return {"step": step["name"], "paused": paused}

    def paused(self, slugs) -> None:
        """Remember the projects the halt paused, so the report can name them."""
        with self._locked():
            doc = self._load()
            if doc["steps"]:
                doc["steps"][-1]["paused"] = sorted(set(slugs))
                self._save(doc)

    def close_step(self) -> dict:
        """Read every figure once more and close the step."""
        with self._locked():
            return self._close_step()

    def _close_step(self) -> dict:
        doc = self._load()
        step = doc["steps"][-1] if doc["steps"] else None
        if step is None or step["closed_at"] is not None:
            raise Refused("no paid step is open")
        now = self.clock()
        try:
            figures = self._read(step["sources"])
        except Refused as blind:
            if not step.get("halted"):
                raise
            # A halted step is closed with what could not be read written
            # down: its projects are paused, and the next step starts on a
            # figure that reads or not at all.
            figures = {}
            step["unread"] = str(blind)
            self._note({"at": _stamp(now), "step": step["name"],
                        "when": "after-step", "error": str(blind)})
        step["after"] = ({provider: _text(figure)
                          for provider, figure in figures.items()} or None)
        step["spent"] = ({provider: _text(figure - Decimal(step["before"][provider]))
                          for provider, figure in figures.items()} or None)
        step["closed_at"] = _stamp(now)
        self._save(doc)
        for provider, figure in figures.items():
            self._note({"at": _stamp(now), "step": step["name"], "when": "after-step",
                        "provider": provider, "usage": _text(figure),
                        "spent": step["spent"][provider],
                        "cap": step["caps"][provider]})
        return step


def allowance_of(step: dict, provider: str) -> Decimal:
    """A cap's allowance; none for a step recorded before allowances existed."""
    return Decimal((step.get("allowances") or {}).get(provider) or "0")


def overrun(step: dict) -> dict:
    """By how much each provider of a closed step spent more than its cap."""
    return {provider: Decimal(amount) - Decimal(step["caps"][provider])
            for provider, amount in sorted((step.get("spent") or {}).items())
            if provider in step["caps"]
            and Decimal(amount) > Decimal(step["caps"][provider])}


def _reason(step: dict) -> str:
    stopped = step.get("stopped")
    if not stopped:
        return ""
    allowance = stopped.get("allowance")
    held = (f", and the allowance of {allowance} USD for what may still be in"
            f" flight" if allowance and Decimal(allowance) else "")
    return (f"the cap of {stopped['cap']} USD for {stopped['provider']} is reached"
            f" in step {step['name']}: {stopped['spent']} USD spent{held} — nothing"
            f" more that can spend is done until a new go with a new cap is"
            f" recorded")
