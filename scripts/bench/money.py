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
- **A provider that answers that the account is empty halts the step too.**
  A cap is no use when the account behind it has no money left: every request
  fails, and work that cannot succeed goes on starting. The answer is met
  where it is written — in the key's own usage figure (:class:`AccountEmpty`),
  or in what the product recorded of an endpoint's answer, a Worker's attempt
  or the error that ended a Planner turn (:func:`empty_account`, read by the
  watcher) — and the step is halted with the provider's words, as above:
  nothing spends until `resume`. `resume` reads every figure again and goes
  on when no usage reading says any more that the account is empty; of a
  provider whose account no source reads (Anthropic, counted through the
  `queue` source) it cannot know that, so that account is topped up before
  `resume`. The step can be closed and graded as it stands.

A usage source is named by a word, never by a key:

    openrouter-key:<ENV NAME>[@<env file>]   the key's own usage at the provider
    openrouter-credits:<ENV NAME>[@<env file>]
                                             the usage of the whole account the
                                             key belongs to, every key's
    queue[:<model>,<model>…]                 the tokens the queue recorded for the
                                             run's projects, priced with
                                             config/prices.yaml
    claude-code                              what each Claude Code session of the
                                             run reported for itself

A coding agent alone on a model Claude Code does not know is counted by the
key's own usage (`openrouter-key` or `openrouter-credits`), never by what its
sessions report: Claude Code prices such a model like one of its own. A
session of it that ended because the provider answered that the account is
empty halts the step as well (:func:`empty_session`).

A provider's figure is the sum of its sources. A key is read from the
environment, or from the env file whose path is given, at the moment of each
reading, and is never stored or printed.
"""
from __future__ import annotations

import calendar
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
    """The open step is halted — a figure could not be read, or a provider
    answered that the account has no money left: nothing that spends is done
    until the step is resumed on figures that read."""


class AccountEmpty(Refused):
    """A usage source's provider answered that the account, or the key, has no
    money left. ``usage`` is the figure the same answer gave, so the reading is
    kept like any other."""

    def __init__(self, words: str, usage: Decimal):
        super().__init__(words)
        self.usage = usage


#: The cause a halt records when a provider answered that the account has no
#: money left; a halt without one was made for a figure that could not be read.
EMPTY_CAUSE = "empty account"

#: Where the product writes an endpoint's own answer, by how the text begins: an
#: attempt that failed at the gate `infra` or `config` (agentctl/carry.py), and
#: the error that ended a Planner turn — an endpoint's error status (`HTTP …`)
#: or its refusal of the key (`auth: …`) (agentctl/agent/model.py). Anything else
#: may quote a test or a model, and is never read as a provider's answer.
PROVIDER_ANSWER = ("infra: ", "config: ", "HTTP ", "auth: ")
#: How a provider says that the account, or the key, has no money left, as the
#: product records the answer:
#: - Anthropic, word for word as it answered in the mixed run of 2026-12-17: "Your credit balance is too low to access the Anthropic API";
#: - OpenRouter, by its public error reference (openrouter.ai/docs/api-reference/
#:   errors, read on 2026-12-22): a 402 is "insufficient credits", which the
#:   product writes as `HTTP 402`; a spent budget or key limit is a 403 whose
#:   message begins "Budget limit exceeded" and whose `limit_source` names the
#:   budget.
EMPTY_WORDS = ("credit balance is too low", "http 402", "insufficient credits",
               "budget limit exceeded", "openrouter_key_limit",
               "openrouter_guardrail_budget", "openrouter_workspace_budget")
#: A 402 for money still in flight is a wait, not an empty account: OpenRouter's
#: limits reference (openrouter.ai/docs/api-reference/limits, read on 2026-12-22)
#: names its reason `in_flight_budget_exhausted` and its source
#: `openrouter_in_flight_budget`. The product keeps 300 characters of a body, and
#: an indented body is cut before the source; the reason stands before it.
NOT_EMPTY_WORDS = ("openrouter_in_flight_budget", "in_flight_budget_exhausted")
_QUOTED = 400


def empty_account(text) -> str:
    """The provider's words, on one line, when ``text`` — an attempt's reason,
    or the error that ended a Planner turn — is an endpoint's answer that the
    account has no money left; ``""`` when it is not."""
    said = " ".join(str(text or "").split())
    if not said.startswith(PROVIDER_ANSWER):
        return ""
    lowered = said.lower()
    if any(word in lowered for word in NOT_EMPTY_WORDS) or not any(
            word in lowered for word in EMPTY_WORDS):
        return ""
    return said if len(said) <= _QUOTED else said[:_QUOTED - 1] + "…"


#: How Claude Code writes a provider's answer that the account has no money
#: left, besides the provider's own words above: the kind of error it gives the
#: assistant's last message (`billing_error`, which it gives Anthropic's "Credit
#: balance is too low"), and the status of an error it quotes (`API Error: 402`).
#: Read from Claude Code's own text (version 2.1.311); no transcript of a
#: session that met an empty account was at hand.
SESSION_EMPTY_WORDS = ("billing_error", "api error: 402")


def empty_session(said) -> str:
    """The provider's words, on one line, when a coding agent's session
    ended on an error of the provider's API that says the account, or the key,
    has no money left; ``""`` when it did not. ``said`` is what
    `claude_code.api_error` read from the transcript: only an error the
    session ended with, never what the model wrote."""
    said = " ".join(str(said or "").split())
    lowered = said.lower()
    if not said or any(word in lowered for word in NOT_EMPTY_WORDS) or not any(
            word in lowered for word in EMPTY_WORDS + SESSION_EMPTY_WORDS):
        return ""
    return said if len(said) <= _QUOTED else said[:_QUOTED - 1] + "…"


def empty_reason(where: str, said: str) -> str:
    """The reason a halt for an empty account records and the owner reads. The
    provider's words say whether the account's money or a limit is spent (a
    key's own limit, an OpenRouter budget), and the way back names both."""
    return (f"a provider answered that the account has no money left ({where}:"
            f" {said}); the work that would start next could not succeed —"
            f" top the account up, or raise the spent limit or wait until it"
            f" resets, before `resume`")


def _text(value: Decimal) -> str:
    return format(value, "f")


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _epoch(stamp: str) -> float:
    """A stamp of :func:`_stamp` as seconds since the epoch."""
    return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))


# --- the usage sources ---------------------------------------------------------------------

#: The sources that read a key's figure at OpenRouter: the key's own usage, and
#: the usage of the account it belongs to. Either is how the money of a coding
#: agent alone on a model Claude Code does not know is counted.
KEY_SOURCES = ("openrouter-key", "openrouter-credits")


def source_kind(spec: str) -> str:
    """The kind of a source's word: what stands before its first colon."""
    return str(spec or "").partition(":")[0]


def parse_source(spec: str) -> dict:
    """A source's word as a mapping; a refusal for anything else."""
    kind, _, rest = (spec or "").partition(":")
    if kind in KEY_SOURCES:
        name, _, path = rest.partition("@")
        if _ENV_NAME.match(name):
            return {"kind": kind, "env": name, "file": path}
    elif kind == "queue":
        return {"kind": kind, "models": [model for model in rest.split(",") if model]}
    elif kind == "claude-code" and not rest:
        return {"kind": kind}
    raise Refused(
        f"{spec!r} is not a usage source: write openrouter-key:<ENV NAME>[@<env"
        f" file>], openrouter-credits:<ENV NAME>[@<env file>], queue[:<model>,…]"
        f" or claude-code — the name of a variable, never a key")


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


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _nothing_left(data: dict) -> str:
    """What the key's own answer says is left, when that is nothing; or "".

    `limit_remaining` is what is left of the key's own limit — the benchmark
    runs on OpenRouter of 2026-12-20 read it as 24.56 of a weekly 50 USD — and
    `effective_budget.remaining_usd` what is left of the budget that blocks the
    key first; at zero or below OpenRouter refuses the key's requests.
    """
    budget = data.get("effective_budget")
    for value, of in ((data.get("limit_remaining"), "its limit"),
                      ((budget if isinstance(budget, dict) else {}).get(
                          "remaining_usd"), "its budget")):
        if _number(value) and value <= 0:
            limit = data.get("limit")
            reset = data.get("limit_reset")
            more = (f" of {_text(Decimal(str(limit)))} USD" if of == "its limit"
                    and _number(limit) else "") + (
                f", reset {reset}" if of == "its limit" and isinstance(reset, str)
                else "")
            return f"{_text(Decimal(str(value)))} USD left of {of}{more}"
    return ""


def openrouter_key(env: str, path: str = "", *, fetch=_fetch, environ=None,
                   base: str | None = None) -> Callable[[], Decimal]:
    """The usage of one OpenRouter key in USD, as OpenRouter itself counts it.

    When the same answer says that nothing is left of the key's limit or
    budget, the reading raises :class:`AccountEmpty` with the figure.
    """
    import os

    def read() -> Decimal:
        key = _key(env, path, os.environ if environ is None else environ)
        address = (base or catalog_base("openrouter")).rstrip("/") + "/key"
        answer = fetch(address, {"Authorization": "Bearer " + key})
        data = (answer or {}).get("data") or {}
        usage = data.get("usage") if isinstance(data, dict) else None
        if not _number(usage):
            raise Refused("the usage endpoint's answer holds no usage figure")
        figure = Decimal(str(usage))
        left = _nothing_left(data)
        if left:
            raise AccountEmpty(f"OpenRouter answers that the key {env} has {left}",
                               figure)
        return figure

    return read


def openrouter_credits(env: str, path: str = "", *, fetch=_fetch, environ=None,
                       base: str | None = None) -> Callable[[], Decimal]:
    """The usage of the whole OpenRouter account a key belongs to, in USD.

    The account's credit route answers the credits bought and the usage of
    every key of the account. Its rise over a step is therefore at least what
    the run's key spent, and never less. When the usage has reached the
    credits, the reading raises :class:`AccountEmpty` with the figure: the
    key's own route answers the key's limit, not the account's money.
    """
    import os

    def read() -> Decimal:
        key = _key(env, path, os.environ if environ is None else environ)
        address = (base or catalog_base("openrouter")).rstrip("/") + "/credits"
        data = (fetch(address, {"Authorization": "Bearer " + key}) or {}).get("data")
        data = data if isinstance(data, dict) else {}
        usage, credits = data.get("total_usage"), data.get("total_credits")
        if not (_number(usage) and _number(credits)):
            raise Refused("the credit endpoint's answer holds no usage and credit"
                          " figures")
        figure = Decimal(str(usage))
        left = Decimal(str(credits)) - figure
        if left <= 0:
            raise AccountEmpty(f"OpenRouter answers that the account of the key"
                               f" {env} has {_text(left)} USD of its credits left",
                               figure)
        return figure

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

    def _read(self, sources: dict) -> tuple[dict, list]:
        """Every provider's figure, and what a provider answered of an account
        with no money left (``"<provider>: <its words>"``), which the same
        answer's figure does not hide."""
        figures, empty = {}, []
        for provider, specs in sources.items():
            total = ZERO
            for spec in specs:
                try:
                    total += self.resolve(spec)()
                except AccountEmpty as said:
                    total += said.usage
                    empty.append(f"{provider}: {said}")
            figures[provider] = total
        return figures, empty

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
            kinds = {source_kind(spec) for spec in sources[provider]}
            if set(KEY_SOURCES) <= kinds:
                raise Refused(
                    f"the sources of {provider} read both the key's and the"
                    f" account's usage: the account's holds the key's, and the"
                    f" figure, their sum, would count it twice — name one")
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
        before, empty = self._read({provider: sources[provider] for provider in caps})
        if empty:
            raise Refused(f"the step is not opened: {'; '.join(empty)} — a step on an"
                          f" account with no money left would start work that cannot"
                          f" succeed")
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
        """Read every figure of the open step, stop it at a cap, and halt it
        when a provider answered that the account has no money left.

        ``{"step", "stopped", "reason", "spent", "empty"}``: ``empty`` holds
        what a provider answered of an empty account, and ``reason`` then says
        why the step is halted. ``where`` — a project, a wave, a Task — is
        written beside the reading.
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
            figures, empty = self._read(step["sources"])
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
        if empty and step["stopped"] is None and not step.get("halted"):
            reason = empty_reason(f"the Money Guard's {when} reading", "; ".join(empty))
            step["halted"] = {"at": _stamp(now), "cause": EMPTY_CAUSE, "reason": reason}
        self._save(doc)
        halted = step.get("halted") or {}
        return {"step": step["name"], "stopped": step["stopped"] is not None,
                "reason": _reason(step) or (halted.get("reason", "") if empty else ""),
                "spent": spent, "empty": empty}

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

    def room_for_session(self, kinds=("claude-code",)) -> Decimal:
        """What a Claude Code session may still spend under the open step.

        It is the cap less what is spent, not narrowed by the cap's
        allowance: each session is held by its own ``max_usd``, which must
        fit in that room before it starts. A step that counts only Claude
        Code sessions may be opened with an allowance of 0.

        A session is read only when it has ended, so before one starts the
        caller compares the most it may spend with this: what is left of the
        cap whose sources count Claude Code sessions — by default those that
        hold the `claude-code` source; ``kinds`` names other kinds of source,
        for an Arm whose money is its key's own usage (:data:`KEY_SOURCES`).
        A step that counts none has no room for one.

        The figure holds no session that still runs. Sessions of one run may
        run side by side, so the caller takes from this room the most that
        every session, Question Round and reviewer's session that runs now
        may still spend, until its result is recorded
        (`claude_code._room`): otherwise each would be let start against the
        same room.
        """
        step = self.step()
        if step is None:
            raise Refused("no paid step is open: every paid step needs a"
                          " recorded go and a cap before anything is spent")
        counting = [provider for provider, specs in step["sources"].items()
                    if any(source_kind(spec) in kinds for spec in specs)]
        if not counting and tuple(kinds) == ("claude-code",):
            raise Refused(
                f"no cap of the open step {step['name']} counts Claude Code"
                f" sessions: give the provider the session spends at a"
                f" `claude-code` source, so that its cost is in a figure and"
                f" under a cap")
        if not counting:
            raise Refused(
                f"no cap of the open step {step['name']} counts the key the"
                f" sessions spend with: give that provider an"
                f" {' or '.join(f'`{kind}`' for kind in kinds)} source, so"
                f" that their cost is in a figure and under a cap")
        spent = self.check("before-session")["spent"]
        return min(Decimal(step["caps"][provider]) - spent[provider]
                   for provider in counting)

    def halt(self, reason: str, cause: str | None = None) -> dict:
        """Mark the open step halted: a figure could not be read, or — with
        ``cause`` :data:`EMPTY_CAUSE` — a provider answered that the account
        has no money left."""
        with self._locked():
            doc = self._load()
            step = doc["steps"][-1] if doc["steps"] else None
            if step is None or step["closed_at"] is not None:
                raise Refused("no paid step is open")
            if not step.get("halted"):
                step["halted"] = {"at": _stamp(self.clock()), "reason": reason}
                if cause:
                    step["halted"]["cause"] = cause
                self._save(doc)
            return step

    def since(self) -> float | None:
        """From when a provider's answer counts for the open step: its opening,
        or its last resume, in seconds since the epoch; None without a step.

        An answer met before it has been halted for already, or belongs to a
        step before this one, and halts nothing again.
        """
        step = self.step()
        if step is None:
            return None
        marks = [step["opened_at"]] + [halt["resumed_at"]
                                       for halt in step.get("halts") or []
                                       if halt.get("resumed_at")]
        return max(_epoch(mark) for mark in marks)

    def resume(self) -> dict:
        """Take a halted step up again, on figures that read under their caps.

        ``{"step", "paused"}``: the projects the halt paused, for the caller
        to set running. A figure that still cannot be read, or a usage reading
        that still answers that the account has no money left, leaves the step
        halted; one at its cap stops the step, and that needs a new go. What a
        provider no usage source reads would answer is not known here: a halt
        for an answer met in the queue is resumed on the figures alone.
        """
        step = self.step()
        if step is None:
            raise Refused("no paid step is open")
        if step["stopped"] is None and not step.get("halted"):
            raise Refused(f"step {step['name']} is not halted")
        if step["stopped"] is None:
            empty = self.check("resume")["empty"]
            if empty:
                raise Refused(f"step {step['name']} stays halted: {'; '.join(empty)}")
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
            # A provider that says the account is empty still gave its figure,
            # and the step is closed on it.
            figures, _empty = self._read(step["sources"])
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
