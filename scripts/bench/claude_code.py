"""claude_code.py — the arm that runs a coding agent alone: one fresh session per order.

The other arm of a comparison is a single coding agent with no squad around
it. It gets the same order a Planner gets — the suite's own text for this arm
— in a fresh, non-interactive session, works in a tree of its own, and leaves
the result there. The next wave's session starts from that tree with the
owner's change applied, and knows nothing of the session before it.

Everything of the deployment is given at run time, in the arm's file
(arms.py): the model, the image that holds Claude Code, the Docker network
and proxy through which it reaches its provider, and the file that holds its
key. The session's container gets the tree and a home directory and nothing
else: no Docker socket, no host network unless the arm names one.

**The tree has a history of its own.** The tree is a git repository whose
first commit is the seed. After every session the harness commits what the
session left as one commit, and the owner's change that begins a later wave
as one of the owner's, so that every Order's change can be read and graded
apart. The history is kept in a bare repository beside the run's trees that
no session ever sees (`claude-code/history/<project>.git`); before each
session the harness gives the tree a fresh `.git` made from it. The harness
never runs git in the tree, and what a session left in the tree's `.git` is
thrown away unread: git reads no hook, no configuration and no alternate a
session planted. A commit is written from the tree's regular files alone,
their blobs by this module, so no filter and no attribute of the tree
applies. For a link of a Chain the tree is also stored as it stands after the
link, where the grader reads it (`Run.link_tree`).

**One Question Round.** A finished session can be resumed once with a text
the owner gives (:func:`question_round`). The round is the same session: the
same home directory and `--resume`, in a second container on the same tree.
What the final message asked and the answer are stored with the run and stand
in the Action Log; the round's cost and time count into the session's limits.
The harness does not judge whether a final message asks something, and it
writes no answer: the owner does, by the Owner Policy.

What is recorded per session, in the run's `claude-code/` directory: the
transcript as the session wrote it, and a result file with the wall time and
what the session reported for itself — its cost, its turns, how it ended, its
last message — the commit of what it left, and the limit that ended it, if
one did. The money guard counts that reported cost, and is read after every
session. A session that was ended before it reported anything is counted with
the most it was allowed to spend (`max_usd`), marked as an estimate; one that
never started is not recorded and can be started again.

**The open model alone.** An Arm with `money: key` runs Claude Code on a model
Claude Code does not know, which it prices like one of its own. Its money is
the key's own usage at the provider (the Money Guard's `openrouter-key` or
`openrouter-credits` source), never what a session reports. Claude Code's own
budget limit is not passed — it would end a session at a fraction of its
limit — and the harness holds `max_usd` itself: it reads the key's figure
every :data:`READ_EVERY_S` seconds while the session runs, and ends the
session when the figure rose by `max_usd`. The key posts its usage late and in
lumps, so a session's own cost is an estimate from its token counts at the
price of `config/prices.yaml`, marked so; the step's own figure is the cost
of the Arm.

**An empty account.** A session that ended because the provider answered that
the account, or the key, has no money left halts the step with the provider's
words, as the Money Guard's halt does. It is not counted as the Order's
attempt: its transcript is kept apart, nothing else of it is recorded, and the
tree is put back as it was before it.

**What runs, runs alone on its tree.** A session and a Question Round are
marked as running while they run (:func:`running`); nothing else starts on
the project's tree meanwhile, and for an Arm whose money is the key's no
other session of the run starts, since the key's figure counts them all.
A session is counted only once it has reported, so what runs holds the most
it may still spend in its mark, and another session, Question Round or
reviewer's session of the run starts only when the cap, less what is spent,
less what every one that runs holds, has room for its own (:func:`_room`).

The tree a session leaves is a model's output. Before it is used again it is
walked without following anything, and a link or a special file in it refuses
the next session: the harness never writes, reads or changes a mode through
one.

In the Action Log an order to this arm is one decision, as it is for a squad
arm, and so are the owner's commit that begins a later wave and the answer of
a Question Round. There is nothing else for the owner to do: that is one of
the unequal conditions every report names.
"""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from scripts.bench import actions, orders

TOOLS = "Bash,Read,Edit,Write,Glob,Grep,WebSearch,WebFetch"
DEFAULT_USER = "10001:10001"
DEFAULT_TIMEOUT_S = 1800
#: How often the key's figure is read while a session of an Arm whose money is
#: the key's runs.
READ_EVERY_S = 30
#: The checkout's path on the host, when the harness runs in a container: the
#: Docker daemon mounts host paths, not the container's.
HOST_ROOT_ENV = "BENCH_HOST_ROOT"

VIA_SESSION = "harness: one fresh Claude Code session with the suite's order"
VIA_COMMIT = "harness: the suite's change written into the arm's tree"
VIA_ROUND = ("harness: the Order's finished session resumed once with the"
             " owner's answer")
VIA_GUARD = "harness: the Money Guard"

#: Where an Arm's money is read (arms.py, `money`).
REPORTED, KEY = "reported", "key"
#: The limits a session can end at, by the mark its result and the report use.
LIMITS = {"usd": "its limit in USD", "time": "its time limit",
          "cap": "the step's cap, or a halt of the step",
          "unread": "a usage figure that could not be read"}

#: The hosts a session behind a proxy reaches directly: its own container.
LOCAL_HOSTS = "127.0.0.1,localhost,::1"

#: The history's one branch, and who its commits are by.
BRANCH = "main"
OWNER = ("the owner", "owner@bench.invalid")
AGENT = ("the coding agent", "agent@bench.invalid")


class Refused(RuntimeError):
    """The session was not started; one sentence says why."""


def money_of(arm: dict) -> str:
    """Where an Arm's money is read: what each session reports, or the key's."""
    return str(arm.get("money") or REPORTED)


def command(arm: dict, *, name: str, tree, home, readonly: bool = False,
            resume: str | None = None, budget=None) -> list[str]:
    """The `docker run` that is one sealed, non-interactive session.

    The order arrives on standard input. ``tree`` and ``home`` are paths the
    Docker daemon can mount; ``readonly`` mounts the tree so that the session
    can read and run it and change nothing. ``resume`` names the session a
    Question Round resumes. ``budget`` is Claude Code's own limit in USD for
    this call (`max_usd` when not given); an Arm whose money is the key's
    passes none.
    """
    argv = ["docker", "run", "--rm", "-i", "--name", name,
            "--network", str(arm.get("network") or "none"),
            "--user", str(arm.get("user") or DEFAULT_USER),
            "-e", "HOME=/home/worker"]
    if arm.get("proxy"):
        argv += ["-e", f"HTTPS_PROXY={arm['proxy']}", "-e", f"HTTP_PROXY={arm['proxy']}"]
        # The agent's own requests to a server it started in the container
        # go to that server, not to the proxy, which would refuse them.
        argv += ["-e", f"NO_PROXY={LOCAL_HOSTS}", "-e", f"no_proxy={LOCAL_HOSTS}"]
    argv += ["-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
             "-e", "DISABLE_AUTOUPDATER=1", "-e", "DISABLE_TELEMETRY=1"]
    if arm.get("env_file"):
        argv += ["--env-file", str(arm["env_file"])]
    tools = str(arm.get("tools") or TOOLS)
    argv += ["-v", f"{tree}:/workspace" + (":ro" if readonly else ""),
             "-v", f"{home}:/home/worker",
             "-w", "/workspace", str(arm["image"]), "claude", "-p"]
    if arm.get("bare", True):
        argv.append("--bare")
    if resume:
        argv += ["--resume", str(resume)]
    argv += ["--model", str(arm["model"])]
    if arm.get("effort"):
        argv += ["--effort", str(arm["effort"])]
    argv += ["--output-format", "stream-json", "--verbose", "--tools", tools,
             "--allowedTools", tools, "--permission-mode", "acceptEdits"]
    limit = arm.get("max_usd") if budget is None else budget
    if money_of(arm) != KEY and limit is not None:
        argv += ["--max-budget-usd", str(limit)]
    return argv


def result(transcript: str, *, final_chars: int = 4000) -> dict:
    """What a session reported for itself: its last `result` event."""
    last: dict = {}
    for line in (transcript or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            last = event
    return {"session_id": last.get("session_id"), "subtype": last.get("subtype"),
            "reported_usd": last.get("total_cost_usd"), "turns": last.get("num_turns"),
            "final": str(last.get("result") or "")[-final_chars:],
            "model_usage": last.get("modelUsage") or {}}


def api_error(transcript: str) -> str:
    """What the provider's API answered when a session ended on its error, as
    Claude Code wrote it: the kind of error its last assistant message carries
    (`billing_error`, …) and the text of a last `result` event that is an
    error. ``""`` for a session that did not end so: what the model wrote is
    never read here."""
    last: dict = {}
    kind = ""
    for line in (transcript or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            last = event
        elif event.get("type") == "assistant":
            kind = event.get("error") if isinstance(event.get("error"), str) else ""
    words = [kind] if kind else []
    if last.get("is_error") is True:
        words.append(str(last.get("result") or ""))
        words += [str(error) for error in last.get("errors") or []
                  if isinstance(error, str)]
    return " ".join(" ".join(words).split())


def limit_of(record: dict) -> str | None:
    """The limit a session ended at, by its mark in :data:`LIMITS`; or None."""
    if record.get("exit") == "timeout":
        return "time"
    if record.get("ended_by"):
        return record["ended_by"]
    if record.get("subtype") == "error_max_budget_usd":
        return "usd"
    return None


def _shell(argv, *, stdin: str, transcript, timeout: float, watch=None,
           every: float = READ_EVERY_S):
    """Run one session; its exit code, "timeout" when its time ran out, or
    "limit" when ``watch`` — asked every ``every`` seconds — said to end it.

    What the container wrote to standard error is kept beside the transcript.
    """
    errors = Path(str(transcript) + ".stderr")
    name = argv[argv.index("--name") + 1]
    with Path(transcript).open("w", encoding="utf-8") as sink, \
            errors.open("w", encoding="utf-8") as complaints:
        if watch is None:
            try:
                return subprocess.run(argv, input=stdin, stdout=sink,
                                      stderr=complaints, text=True,
                                      timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
                return "timeout"
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=sink,
                                   stderr=complaints, text=True)
        try:
            process.stdin.write(stdin)
            process.stdin.close()
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            try:
                return process.wait(timeout=max(0.0, min(every, left)))
            except subprocess.TimeoutExpired:
                pass
            ended = "timeout" if time.monotonic() >= deadline else (
                "limit" if watch() else "")
            if ended:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
                return ended


def _host_path(path) -> str:
    """A path of this checkout as the Docker daemon sees it."""
    root = Path(__file__).resolve().parent.parent.parent
    host = os.environ.get(HOST_ROOT_ENV, "")
    path = Path(path).resolve()
    if host and root in path.parents:
        return str(Path(host) / path.relative_to(root))
    return str(path)


def _prices() -> dict:
    from agentctl import cost

    return cost.load_prices()


@dataclass
class Deps:
    shell: Callable[..., object] = _shell
    clock: Callable[[], float] = time.time
    host_path: Callable[[Path], str] = field(default=_host_path)
    prices: Callable[[], dict] = _prices


def _write(tree: Path, files: dict) -> None:
    for path, content in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def unsafe_entries(root: Path) -> list[str]:
    """Every link and special file under ``root``, found without following
    anything. A session's tree is a model's output: nothing in it is trusted."""
    found = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(folder) / name
            mode = os.lstat(path).st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


def _open_up(root: Path) -> None:
    """Let the session's own user write its tree and its home.

    Called only on a tree `unsafe_entries` found clean, so every name is a
    directory or a regular file of the tree itself.
    """
    for folder, _dirs, files in os.walk(root, followlinks=False):
        os.chmod(folder, 0o777)
        for name in files:
            path = Path(folder) / name
            if not os.path.islink(path):
                # A file that could be run stays so: the history records it.
                os.chmod(path, 0o777 if os.lstat(path).st_mode & stat.S_IXUSR
                         else 0o666)


# --- the tree's history ----------------------------------------------------------------------


def history_of(run, project: str) -> Path:
    """The bare repository that holds a project's history: the harness's
    alone, beside the run's trees, never mounted into a session."""
    return run.claude_code / "history" / f"{project}.git"


def _git_env(git_dir: Path) -> dict:
    """An environment in which git reads no configuration but that of the
    repository it is pointed at, which the harness wrote."""
    return {"PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(git_dir.parent), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C"}


def _git(git_dir: Path, *args, index: Path | None = None, who=None, at=None,
         stdin: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """One git command on a repository the harness made, with no work tree:
    git never reads a directory a session wrote."""
    env = _git_env(git_dir)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if who is not None:
        env.update(GIT_AUTHOR_NAME=who[0], GIT_AUTHOR_EMAIL=who[1],
                   GIT_COMMITTER_NAME=who[0], GIT_COMMITTER_EMAIL=who[1])
    if at is not None:
        env.update(GIT_AUTHOR_DATE=f"@{int(at)} +0000",
                   GIT_COMMITTER_DATE=f"@{int(at)} +0000")
    ran = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-c", "commit.gpgsign=false", f"--git-dir={git_dir}", *args],
        input=stdin, cwd=str(git_dir.parent), env=env, capture_output=True)
    if check and ran.returncode != 0:
        said = ran.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise Refused(f"git {args[0]} failed in the history {git_dir.name}: {said}")
    return ran


def _start_history(git_dir: Path) -> None:
    shutil.rmtree(git_dir, ignore_errors=True)
    git_dir.parent.mkdir(parents=True, exist_ok=True)
    ran = subprocess.run(["git", "-c", f"init.defaultBranch={BRANCH}", "init", "-q",
                          "--bare", str(git_dir)], env=_git_env(git_dir),
                         cwd=str(git_dir.parent), capture_output=True)
    if ran.returncode != 0:
        raise Refused(f"the history {git_dir.name} could not be made:"
                      f" {ran.stderr.decode('utf-8', errors='replace')[-300:]}")


def _is_git_name(name: str) -> bool:
    """A name git keeps for itself, which no tree records."""
    return name.lower() == ".git"


def _tree_files(tree: Path) -> list[tuple[str, Path, bool]]:
    """``(path, file, executable)`` for every regular file of a tree, found
    without following anything; whatever is named `.git` is left out."""
    found = []
    for folder, dirs, files in os.walk(tree, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not _is_git_name(name))
        for name in sorted(files):
            path = Path(folder) / name
            mode = os.lstat(path).st_mode
            if _is_git_name(name) or not stat.S_ISREG(mode):
                continue
            found.append((path.relative_to(tree).as_posix(), path,
                          bool(mode & stat.S_IXUSR)))
    return found


def _blob(git_dir: Path, content: bytes) -> str:
    """Write one blob into the history as git stores it; its id."""
    raw = b"blob %d\0" % len(content) + content
    sha = hashlib.sha1(raw).hexdigest()
    target = git_dir / "objects" / sha[:2] / sha[2:]
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_bytes(zlib.compress(raw))
        temporary.replace(target)
    return sha


def _head(git_dir: Path) -> str | None:
    """The commit the history's branch points at, or None."""
    if not git_dir.is_dir():
        return None
    ran = _git(git_dir, "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}",
               check=False)
    return (ran.stdout.decode().strip() or None) if ran.returncode == 0 else None


def commit_tree(git_dir: Path, tree: Path, message: str, *, who, at: float,
                empty: bool = True) -> str | None:
    """Commit a tree's regular files onto the history's branch; the commit's id.

    Each file is written as a blob by this module and named in an index of the
    harness's own, so git never reads the tree: no filter, no attribute and no
    nested repository of it applies. With ``empty`` false, nothing is
    committed — and None answered — when the tree is the one the branch
    already holds.
    """
    with tempfile.TemporaryDirectory(dir=git_dir.parent) as work:
        index = Path(work) / "index"
        entries = b"".join(
            b"%s %s\t%s\0" % (b"100755" if executable else b"100644",
                              _blob(git_dir, file.read_bytes()).encode(),
                              path.encode("utf-8", errors="surrogateescape"))
            for path, file, executable in _tree_files(tree))
        _git(git_dir, "update-index", "-z", "--index-info", index=index,
             stdin=entries)
        written = _git(git_dir, "write-tree", index=index).stdout.decode().strip()
        parent = _head(git_dir)
        if parent and not empty and _git(
                git_dir, "rev-parse", f"{parent}^{{tree}}").stdout.decode().strip() \
                == written:
            return None
        sha = _git(git_dir, "commit-tree", written,
                   *(["-p", parent] if parent else []), who=who, at=at,
                   stdin=message.encode("utf-8")).stdout.decode().strip()
        _git(git_dir, "update-ref", f"refs/heads/{BRANCH}", sha,
             *([parent] if parent else []))
        return sha


def give_history(git_dir: Path, tree: Path) -> None:
    """Give the tree a fresh `.git` made from the history, before a session.

    Whatever the tree's `.git` was — the one the session before wrote in, or a
    file a session planted — is removed unread. The new one is a copy of the
    history with an index of its head, so the session sees a clean tree whose
    log is every Order so far.
    """
    old = tree / ".git"
    if old.is_dir() and not old.is_symlink():
        shutil.rmtree(old)
    elif old.exists() or old.is_symlink():
        old.unlink()
    with tempfile.TemporaryDirectory(dir=git_dir.parent) as work:
        copy = Path(work) / "copy.git"
        ran = subprocess.run(["git", "clone", "-q", "--bare", "--no-hardlinks",
                              str(git_dir), str(copy)], env=_git_env(git_dir),
                             cwd=work, capture_output=True)
        if ran.returncode != 0:
            raise Refused(f"the history {git_dir.name} could not be copied:"
                          f" {ran.stderr.decode('utf-8', errors='replace')[-300:]}")
        _git(copy, "config", "core.bare", "false")
        _git(copy, "remote", "remove", "origin")
        shutil.rmtree(copy / "hooks", ignore_errors=True)
        _git(copy, "read-tree", "HEAD")
        shutil.move(str(copy), str(old))


def _restore(git_dir: Path, tree: Path) -> None:
    """Put the tree back as the history's head holds it."""
    for entry in list(tree.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    archive = _git(git_dir, "archive", "--format=tar", f"refs/heads/{BRANCH}").stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, filter="data")


def _keep_link(run, project: str, wave: int, tree: Path) -> None:
    """Store the tree a link of a Chain left where the grader reads it: its
    regular files, without its history and what a test run left behind."""
    from scripts.bench import grading

    stored = run.link_tree(project, wave)
    shutil.rmtree(stored, ignore_errors=True)
    stored.parent.mkdir(parents=True, exist_ok=True)
    grading._copy(tree, stored)


def _home_config(home: Path) -> None:
    """The session may use git in its tree, which another user made."""
    (home / ".gitconfig").write_text("[safe]\n\tdirectory = /workspace\n",
                                     encoding="utf-8")


def round_file(run, project: str, wave: int) -> Path:
    """Where the Question Round of an Order is stored."""
    return run.claude_code / f"{project}-w{wave}.round.json"


def last_commit(run, project: str, wave: int | None = None) -> str | None:
    """The commit of what the session of ``wave`` left — its Question Round's,
    when the round changed something; of the latest wave that ran when
    ``wave`` is None. None where there is none."""
    out = run.claude_code
    if wave is None:
        numbers = sorted(int(path.name[len(project) + 2:-5])
                         for path in out.glob(f"{project}-w*.json")
                         if path.name[len(project) + 2:-5].isdigit())
        if not numbers:
            return None
        wave = numbers[-1]
    found = None
    for path in (out / f"{project}-w{wave}.json", round_file(run, project, wave)):
        try:
            commit = json.loads(path.read_text(encoding="utf-8")).get("commit")
        except (OSError, ValueError, AttributeError):
            continue
        found = commit or found
    return found


def _commit_left(git_dir: Path, tree: Path, message: str, *, at: float,
                 empty: bool) -> dict:
    """Commit what a session left: ``{"commit": id}``, or None and why."""
    bad = unsafe_entries(tree)
    if bad:
        return {"commit": None,
                "history": f"not committed: the tree holds a link or a special"
                           f" file ({', '.join(bad[:5])})"}
    try:
        return {"commit": commit_tree(git_dir, tree, message, who=AGENT, at=at,
                                      empty=empty)}
    except Refused as refusal:
        return {"commit": None, "history": f"not committed: {refusal}"}


# --- what runs ----------------------------------------------------------------------------------


#: The one mark of an Arm whose money is the key's: its sessions run one at a time.
THE_KEY = "the-key"
#: The mark of the blind review's own session.
THE_REVIEW = "the-review"


def running_dir(run) -> Path:
    """Where a session or a Question Round that runs is marked, one file per
    project — and, for an Arm whose money is the key's, one for the run."""
    return run.claude_code / "running"


def running(run) -> list[dict]:
    """What runs now in a run of a coding agent alone, by its marks."""
    found = []
    folder = running_dir(run)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = {}
        found.append({**(held if isinstance(held, dict) else {}), "marker": str(path)})
    return found


def _what(held: dict) -> str:
    if held.get("project") is None and held.get("what"):
        return str(held["what"])
    return (f"{held.get('what') or 'a session'} of {held.get('project')},"
            f" wave {held.get('wave')}")


def _busy(path: Path, held: dict, why: str) -> Refused:
    return Refused(
        f"{_what(held)} is running (container {held.get('container')}, marked by"
        f" {path}): {why}. If no container of that name runs (`docker ps`), the"
        f" harness that started it was ended while it ran: remove the marker,"
        f" then give this again")


def _mark(path: Path, held: dict) -> bool:
    try:
        with open(path, "x", encoding="utf-8") as sink:
            sink.write(json.dumps(held, ensure_ascii=False) + "\n")
    except FileExistsError:
        return False
    return True


def _read_mark(path: Path) -> dict:
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return held if isinstance(held, dict) else {}


@contextmanager
def _running(run, project: str | None, wave: int | None, what: str, container: str,
             at: float, *, name: str | None = None, keyed: bool | None = None):
    """Mark a session or a Question Round as running while it runs on the
    project's tree, and refuse to start one beside another.

    Nothing else may start on the tree meanwhile: not the next Wave's or
    link's session, which writes the owner's change and gives the tree a new
    `.git`, nor a Question Round, nor a second one. For an Arm whose money is
    the key's, no other session of the run starts either: the key's figure
    counts every session that spends with it, and a session's limit is held
    from that figure. A mark is taken away when what it marks has ended, or
    failed with an error; an interrupted harness leaves it, since its
    container may still run.

    The mark also holds the most the session may still spend once the Money
    Guard let it start (:func:`_room`): until its result is recorded, that
    is held against the room of every other session of the run.
    """
    folder = running_dir(run)
    folder.mkdir(parents=True, exist_ok=True)
    held = {"what": what, "project": project, "wave": wave, "container": container,
            "started_at": at, "pid": os.getpid()}
    taken: list[Path] = []
    try:
        mine = folder / f"{name or project}.json"
        if not _mark(mine, held):
            raise _busy(mine, _read_mark(mine),
                        f"nothing else starts on the tree of {project} while it"
                        f" runs" if project is not None else
                        "one runs at a time")
        taken.append(mine)
        if (money_of(run.arm) == KEY) if keyed is None else keyed:
            key = folder / f"{THE_KEY}.json"
            if not _mark(key, held):
                raise _busy(key, _read_mark(key),
                            "the Arm's money is its key's usage, which counts every"
                            " session that spends with the key, and a session's"
                            " limit is held from it: no other session of this run"
                            " starts while one runs")
            taken.append(key)
        yield
    except Exception:
        for path in taken:
            path.unlink(missing_ok=True)
        raise
    for path in taken:
        path.unlink(missing_ok=True)


def refuse_while_running(run, project: str, doing: str) -> None:
    """Refuse to read a project's tree while a session or a round writes it."""
    path = running_dir(run) / f"{project}.json"
    if path.exists():
        raise _busy(path, _read_mark(path),
                    f"its tree is not {doing} while it changes")


# --- money ------------------------------------------------------------------------------------


def estimate_usd(model_usage: dict, prices: dict) -> tuple:
    """``(USD, unpriced models)``: a session's token counts at the prices of
    `config/prices.yaml`. A prompt read from or written to a cache is priced
    by the cache prices where the model has them, and by the input price
    where it has none, as `config/prices.yaml` says of a provider that bills
    no cache."""
    total, unpriced = Decimal(0), []
    for model, usage in sorted((model_usage or {}).items()):
        price = prices.get(model)
        if price is None or not isinstance(usage, dict):
            unpriced.append(model)
            continue

        def count(key, usage=usage):
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return Decimal(0)
            return Decimal(int(max(value, 0)))

        plain, read, written = (count("inputTokens"), count("cacheReadInputTokens"),
                                count("cacheCreationInputTokens"))
        if price.cache_read_per_million is None:
            amount = (plain + read + written) * price.input_per_million
        else:
            amount = (plain * price.input_per_million
                      + read * price.cache_read_per_million
                      + written * price.cache_write_per_million)
        total += ((amount + count("outputTokens") * price.output_per_million)
                  / Decimal(1_000_000))
    return total, unpriced


def _usage_since(model_usage: dict, before: dict) -> dict:
    """What a resumed session used of its own: Claude Code's figures of a
    resumed session go on from the total its transcript saved."""
    found = {}
    for model, usage in (model_usage or {}).items():
        earlier = (before or {}).get(model) or {}
        found[model] = {
            key: (max(0, value - (earlier.get(key) or 0))
                  if isinstance(value, (int, float)) and not isinstance(value, bool)
                  else value)
            for key, value in (usage or {}).items()}
    return found


def _money(value) -> float:
    return round(float(value), 6)


def counted_usd(record: dict) -> Decimal:
    """What a session counts as against its limit: what it reported, or — for
    an Arm whose money is the key's — the larger of its token estimate and
    what the key's figure rose by while it ran."""
    figures = ([record.get("estimate_usd"), record.get("key_usd")]
               if record.get("money") == KEY else [record.get("reported_usd")])
    found = Decimal(0)
    for figure in figures:
        try:
            found = max(found, Decimal(str(figure)))
        except (InvalidOperation, ValueError, TypeError):
            continue
    return found


def _keyed(guard, arm: dict, most: Decimal, where: dict) -> dict | None:
    """For an Arm whose money is the key's: the watch that holds a session to
    ``most`` from the key's figure while it runs, and the figure it started
    from. None for any other Arm, whose sessions Claude Code's own limit
    holds."""
    from scripts.bench import money

    if money_of(arm) != KEY:
        return None
    step = guard.step() or {}
    counting = [provider for provider, specs in (step.get("sources") or {}).items()
                if any(money.source_kind(spec) in money.KEY_SOURCES for spec in specs)]
    base = guard.check("before-session", **where)["spent"]
    ended: list = []
    unread = [0]

    def watch() -> bool:
        try:
            status = guard.check("during-session", **where)
        except money.Refused:
            # A figure that cannot be read twice in a row ends the session:
            # the guard never assumes that nothing was spent.
            unread[0] += 1
            if unread[0] >= 2:
                ended.append("unread")
                return True
            return False
        unread[0] = 0
        if _rise(base, counting, status) >= most:
            ended.append("usd")
            return True
        if status.get("stopped") or status.get("empty"):
            ended.append("cap")
            return True
        return False

    return {"watch": watch, "ended": ended, "base": base, "counting": counting}


def _rise(base: dict, counting, status: dict) -> Decimal:
    """What the key's figure rose by since ``base``."""
    return sum((Decimal(str(status["spent"].get(provider, 0)))
                - Decimal(str(base.get(provider, 0))) for provider in counting),
               Decimal(0))


def _priced(deps: Deps, arm: dict, record: dict, most) -> None:
    """Say where a session's money is read; for an Arm whose money is the
    key's, add the session's own estimate."""
    record["money"] = money_of(arm)
    if money_of(arm) != KEY:
        return
    usage = record.get("model_usage") or {}
    if not usage:
        # Nothing was reported: the most it was allowed, as for any session.
        record.update(estimate_usd=_money(most), estimate_basis="the session's limit")
        return
    usd, unpriced = estimate_usd(usage, deps.prices())
    record.update(estimate_usd=_money(usd),
                  estimate_basis="its tokens at config/prices.yaml",
                  unpriced=unpriced)


# --- a session -------------------------------------------------------------------------------


def session(deps: Deps, run, suite, guard, project: str, wave: int) -> dict:
    """Give one order to a fresh session and record what it left.

    Wave 1 starts from the project's seed. A later wave starts from the tree
    the wave before it left, with the owner's commit of this wave written in.
    It is refused while a session or a Question Round of the project runs,
    and — where the money is the key's — while any session of the run runs.
    """
    if run.arm.get("kind") != "claude-code":
        raise Refused(f"run {run.run_id} is no claude-code arm")
    with _running(run, project, wave, "the session", _container(run, project, wave),
                  time.time()):
        return _session(deps, run, suite, guard, project, wave)


def _container(run, project: str, wave: int, round_: bool = False) -> str:
    return f"bench-{run.run_id}-{project}-w{wave}{'-round' if round_ else ''}"[:60]


def _session(deps: Deps, run, suite, guard, project: str, wave: int) -> dict:
    arm = run.arm
    found = suite.project(project)
    its_wave = found.wave(wave)
    out = run.claude_code
    stored = out / f"{project}-w{wave}.json"
    if stored.exists():
        raise Refused(f"{project}, wave {wave} already ran in this arm ({stored})")
    if wave > 1 and not (out / f"{project}-w{wave - 1}.json").exists():
        raise Refused(f"{project}, wave {wave} builds on wave {wave - 1}, which"
                      f" has not run in this arm")
    run.check_policy()
    guard.allow("order", project=project, wave=wave)
    most = Decimal(str(arm["max_usd"]))
    _room(guard, arm, most, run=run, mark=running_dir(run) / f"{project}.json")
    tree = out / "trees" / project
    home = out / "homes" / f"{project}-w{wave}"
    git_dir = history_of(run, project)
    if wave == 1:
        shutil.rmtree(tree, ignore_errors=True)
        tree.mkdir(parents=True)
        _write(tree, orders.seed_files(found))
        _start_history(git_dir)
        commit_tree(git_dir, tree, "The seed.", who=OWNER, at=deps.clock())
    else:
        bad = unsafe_entries(tree)
        if bad:
            raise Refused(
                f"the tree wave {wave - 1} left for {project} holds a link or a"
                f" special file ({', '.join(bad[:5])}): the harness writes"
                f" nothing through it and starts no session on it")
        before = last_commit(run, project, wave - 1)
        head = _head(git_dir)
        given = _owner_change(run, git_dir, project, wave, before)
        if head is not None and head == given:
            # The owner's change was written for an attempt of this wave that
            # left no record — it never started, its harness was ended, or its
            # account was empty: the attempt starts again from that commit.
            _restore(git_dir, tree)
        elif before is None or head != before:
            raise Refused(
                f"what wave {wave - 1} left for {project} is not the head of its"
                f" history ({git_dir}): a session gets its tree with the history"
                f" of every Order before it, and none is started on another")
        if found.chain:
            _held_to_grade(run, project, wave - 1, before)
            if not run.link_tree(project, wave - 1).is_dir():
                _keep_link(run, project, wave - 1, tree)
        committed = bool(its_wave.commit is not None and not any(
            line["kind"] == "commit" for line in actions.of_plan(
                actions.read(run.actions), project, wave)))
        if committed:
            for directory in its_wave.commit_replaces:
                shutil.rmtree(tree / directory, ignore_errors=True)
            _write(tree, orders.commit_files(its_wave))
            sha = commit_tree(git_dir, tree,
                              its_wave.commit_message or "The owner's change.",
                              who=OWNER, at=deps.clock())
            actions.append(run.actions, kind="commit", project=project, wave=wave,
                           via=VIA_COMMIT, at=deps.clock(),
                           detail={"message": its_wave.commit_message,
                                   "commit": sha})
    give_history(git_dir, tree)
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    _home_config(home)
    _open_up(tree)
    _open_up(home)
    where = {"project": project, "wave": wave}
    keyed = _keyed(guard, arm, most, where)
    transcript = out / f"{project}-w{wave}.transcript.jsonl"
    record = _one_session(
        deps, arm, name=_container(run, project, wave), tree=tree,
        home=home, order=orders.order_text(found, its_wave, "claude-code"),
        transcript=transcript, keyed=keyed)
    _halt_on_empty(run, guard, record.pop("provider_said"), transcript, where,
                   git_dir, tree)
    actions.append(run.actions, kind="order", project=project, wave=wave,
                   via=VIA_SESSION, at=record.pop("started_at"))
    record = {"project": project, "wave": wave, **record,
              **_commit_left(git_dir, tree, f"Order {wave} of {project}: what the"
                             f" session left.", at=deps.clock(), empty=True)}
    _priced(deps, arm, record, most)
    if found.chain and record["commit"]:
        _keep_link(run, project, wave, tree)
    return _stored(stored, record, guard, where, keyed)


def _owner_change(run, git_dir: Path, project: str, wave: int,
                  before: str | None) -> str | None:
    """The commit of the owner's change written for ``wave``, when it stands
    right on what the wave before left; None otherwise."""
    for line in actions.of_plan(actions.read(run.actions), project, wave):
        commit = (line.get("detail") or {}).get("commit") \
            if line["kind"] == "commit" else None
        if commit and before:
            parent = _git(git_dir, "rev-parse", "--verify", "-q", f"{commit}^",
                          check=False).stdout.decode().strip()
            return commit if parent == before else None
    return None


def _stored(path: Path, record: dict, guard, where: dict, keyed) -> dict:
    """Write a session's record, read the Money Guard after it, and for an
    Arm whose money is the key's add what the key's figure rose by."""
    path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    status = guard.check("after-task", **where)
    if keyed:
        record["key_usd"] = _money(_rise(keyed["base"], keyed["counting"], status))
        path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    return record


def _held_to_grade(run, project: str, link: int, commit: str) -> None:
    """Refuse a link while the grade of the one before it is of what that
    link's session left, and its Question Round changed it since. A grade
    that names another commit, or none, is not held to this."""
    grade = run.graded(project, link) or {}
    graded = (grade.get("graded") or {}).get("commit")
    try:
        session = json.loads((run.claude_code / f"{project}-w{link}.json")
                             .read_text(encoding="utf-8")).get("commit")
    except (OSError, ValueError, AttributeError):
        session = None
    if graded and graded == session and graded != commit:
        raise Refused(
            f"{project}, link {link + 1} is given only on what link {link} was"
            f" graded on: the grade of link {link} is of commit {graded[:12]},"
            f" and the link's tree is commit {commit[:12]} since its question"
            f" round. Run `grade --project {project} --wave {link}` again, and"
            f" then give this link")


def _halt_on_empty(run, guard, said: str, transcript: Path, where: dict,
                   git_dir: Path, tree: Path) -> None:
    """Halt the step when the session ended because the provider answered that
    the account is empty. The session is not the Order's attempt: its
    transcript is kept apart and the tree is put back as it was."""
    from scripts.bench import money

    words = money.empty_session(said)
    if not words:
        return
    number = 1
    while Path(f"{transcript}.empty-{number}").exists():
        number += 1
    Path(transcript).replace(f"{transcript}.empty-{number}")
    errors = Path(str(transcript) + ".stderr")
    if errors.exists():
        errors.replace(f"{transcript}.empty-{number}.stderr")
    _restore(git_dir, tree)
    reason = money.empty_reason(
        f"the session of {where['project']}, wave {where['wave']}", words)
    guard.halt(reason, cause=money.EMPTY_CAUSE)
    actions.append(run.actions, kind="halt", project=where["project"],
                   wave=where["wave"], via=VIA_GUARD, detail={"reason": reason})
    raise money.Halted(
        f"{reason}. The session is not counted as the Order's attempt and is"
        f" started again after `resume`")


@contextmanager
def _room_lock(run):
    """One session at a time weighs its room and holds it: two started side
    by side would both see the room the other is about to take."""
    folder = running_dir(run)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".room.lock", "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _held(mark: dict) -> Decimal | None:
    try:
        return Decimal(str(mark["held_usd"]))
    except (KeyError, InvalidOperation, ValueError, TypeError):
        return None


def _hold(path: Path, most: Decimal) -> None:
    """Write into a session's mark the most it may still spend."""
    held = {**_read_mark(path), "held_usd": str(most)}
    spare = path.with_name(f".{path.name}.tmp")
    spare.write_text(json.dumps(held, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(spare, path)


def _room(guard, arm: dict, most: Decimal | None = None, *, run, mark: Path) -> None:
    """Refuse a session that may spend more than its cap has left, and hold
    what it may spend while it runs.

    A session is counted only when it has ended, so the most it may spend
    (`max_usd`, or what is left of it for a Question Round) must fit under
    the cap that counts sessions before it starts — less what every other
    session, Question Round and reviewer's session of the run that runs now
    holds, by its mark: the most it may still spend, held from the moment
    it was let start until its result is recorded and its mark is taken
    away. A mark that an ended harness left holds its room until it is
    removed, since its container may still spend. The marks are read before
    the figure: a session that ends meanwhile writes its result before it
    takes its mark away, so it is counted at least once.
    """
    from scripts.bench import money

    most = Decimal(str(arm["max_usd"])) if most is None else most
    with _room_lock(run):
        others = [found for found in running(run)
                  if Path(found["marker"]) != Path(mark)
                  and _held(found) is not None]
        room = (guard.room_for_session(money.KEY_SOURCES) if money_of(arm) == KEY
                else guard.room_for_session())
        held = sum((_held(found) for found in others), Decimal(0))
        if most > room - held:
            if not others:
                raise money.Refused(
                    f"the session may spend up to {most} USD and the cap that"
                    f" counts Claude Code sessions has {room} USD left: it is"
                    f" not started")
            what = "; ".join(f"{_what(found)}, {found['held_usd']} USD, marked by"
                             f" {found['marker']}" for found in others)
            raise money.Refused(
                f"the session may spend up to {most} USD and the cap that counts"
                f" Claude Code sessions has {room} USD left, of which {held} USD"
                f" are held for what still runs and is not counted yet ({what}):"
                f" it is not started until one of them has recorded its result,"
                f" and a mark whose container no longer runs (`docker ps`) is"
                f" removed by hand")
        _hold(mark, most)


def _one_session(deps: Deps, arm: dict, *, name: str, tree: Path, home: Path,
                 order: str, transcript: Path, final_chars: int = 4000,
                 readonly: bool = False, resume: str | None = None, budget=None,
                 timeout: float | None = None, keyed: dict | None = None) -> dict:
    """Run one session and read what it reported.

    ``order`` is what the session is given on standard input: a Wave's Order,
    the owner's answer of a Question Round, or, for the reviewer, the suite's
    review prompt.

    A session that wrote nothing at all and that no limit ended never started
    — a wrong image, a key file that cannot be read — and is a refusal with
    the container's own complaint: nothing was spent and nothing is recorded.
    One that started and was ended before its result is recorded with the
    most it was allowed to spend, so that the money guard never counts it as
    nothing.
    """
    started = deps.clock()
    options = {"watch": keyed["watch"]} if keyed else {}
    code = deps.shell(command(arm, name=name[:60], tree=deps.host_path(tree),
                              home=deps.host_path(home), readonly=readonly,
                              resume=resume, budget=budget),
                      stdin=order, transcript=transcript,
                      timeout=float(timeout if timeout is not None
                                    else arm.get("timeout") or DEFAULT_TIMEOUT_S),
                      **options)
    try:
        text = transcript.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    found = result(text, final_chars=final_chars)
    if not text.strip() and code not in ("timeout", "limit"):
        try:
            said = Path(str(transcript) + ".stderr").read_text(
                encoding="utf-8", errors="replace").strip()[-400:]
        except OSError:
            said = ""
        raise Refused(f"the session {name} did not start (exit {code})"
                      + (f": {said}" if said else "")
                      + " — nothing is recorded and it can be started again")
    record = {"started_at": started, "exit": code,
              "wall_s": round(deps.clock() - started, 1), **found,
              "provider_said": api_error(text)}
    if code == "limit":
        record["ended_by"] = ((keyed or {}).get("ended") or ["usd"])[0]
    record["limit"] = limit_of(record)
    if found["reported_usd"] is None:
        most = arm["max_usd"] if budget is None else budget
        record.update(reported_usd=float(most), estimated=True)
    return record


# --- the Question Round ----------------------------------------------------------------------


def question_round(deps: Deps, run, suite, guard, project: str, wave: int,
                   answer: str) -> dict:
    """Resume an Order's finished session once, with the owner's answer.

    The round is the same session: its home directory and `--resume`, in a
    second container on the same tree. It is refused when the Order had its
    round, when there is no finished session to resume, when the next wave or
    link was given since, and when what is left of the session's limits — in
    USD and in seconds — or of the step's cap does not allow it. It is
    refused, too, while a session or another round of the project runs, and
    — where the money is the key's — while any session of the run runs.
    """
    if run.arm.get("kind") != "claude-code":
        raise Refused(f"run {run.run_id} is no claude-code arm: a Question Round"
                      f" resumes a coding agent's session")
    if not (answer or "").strip():
        raise Refused("a Question Round gives the session the owner's answer:"
                      " the text is empty")
    with _running(run, project, wave, "the Question Round",
                  _container(run, project, wave, True), time.time()):
        return _question_round(deps, run, suite, guard, project, wave, answer)


def _question_round(deps: Deps, run, suite, guard, project: str, wave: int,
                    answer: str) -> dict:
    arm = run.arm
    found = suite.project(project)
    found.wave(wave)
    out = run.claude_code
    try:
        order = json.loads((out / f"{project}-w{wave}.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        order = None
    if not isinstance(order, dict):
        raise Refused(f"{project}, wave {wave} has no finished session in this arm:"
                      f" a Question Round resumes the Order's session")
    if not order.get("session_id"):
        raise Refused(f"the session of {project}, wave {wave} ended before it"
                      f" reported: there is no finished session to resume")
    held = round_file(run, project, wave)
    if held.exists():
        raise Refused(f"{project}, wave {wave} had its Question Round ({held}):"
                      f" an Order has one")
    if (out / f"{project}-w{wave + 1}.json").exists() or actions.ordered(
            actions.read(run.actions), project, wave + 1):
        raise Refused(f"{project}, wave {wave + 1} was given since: the tree has"
                      f" moved on, and a round of wave {wave} would change it")
    spent = counted_usd(order)
    most = Decimal(str(arm["max_usd"])) - spent
    if most <= 0:
        raise Refused(f"the session of {project}, wave {wave} spent {spent} USD of"
                      f" its limit of {arm['max_usd']} USD: nothing is left for a"
                      f" round")
    limit_s = float(arm.get("timeout") or DEFAULT_TIMEOUT_S)
    left = limit_s - float(order.get("wall_s") or 0)
    if left <= 0:
        raise Refused(f"the session of {project}, wave {wave} ran"
                      f" {order.get('wall_s')} s of its {limit_s:g} s: nothing is"
                      f" left for a round")
    tree, home = out / "trees" / project, out / "homes" / f"{project}-w{wave}"
    git_dir = history_of(run, project)
    if not home.is_dir():
        raise Refused(f"the home of the session of {project}, wave {wave} is gone"
                      f" ({home}): the session cannot be resumed")
    bad = unsafe_entries(tree) + [f"home: {entry}" for entry in unsafe_entries(home)]
    if bad:
        raise Refused(f"the tree or the home the session of {project}, wave {wave}"
                      f" left holds a link or a special file ({', '.join(bad[:5])}):"
                      f" no session is resumed on it")
    commit = last_commit(run, project, wave)
    if commit is None or _head(git_dir) != commit:
        raise Refused(f"what the session of {project}, wave {wave} left has no"
                      f" commit at the head of its history: no round is started"
                      f" on it")
    run.check_policy()
    where = {"project": project, "wave": wave}
    guard.allow("answer", **where)
    _room(guard, arm, most, run=run, mark=running_dir(run) / f"{project}.json")
    give_history(git_dir, tree)
    _home_config(home)
    _open_up(tree)
    _open_up(home)
    keyed = _keyed(guard, arm, most, where)
    transcript = out / f"{project}-w{wave}.round.transcript.jsonl"
    record = _one_session(
        deps, arm, name=_container(run, project, wave, True), tree=tree,
        home=home, order=answer, transcript=transcript, resume=order["session_id"],
        budget=_money(most), timeout=left, keyed=keyed)
    _halt_on_empty(run, guard, record.pop("provider_said"), transcript, where,
                   git_dir, tree)
    started = record.pop("started_at")
    question = (_whole_final(out / f"{project}-w{wave}.transcript.jsonl")
                or str(order.get("final") or ""))
    total = record.get("reported_usd")
    if not record.get("estimated") and total is not None:
        # Claude Code's figures of a resumed session go on from the total the
        # session saved: the round's own are what was added to them.
        record.update(reported_total=total, reported_usd=_money(max(
            Decimal(0), Decimal(str(total))
            - Decimal(str(order.get("reported_usd") or 0)))),
            model_usage=_usage_since(record.get("model_usage"),
                                     order.get("model_usage")))
    actions.append(run.actions, kind="answer", project=project, wave=wave,
                   session=str(order["session_id"]), via=VIA_ROUND, at=started,
                   detail={"question": question, "answer": answer})
    record = {"project": project, "wave": wave, "question": question,
              "answer": answer, **record,
              **_commit_left(git_dir, tree, f"Order {wave} of {project}: what the"
                             f" Question Round changed.", at=deps.clock(),
                             empty=False)}
    _priced(deps, arm, record, most)
    if found.chain and record["commit"]:
        _keep_link(run, project, wave, tree)
    return _stored(held, record, guard, where, keyed)


def _whole_final(transcript: Path) -> str:
    """A session's final message, whole, from its transcript."""
    try:
        return result(transcript.read_text(encoding="utf-8", errors="replace"),
                      final_chars=10_000_000)["final"]
    except OSError:
        return ""


def review_session(deps: Deps, run, guard, arm: dict) -> dict:
    """The blind review's own session: the prompt, on the blinded trees.

    ``arm`` is a claude-code arm given for the review. The session is guarded
    and counted like any other; its cost is stored as `claude-code/review.json`
    and its answer — the one JSON object the prompt asks for — as
    `review/answer.json`, which `review-score` reads.
    """
    if arm.get("kind") != "claude-code":
        raise Refused("the blind review is read by a claude-code arm")
    trees, stored = run.review / "trees", run.claude_code / "review.json"
    if not trees.is_dir():
        raise Refused(f"run {run.run_id} has no blinded trees: `review-prepare`"
                      f" makes them")
    if stored.exists():
        raise Refused(f"the blind review of run {run.run_id} was read already"
                      f" ({stored})")
    run.check_policy()
    with _running(run, None, None, "the reviewer's session",
                  f"bench-{run.run_id}-review", time.time(), name=THE_REVIEW,
                  keyed=False):
        return _review_session(deps, run, guard, arm, trees, stored)


def _review_session(deps: Deps, run, guard, arm: dict, trees: Path,
                    stored: Path) -> dict:
    guard.allow("order")
    _room(guard, arm, run=run, mark=running_dir(run) / f"{THE_REVIEW}.json")
    home = run.claude_code / "homes" / "review"
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    _open_up(home)
    record = _one_session(
        deps, arm, name=f"bench-{run.run_id}-review", tree=trees, home=home,
        order=(run.review / "prompt.txt").read_text(encoding="utf-8"),
        transcript=run.claude_code / "review.transcript.jsonl",
        final_chars=1_000_000, readonly=True)
    record.pop("started_at")
    record.pop("provider_said")
    answer = record.pop("final")
    (run.review / "answer.json").write_text(answer, encoding="utf-8")
    stored.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    guard.check("after-task")
    return record
