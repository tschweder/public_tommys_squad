#!/usr/bin/env python3
"""init_env.py — a first ``.env`` from ``.env.example``, with the secrets made here.

    python3 scripts/init_env.py                       # asks for the model, makes the rest
    python3 scripts/init_env.py --non-interactive \\
        --set WORKER_BASE_URL=https://your-model-endpoint/v1 --set WORKER_MODEL_ID=your-model
    python3 scripts/init_env.py --force               # fill only what an existing .env leaves empty

The target defaults to ``../tommys_squad.deploy/.env`` beside the checkout, the
file the README's quick start and the compose file read. For that default the
script also makes the deployment folder's ``projects/`` and ``endpoints/`` and
links ``./.env`` to it, as the manual steps do (``--no-link`` skips the link).

Every key of ``.env.example`` falls into one class (``CLASSES`` below):

- **generated** — the database role passwords, the forge admin's password, the
  panel's password and the shared tokens: random, from :mod:`secrets`;
- **default** — a name the user may change but need not think about;
- **asked** — the Workers' model endpoint and id (required), its key and the
  Planner's three values (optional);
- **empty on purpose** — a value whose emptiness means something.

Everything else keeps the value ``.env.example`` gives it, and every comment
stays. A value comes, first to last, from ``--set KEY=VALUE``, from the
environment variable of the same name (asked and default keys only), from a
prompt, or from the default. Without a terminal, or with ``--non-interactive``,
nothing is asked and a missing required value is an error that writes nothing.

**An existing file is never replaced.** Without ``--force`` the script refuses.
With it, only values that are empty or a placeholder (``change-me`` and the
others :func:`agentctl.config.is_placeholder` knows) are filled, and keys the
file lacks are appended: a set value is kept, because a new database password
does not change the one already stored in the ``postgres`` volume, and the
stack would no longer start.

The file is written with mode 0600. The summary names keys, never values.

Standard library only: it runs on the host, before any image exists.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl.config import is_placeholder  # noqa: E402  (stdlib only)

EXAMPLE = ROOT / ".env.example"
DEFAULT_TARGET = ROOT.parent / "tommys_squad.deploy" / ".env"


def _password() -> str:
    # Hex: safe in a URL, a connection string, a shell and a Compose file alike.
    return secrets.token_hex(24)


def _searxng_secret() -> str:
    # What the comment in .env.example suggests.
    return secrets.token_urlsafe(48)


#: Made here, never asked.
GENERATED = {
    "POSTGRES_PASSWORD": _password,
    "BUILDER_DB_PASSWORD": _password,
    "PANEL_DB_PASSWORD": _password,
    "PLANNER_DB_PASSWORD": _password,
    "CLIENT_DB_PASSWORD": _password,
    "FORGEJO_ADMIN_PASSWORD": _password,
    "PANEL_PASSWORD": _password,
    "TPH_PANEL_TOKEN": _password,
    "BOARD_MCP_TOKEN": _password,
    "SEARXNG_SECRET": _searxng_secret,
}

#: Asked with a default; the default is taken without a terminal.
DEFAULTS = {
    "POSTGRES_USER": "tomsquad",
    "FORGEJO_ADMIN_USER": "owner",
    "FORGEJO_ADMIN_EMAIL": None,           # <admin user>@example.invalid
}

#: Asked, and required: the stack does not start without them.
REQUIRED = {
    "WORKER_BASE_URL": "Workers' model endpoint (OpenAI-compatible, e.g. https://your-model-endpoint/v1)",
    "WORKER_MODEL_ID": "Workers' model id",
}

#: Asked, and may stay empty.
OPTIONAL = {
    "WORKER_API_KEY": "Workers' API key (empty for a keyless server)",
    "PLANNER_BASE_URL": "Planner's model endpoint (empty: set it later in the panel's Endpoints view)",
    "PLANNER_MODEL_ID": "Planner's model id",
    "PLANNER_API_KEY": "Planner's API key",
    "PANEL_PUBLIC_URL": "panel's public address, for links in pull requests (empty: no link)",
}

#: Asked without echo.
HIDDEN = {"WORKER_API_KEY", "PLANNER_API_KEY"}

#: Empty means something; the script never fills these.
LEFT_EMPTY = {
    "POSTGRES_HOST": "the services use the Compose name `postgres`",
    "EVIDENCE_SIGNING_KEY": "Evidence Packages are unsigned; to sign, create a key as docs/EVIDENCE.md says",
}

CLASSES = {
    "generated": set(GENERATED),
    "default": set(DEFAULTS),
    "asked": set(REQUIRED) | set(OPTIONAL),
    "empty on purpose": set(LEFT_EMPTY),
}

#: Forgejo refuses these as a user name, and the bot has its own.
RESERVED_USERS = {"admin", "api", "assets", "explore", "ghost", "login", "org",
                  "user", "repo", "new", "issues", "pulls", "notifications"}
USER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,38}$")

LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
#: Written unquoted, so nothing a Compose `.env` reads differently.
UNSAFE = re.compile(r"[\s'\"#$`\\]")


class Refused(Exception):
    """The run stops; nothing is written. Exit code 1."""


class Invalid(Exception):
    """A value is missing or unusable; nothing is written. Exit code 2."""


# --- reading ------------------------------------------------------------------------


def parse(text: str) -> dict[str, str]:
    """``KEY=VALUE`` lines of an env file; the last one wins, as in Compose."""
    values = {}
    for line in text.splitlines():
        match = LINE.match(line.strip())
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def classify(key: str) -> str | None:
    for name, keys in CLASSES.items():
        if key in keys:
            return name
    return None


# --- deciding -----------------------------------------------------------------------


def check_value(key: str, value: str, bot_user: str) -> str:
    if UNSAFE.search(value):
        raise Invalid(f"{key}: no whitespace, quotes, '#', '$', '`' or '\\' please")
    if key == "FORGEJO_ADMIN_USER" and value:
        if not USER_NAME.match(value):
            raise Invalid(f"FORGEJO_ADMIN_USER: {value!r} is not a valid Forgejo user name")
        if value.lower() in RESERVED_USERS or value == bot_user:
            raise Invalid(f"FORGEJO_ADMIN_USER: Forgejo reserves {value!r}; choose another name")
    if key == "FORGEJO_ADMIN_EMAIL" and value and "@" not in value:
        raise Invalid("FORGEJO_ADMIN_EMAIL: not an e-mail address")
    if key in REQUIRED and is_placeholder(value):
        raise Invalid(f"{key} is required")
    return value


def _ask(key: str, prompt: str, default: str, ask) -> str:
    suffix = f" [{default}]" if default else ""
    answer = ask(key, f"{key} — {prompt}{suffix}: ").strip()
    return answer or default


def _prompt(key: str, text: str) -> str:
    if key in HIDDEN:
        return getpass.getpass(text)
    return input(text)


def decide(blank: list[str], current: dict[str, str], given: dict[str, str],
           interactive: bool, ask=_prompt) -> dict[str, tuple[str, str]]:
    """``{key: (value, source)}`` for every blank key this script fills.

    ``source`` is one of ``generated``, ``given``, ``asked``, ``default``.
    """
    filled: dict[str, tuple[str, str]] = {}
    bot_user = current.get("FORGEJO_BOT_USER") or "tomsquad-bot"

    def value_of(key: str) -> str:
        if key in filled:
            return filled[key][0]
        return current.get(key, "")

    order = [key for key in (*DEFAULTS, *REQUIRED, *OPTIONAL, *GENERATED) if key in blank]
    order += [key for key in blank if key not in order and key in given]
    for key in order:
        if key in given:
            filled[key] = (check_value(key, given[key], bot_user), "given")
            continue
        if key in GENERATED:
            filled[key] = (GENERATED[key](), "generated")
            continue
        from_env = os.environ.get(key, "")
        if not is_placeholder(from_env):
            filled[key] = (check_value(key, from_env, bot_user), "given")
            continue
        default = DEFAULTS.get(key) or ""
        if key == "FORGEJO_ADMIN_EMAIL":
            default = f"{value_of('FORGEJO_ADMIN_USER') or 'owner'}@example.invalid"
        if not interactive:
            if key in REQUIRED:
                raise Invalid(f"{key} is required: pass --set {key}=… or export {key}")
            if default:
                filled[key] = (check_value(key, default, bot_user), "default")
            continue
        prompt = REQUIRED.get(key) or OPTIONAL.get(key) or key.replace("_", " ").lower()
        while True:
            answer = _ask(key, prompt, default, ask)
            try:
                answer = check_value(key, answer, bot_user)
            except Invalid as error:
                print(f"  {error}", file=sys.stderr)
                continue
            break
        if answer:
            filled[key] = (answer, "default" if answer == default else "asked")
    return filled


# --- writing ------------------------------------------------------------------------


def render(base: str, template: str, filled: dict[str, tuple[str, str]],
           appended: list[str]) -> str:
    """``base`` with each filled key's value replaced in place; ``appended``
    keys (absent from ``base``) are added at the end, as the template has them."""
    lines = []
    for line in base.splitlines():
        match = LINE.match(line.strip())
        if match and match.group(1) in filled:
            key = match.group(1)
            line = f"{key}={filled[key][0]}"
        lines.append(line)
    if appended:
        defaults = parse(template)
        lines += ["", "# --- added by scripts/init_env.py: keys .env.example has and this file lacked"]
        for key in appended:
            value = filled[key][0] if key in filled else defaults.get(key, "")
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def write_private(path: Path, text: str) -> None:
    """``text`` into ``path`` with mode 0600, replacing it in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def link_checkout(target: Path, root: Path) -> str | None:
    """The README's ``ln -s ../tommys_squad.deploy/.env .env``, when nothing is there."""
    link = root / ".env"
    if os.path.lexists(link):
        if link.resolve() != target.resolve():
            return f"{link} exists and is not a link to {target}: left as it is"
        return None
    link.symlink_to(os.path.relpath(target, root))
    return f"linked {link} -> {os.path.relpath(target, root)}"


# --- the run ------------------------------------------------------------------------


def _given(pairs: list[str]) -> dict[str, str]:
    given = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not LINE.match(f"{key}=x"):
            raise Invalid(f"--set wants KEY=VALUE, got {pair!r}")
        given[key] = value
    return given


def _arguments(argv):
    parser = argparse.ArgumentParser(
        description="Create the deployment's .env from .env.example, generating every secret.")
    parser.add_argument("target", nargs="?", type=Path, default=DEFAULT_TARGET,
                        help=f"the .env to write (default: {DEFAULT_TARGET})")
    parser.add_argument("--example", type=Path, default=EXAMPLE, help=argparse.SUPPRESS)
    parser.add_argument("--force", action="store_true",
                        help="the target exists: fill only its empty values, keep every set one")
    parser.add_argument("--set", dest="pairs", action="append", default=[], metavar="KEY=VALUE",
                        help="a value instead of a prompt (repeatable); fills only an empty key")
    parser.add_argument("--non-interactive", action="store_true",
                        help="ask nothing; also the case without a terminal")
    parser.add_argument("--no-link", action="store_true",
                        help="do not link ./.env to the default target")
    return parser.parse_args(argv)


def run(args, interactive: bool, ask=_prompt, out=None) -> int:
    out = out or sys.stdout
    target = args.target.expanduser()
    if target.is_symlink():
        target = target.resolve()
    template = args.example.read_text(encoding="utf-8")
    given = _given(args.pairs)

    if target.exists() and not args.force:
        raise Refused(f"{target} exists: nothing written. Run with --force to fill only"
                      " its empty values; set values, the database passwords above all,"
                      " are never replaced.")
    base = target.read_text(encoding="utf-8") if target.exists() else template
    current = parse(base)
    defaults = parse(template)
    appended = [key for key in defaults if key not in current]
    for key in appended:
        current[key] = defaults[key]

    fillable = set(GENERATED) | set(DEFAULTS) | set(REQUIRED) | set(OPTIONAL)
    for key in given:
        if key not in current:
            raise Invalid(f"--set {key}: .env.example has no such key")
    wanted = [key for key in current if key in fillable or key in given]
    blank = [key for key in wanted if is_placeholder(current[key])]
    kept = [key for key in wanted if key not in blank]

    filled = decide(blank, current, given, interactive, ask)
    write_private(target, render(base, template, filled, appended))

    notes = []
    if args.target.expanduser() == DEFAULT_TARGET:
        for folder in ("projects", "endpoints"):
            (target.parent / folder).mkdir(parents=True, exist_ok=True)
        if not args.no_link:
            note = link_checkout(target, ROOT)
            if note:
                notes.append(note)

    final = parse(target.read_text(encoding="utf-8"))
    _summary(out, target, filled, kept, final, appended, notes)
    return 0


def _summary(out, target, filled, kept, final, appended, notes) -> None:
    def names(source):
        return [key for key, (_, how) in filled.items() if how == source]

    print(f"wrote {target} (mode 0600)", file=out)
    for title, keys in (("generated", names("generated")),
                        ("given (--set or environment)", names("given")),
                        ("answered", names("asked")),
                        ("defaults", names("default")),
                        ("kept as they were", kept),
                        ("appended from .env.example", appended)):
        if keys:
            print(f"  {title}: {', '.join(keys)}", file=out)
    empty = [key for key in LEFT_EMPTY if key in final and is_placeholder(final[key])]
    if empty:
        print("  left empty on purpose:", file=out)
        for key in empty:
            print(f"    {key} — {LEFT_EMPTY[key]}", file=out)
    optional = [key for key in OPTIONAL if key in final and is_placeholder(final[key])]
    if optional:
        print(f"  optional, left empty: {', '.join(optional)}", file=out)
    unknown = [key for key, value in final.items()
               if classify(key) is None and is_placeholder(value)]
    if unknown:
        print(f"  empty, and unknown to this script — check them: {', '.join(unknown)}", file=out)
    for note in notes:
        print(f"  {note}", file=out)
    port = final.get("PANEL_PORT") or "8090"
    print("\nYour sign-ins are in that file (the script prints no secret):", file=out)
    print(f"  grep -E '^(PANEL_PASSWORD|FORGEJO_ADMIN_USER|FORGEJO_ADMIN_PASSWORD)=' {target}", file=out)
    print(f"  panel:   http://127.0.0.1:{port}   (PANEL_PASSWORD)", file=out)
    print("  forgejo: FORGEJO_ROOT_URL         (FORGEJO_ADMIN_USER / FORGEJO_ADMIN_PASSWORD)", file=out)
    print("Keep the file: a new database password does not change the one already"
          " stored in the postgres volume.", file=out)


def main(argv=None) -> int:
    args = _arguments(argv)
    interactive = not args.non_interactive and sys.stdin.isatty()
    try:
        return run(args, interactive)
    except Refused as error:
        print(f"init_env: {error}", file=sys.stderr)
        return 1
    except Invalid as error:
        print(f"init_env: {error}; nothing written", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ninit_env: stopped; nothing written", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
