"""arms.py — an arm of a benchmark: a configuration, given at run time.

An arm is one configuration a suite is run under. Which Agent Profile uses
which Endpoint Settings is **data of the run**: it is read from a file the
person who starts the run hands in, stored in the run's `run.json`, and never
written into this repository. What the repository holds is the shapes, which
name no model:

- **mixed** — a strong model for the Planner, the test writers, the
  Cross-check and the reviewer; a cheap one for the implementer, the
  Reporters and every other Worker;
- **all-cheap** — the cheap model everywhere;
- **all-strong** — the strong model everywhere;
- **custom** — the file names every profile itself.

Any shape may name single profiles under `endpoints`, which win: the run of
2026-12-14 was all-cheap with a larger cheap model for the Planner.
`holdout: true` switches the Holdout Suite on for the run's projects.
`docs` and `architecture` (true or false) switch documentation and the
Architecture Model on or off for every project of the run: `create` writes
them into each project file as `docs.enabled` and `architecture.enabled`.
Where the file names neither, the suite's settings decide.

The other kind of arm is **Claude Code alone**: one fresh session per order
(claude_code.py). Its model, image, network and key file are given in the
same way. It runs on a strong model, or on the open model with no squad
around it: Claude Code then reaches the open model through its provider's
Anthropic-compatible address, which the key file sets, and the Arm says
`money: key` — its money is the key's own usage at the provider, never what
Claude Code reports, which prices a model it does not know like one of its
own. Claude Code's own budget limit is then not passed, and the harness holds
`max_usd` itself from the key's figure while a session runs.

    name: all-cheap
    kind: squad
    shape: all-cheap
    cheap:  {provider: <a provider of the catalog>, model: <a model id>}
    strong: {provider: …, model: …}          # mixed and all-strong
    endpoints: {planner: {provider: …, model: …}}
    holdout: false
    docs: true                # leave both out to keep the suite's settings
    architecture: true

    name: claude-code
    kind: claude-code
    model: <a model id>
    image: <the image that holds Claude Code>
    network: <a Docker network that reaches the provider through a proxy>
    proxy: <the proxy's address>
    env_file: <a file in the checkout's bench-results/ that holds this key alone>
    effort: high              # left out: no effort is sent
    max_usd: "3.00"           # required: the most one session may spend, its
                              # Question Round included
    timeout: 3600             # the seconds one session may run, its round included
    tools: Bash,Read,Edit,Write,Glob,Grep
    money: reported           # or `key`: where the sessions' money is read

A value in an arm file is what `PUT /api/endpoints/<profile>` takes: a
provider's name, a model id, the *name* of a key variable — never a key.

Every key of the file is one the harness knows (:data:`SQUAD_KEYS`,
:data:`CLAUDE_CODE_KEYS`), and every profile under `endpoints` is one the
repository ships. Anything else is refused with the keys that are known: a
key dropped without a word would let a run be paid for as one configuration
and run as another.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent

KINDS = ("squad", "claude-code")
SHAPES = ("mixed", "all-cheap", "all-strong", "custom")
PLANNER = "planner"
#: Where the mixed shape puts the strong model: the Planner and every Worker
#: that writes or judges tests.
STRONG_IN_MIXED = ("planner", "testwriter", "testwriter-small",
                   "testwriter-security", "crosscheck", "reviewer")
#: The keys Endpoint Settings may hold (agentctl/endpoints.py, ENDPOINT_KEYS).
ENDPOINT_KEYS = ("provider", "model", "base_url", "api_key_env", "temperature",
                 "reasoning", "context_window", "locality", "max_output",
                 "request_timeout", "briefing")
CLAUDE_CODE_KEYS = ("model", "image", "network", "proxy", "env_file", "effort",
                    "max_usd", "timeout", "tools", "user", "bare", "money")
#: Where the money of a Claude Code Arm is read: what each session reports for
#: itself (the `claude-code` source of the Money Guard), or the key's own usage
#: at the provider, for a model Claude Code does not know and misprices.
MONEY = ("reported", "key")
#: The keys a squad Arm's file may hold.
SQUAD_KEYS = ("name", "kind", "shape", "strong", "cheap", "endpoints", "holdout",
              "docs", "architecture")
#: The two switches a squad Arm may set, each written into every project file
#: of the run as ``<switch>.enabled``; what each switches, in words.
SWITCHES = {"docs": "documentation", "architecture": "the Architecture Model"}
#: How a key variable is named (agentctl/endpoints.py, KEY_ENV_RE).
_KEY_ENV = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")


class ArmError(ValueError):
    """An arm that cannot be run as written; the message names what is wrong."""


def profile_names(root: Path = ROOT / "profiles") -> list[str]:
    """Every Agent Profile the repository ships, the Planner's included."""
    return sorted(path.stem for path in Path(root).glob("*.yaml")
                  if not path.name.startswith("_"))


def _settings(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise ArmError(f"{where} is a mapping with a provider and a model")
    for key in value:
        if key not in ENDPOINT_KEYS:
            raise ArmError(
                f"{where}: `{key}` is no key of Endpoint Settings — a key is"
                f" named by its variable (`api_key_env`), never written here")
    for key in ("provider", "model"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ArmError(f"{where} names a {key}")
    key_env = value.get("api_key_env")
    if key_env is not None and not (isinstance(key_env, str)
                                    and _KEY_ENV.match(key_env)):
        # The value is not repeated: it may be a key pasted by mistake.
        raise ArmError(f"{where}: `api_key_env` is the name of a variable that"
                       f" ends in _API_KEY, never a key")
    return dict(value)


def _known(keys, known, where: str) -> None:
    """Refuse every key that is not one of ``known``, naming them all."""
    unknown = sorted(str(key) for key in keys if key not in known)
    if unknown:
        named = ", ".join(f"`{key}`" for key in unknown)
        raise ArmError(
            f"{named} {'is no key' if len(unknown) == 1 else 'are no keys'} of"
            f" {where}: the keys it knows are"
            f" {', '.join(f'`{key}`' for key in known)}. A key the harness does"
            f" not know would be dropped without a word, and the run would not"
            f" be the one its file describes")


def validate(arm) -> dict:
    """The arm, checked; a refusal for one that cannot be run."""
    if not isinstance(arm, dict):
        raise ArmError("an arm is a mapping")
    if not isinstance(arm.get("name"), str) or not arm["name"].strip():
        raise ArmError("an arm has a name")
    kind = arm.get("kind")
    if kind not in KINDS:
        raise ArmError(f"an arm's kind is one of {', '.join(KINDS)}, got {kind!r}")
    _known(arm, ("name", "kind", *CLAUDE_CODE_KEYS) if kind == "claude-code"
           else SQUAD_KEYS, f"a {kind} Arm")
    if kind == "claude-code":
        for key in ("model", "image"):
            if not isinstance(arm.get(key), str) or not arm[key].strip():
                raise ArmError(f"a claude-code arm names its {key}")
        try:
            most = Decimal(str(arm.get("max_usd")))
        except InvalidOperation:
            most = Decimal(0)
        if most <= 0:
            raise ArmError("a claude-code arm names `max_usd`, the most one"
                           " session may spend: a session is read by the money"
                           " guard only when it has ended")
        if arm.get("money", MONEY[0]) not in MONEY:
            raise ArmError(
                f"`money` is {' or '.join(MONEY)}: what each session reports for"
                f" itself, or the key's own usage at the provider — got"
                f" {arm.get('money')!r}")
        checked = {"name": arm["name"].strip(), "kind": kind}
        for key in CLAUDE_CODE_KEYS:
            if arm.get(key) is not None:
                checked[key] = arm[key]
        return checked
    shape = arm.get("shape")
    if shape not in SHAPES:
        raise ArmError(f"a squad arm's shape is one of {', '.join(SHAPES)},"
                       f" got {shape!r}")
    checked = {"name": arm["name"].strip(), "kind": kind, "shape": shape}
    needed = {"mixed": ("strong", "cheap"), "all-cheap": ("cheap",),
              "all-strong": ("strong",), "custom": ()}[shape]
    for level in ("strong", "cheap"):
        if arm.get(level) is not None:
            checked[level] = _settings(arm[level], f"`{level}`")
        elif level in needed:
            raise ArmError(f"a {shape} arm names its {level} Endpoint Settings")
    endpoints = arm.get("endpoints") or {}
    if not isinstance(endpoints, dict):
        raise ArmError("`endpoints` maps a profile to its Endpoint Settings")
    shipped = profile_names()
    strange = sorted(str(profile) for profile in endpoints if profile not in shipped)
    if strange:
        raise ArmError(
            f"{', '.join(f'`endpoints.{profile}`' for profile in strange)} names no"
            f" Agent Profile the repository ships: the profiles are"
            f" {', '.join(f'`{profile}`' for profile in shipped)}. Endpoint Settings"
            f" for a profile no Worker runs would be dropped without a word")
    checked["endpoints"] = {profile: _settings(value, f"`endpoints.{profile}`")
                            for profile, value in endpoints.items()}
    holdout = arm.get("holdout", False)
    if not isinstance(holdout, bool):
        raise ArmError("`holdout` is true or false: whether the Holdout Suite"
                       " runs in this arm")
    checked["holdout"] = holdout
    for switch, what in SWITCHES.items():
        if switch not in arm:
            continue        # the suite's settings decide
        if not isinstance(arm[switch], bool):
            raise ArmError(f"`{switch}` is true or false: whether {what} is on"
                           f" in every project of the run")
        checked[switch] = arm[switch]
    return checked


def load(path) -> dict:
    """An arm from the file the run was started with."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError:
        raise ArmError(f"there is no arm file {path}") from None
    except yaml.YAMLError as error:
        raise ArmError(f"{path} is not YAML: {error}") from None
    return validate(raw)


def providers(arm: dict, profiles) -> list[str]:
    """The providers a squad arm spends at, by their catalog names."""
    return sorted({settings["provider"]
                   for settings in endpoints(arm, profiles).values()})


def endpoints(arm: dict, profiles) -> dict:
    """``{profile: Endpoint Settings}`` for every profile, in their order."""
    found = {}
    for profile in profiles:
        own = arm.get("endpoints", {}).get(profile)
        if own is not None:
            found[profile] = own
            continue
        shape = arm["shape"]
        if shape == "custom":
            raise ArmError(f"the custom arm {arm['name']} names no Endpoint"
                           f" Settings for {profile}")
        strong = shape == "all-strong" or (shape == "mixed"
                                           and profile in STRONG_IN_MIXED)
        found[profile] = arm["strong" if strong else "cheap"]
    return found


def apply(panel, arm: dict, profiles) -> list[dict]:
    """Save the arm's Endpoint Settings through the panel, profile by profile.

    Each save makes the builder send a Capability Probe first — one model
    request — so the caller asks the money guard before it calls this. A
    profile whose probe fails is reported and the others are still saved: a
    model that cannot serve a profile is a result of the run.
    """
    results = []
    for profile, settings in endpoints(arm, profiles).items():
        status, body = panel.call("PUT", f"/api/endpoints/{profile}", dict(settings))
        if 200 <= status < 300:
            results.append({"profile": profile, "ok": True})
        else:
            results.append({"profile": profile, "ok": False,
                            "error": str(body.get("error") or f"HTTP {status}")})
    return results
