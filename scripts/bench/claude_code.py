"""claude_code.py — the arm that runs Claude Code alone: one fresh session per order.

The other arm of a comparison is a single coding agent with no squad around
it. It gets the same order a Planner gets — the suite's own text for this arm,
which tells it that nobody answers questions — in a fresh, non-interactive
session, works in a tree of its own, and leaves the result there. The next
wave's session starts from that tree with the owner's change applied, and
knows nothing of the session before it.

Everything of the deployment is given at run time, in the arm's file
(arms.py): the model, the image that holds Claude Code, the Docker network
and proxy through which it reaches its provider, and the file that holds its
key. The session's container gets the tree and a home directory and nothing
else: no Docker socket, no host network unless the arm names one.

What is recorded per session, in the run's `claude-code/` directory: the
transcript as the session wrote it, and a result file with the wall time and
what the session reported for itself — its cost, its turns, how it ended, its
last message. The money guard counts that reported cost, and is read after
every session. A session that was ended before it reported anything is
counted with the most it was allowed to spend (`max_usd`), marked as an
estimate; one that never started is not recorded and can be started again.

The tree a session leaves is a model's output. Before it is used again it is
walked without following anything, and a link or a special file in it refuses
the next session: the harness never writes, reads or changes a mode through
one.

In the Action Log an order to this arm is one decision, as it is for a squad
arm, and so is the owner's commit that begins a later wave. There is nothing
else for the owner to do: that is one of the unequal conditions every report
names.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable

from scripts.bench import actions, orders

TOOLS = "Bash,Read,Edit,Write,Glob,Grep,WebSearch,WebFetch"
DEFAULT_USER = "10001:10001"
DEFAULT_TIMEOUT_S = 1800
#: The checkout's path on the host, when the harness runs in a container: the
#: Docker daemon mounts host paths, not the container's.
HOST_ROOT_ENV = "BENCH_HOST_ROOT"

VIA_SESSION = "harness: one fresh Claude Code session with the suite's order"
VIA_COMMIT = "harness: the suite's change written into the arm's tree"


class Refused(RuntimeError):
    """The session was not started; one sentence says why."""


def command(arm: dict, *, name: str, tree, home, readonly: bool = False) -> list[str]:
    """The `docker run` that is one sealed, non-interactive session.

    The order arrives on standard input. ``tree`` and ``home`` are paths the
    Docker daemon can mount; ``readonly`` mounts the tree so that the session
    can read and run it and change nothing.
    """
    argv = ["docker", "run", "--rm", "-i", "--name", name,
            "--network", str(arm.get("network") or "none"),
            "--user", str(arm.get("user") or DEFAULT_USER),
            "-e", "HOME=/home/worker"]
    if arm.get("proxy"):
        argv += ["-e", f"HTTPS_PROXY={arm['proxy']}", "-e", f"HTTP_PROXY={arm['proxy']}"]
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
    argv += ["--model", str(arm["model"])]
    if arm.get("effort"):
        argv += ["--effort", str(arm["effort"])]
    argv += ["--output-format", "stream-json", "--verbose", "--tools", tools,
             "--allowedTools", tools, "--permission-mode", "acceptEdits"]
    if arm.get("max_usd") is not None:
        argv += ["--max-budget-usd", str(arm["max_usd"])]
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


def _shell(argv, *, stdin: str, transcript, timeout: float):
    """Run one session; its exit code, or "timeout" when it was ended.

    What the container wrote to standard error is kept beside the transcript.
    """
    errors = Path(str(transcript) + ".stderr")
    with Path(transcript).open("w", encoding="utf-8") as sink, \
            errors.open("w", encoding="utf-8") as complaints:
        try:
            return subprocess.run(argv, input=stdin, stdout=sink, stderr=complaints,
                                  text=True, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            name = argv[argv.index("--name") + 1]
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            return "timeout"


def _host_path(path) -> str:
    """A path of this checkout as the Docker daemon sees it."""
    root = Path(__file__).resolve().parent.parent.parent
    host = os.environ.get(HOST_ROOT_ENV, "")
    path = Path(path).resolve()
    if host and root in path.parents:
        return str(Path(host) / path.relative_to(root))
    return str(path)


@dataclass
class Deps:
    shell: Callable[..., object] = _shell
    clock: Callable[[], float] = time.time
    host_path: Callable[[Path], str] = field(default=_host_path)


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
            if not os.path.islink(Path(folder) / name):
                os.chmod(Path(folder) / name, 0o666)


def session(deps: Deps, run, suite, guard, project: str, wave: int) -> dict:
    """Give one order to a fresh session and record what it left.

    Wave 1 starts from the project's seed. A later wave starts from the tree
    the wave before it left, with the owner's commit of this wave written in.
    """
    arm = run.arm
    if arm.get("kind") != "claude-code":
        raise Refused(f"run {run.run_id} is no claude-code arm")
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
    _room(guard, arm)
    tree = out / "trees" / project
    home = out / "homes" / f"{project}-w{wave}"
    if wave == 1:
        shutil.rmtree(tree, ignore_errors=True)
        tree.mkdir(parents=True)
        _write(tree, orders.seed_files(found))
    else:
        bad = unsafe_entries(tree)
        if bad:
            raise Refused(
                f"the tree wave {wave - 1} left for {project} holds a link or a"
                f" special file ({', '.join(bad[:5])}): the harness writes"
                f" nothing through it and starts no session on it")
        committed = bool(its_wave.commit is not None and not any(
            line["kind"] == "commit" for line in actions.of_plan(
                actions.read(run.actions), project, wave)))
        if committed:
            for directory in its_wave.commit_replaces:
                shutil.rmtree(tree / directory, ignore_errors=True)
            _write(tree, orders.commit_files(its_wave))
            actions.append(run.actions, kind="commit", project=project, wave=wave,
                           via=VIA_COMMIT, at=deps.clock(),
                           detail={"message": its_wave.commit_message})
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    _open_up(tree)
    _open_up(home)
    record = _one_session(
        deps, arm, name=f"bench-{run.run_id}-{project}-w{wave}", tree=tree,
        home=home, order=orders.order_text(found, its_wave, "claude-code"),
        transcript=out / f"{project}-w{wave}.transcript.jsonl")
    actions.append(run.actions, kind="order", project=project, wave=wave,
                   via=VIA_SESSION, at=record.pop("started_at"))
    record = {"project": project, "wave": wave, **record}
    stored.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    guard.check("after-task", project=project, wave=wave)
    return record


def _room(guard, arm: dict) -> None:
    """Refuse a session that may spend more than its cap has left.

    A session is counted only when it has ended, so the most it may spend
    (`max_usd`) must fit under the cap that counts sessions before it starts.
    """
    from scripts.bench import money

    most, room = Decimal(str(arm["max_usd"])), guard.room_for_session()
    if most > room:
        raise money.Refused(
            f"the session may spend up to {most} USD and the cap that counts"
            f" Claude Code sessions has {room} USD left: it is not started")


def _one_session(deps: Deps, arm: dict, *, name: str, tree: Path, home: Path,
                 order: str, transcript: Path, final_chars: int = 4000,
                 readonly: bool = False) -> dict:
    """Run one session and read what it reported.

    ``order`` is what the session is given on standard input: a Wave's Order,
    or, for the reviewer, the suite's review prompt.

    A session that wrote nothing at all never started — a wrong image, a key
    file that cannot be read — and is a refusal with the container's own
    complaint: nothing was spent and nothing is recorded. One that started and
    was ended before its result is recorded with the most it was allowed to
    spend, so that the money guard never counts it as nothing.
    """
    started = deps.clock()
    code = deps.shell(command(arm, name=name[:60], tree=deps.host_path(tree),
                              home=deps.host_path(home), readonly=readonly),
                      stdin=order, transcript=transcript,
                      timeout=float(arm.get("timeout") or DEFAULT_TIMEOUT_S))
    try:
        text = transcript.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    found = result(text, final_chars=final_chars)
    if not text.strip():
        try:
            said = Path(str(transcript) + ".stderr").read_text(
                encoding="utf-8", errors="replace").strip()[-400:]
        except OSError:
            said = ""
        raise Refused(f"the session {name} did not start (exit {code})"
                      + (f": {said}" if said else "")
                      + " — nothing is recorded and it can be started again")
    record = {"started_at": started, "exit": code,
              "wall_s": round(deps.clock() - started, 1), **found}
    if found["reported_usd"] is None:
        record.update(reported_usd=float(arm["max_usd"]), estimated=True)
    return record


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
    guard.allow("order")
    _room(guard, arm)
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
    answer = record.pop("final")
    (run.review / "answer.json").write_text(answer, encoding="utf-8")
    stored.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    guard.check("after-task")
    return record
