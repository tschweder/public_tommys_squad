#!/usr/bin/env python3
"""run_public_source.py — the public-source pass's operator command.

Three things, in this order:

1. **Import** the case's repository into the deployment's own Forgejo if it is
   not there, and create the case's branch at its base commit — the import operator
   step, reused rather than re-implemented. It is idempotent: a second run
   changes nothing.
2. **Build the prompt** from the case, which pins the Acceptance Command, the
   base commit, the profiles and the plan shape, and quote the issue's own text
   byte-for-byte as data.
3. **Record it, then wait for the Task the Planner files.** The prompt is written
   into the pass's evidence directory for the **human** to give the Planner
   through the panel's Planning view (a prompt the human
   gives it); the pass does not start a Planner session. The Task the Planner
   files is then read from the queue, recorded verbatim beside the prompt, and
   the human's own release command is printed.

        python3 scripts/run_public_source.py author --case <slug>
        python3 scripts/run_public_source.py author --case <slug> --dry-run
        python3 scripts/run_public_source.py lessons --pass <id>

The pass **never releases a Task** and runs no Stage: it writes a prompt, waits
and reads the queue. Releasing is the human's own action, and the
command this prints is theirs to run. It never merges, never pushes and never
writes to a foreign host: the only forge it talks to is the deployment's own.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cases, config, db, lesson_detector, public_source, queue, workspace  # noqa: E402
from agentctl import lessons as lesson_store  # noqa: E402
from agentctl.forgejo import ApiError, ForgejoClient  # noqa: E402
from agentctl.public_source import PublicSourceRefused  # noqa: E402

from scripts import import_case  # noqa: E402

#: One file per case: its manifest.
CASES_DIR = ROOT / "config" / "cases"


def _client() -> ForgejoClient:
    """The deployment's own forge, with the bot token.

    The token travels in the client's Authorization header and nowhere else: it
    is read from its own file, never from a URL, an argv or a log line.
    """
    settings = config.forgejo()
    token = Path(settings.bot_token_path).read_text(encoding="utf-8").strip()
    return ForgejoClient(settings.internal_url, token=token)


def _deps(settings) -> SimpleNamespace:
    """The pass's own dependency bundle: the forge, the Git identity and the URL.

    Built here rather than read inside ``public_source`` for the reason the
    grader takes ``deps``: the credential is resolved once, at the edge, and the
    module never parses configuration itself.
    """
    token = Path(settings.bot_token_path).read_text(encoding="utf-8").strip()
    return SimpleNamespace(
        forge=ForgejoClient(settings.internal_url, token=token),
        forge_url=settings.internal_url,
        git_user=settings.bot_user,
        git_token=token,
    )


def _repo_url(settings, case: dict) -> str:
    """The case's repository in the deployment's own Forgejo — never upstream."""
    return f"{settings.internal_url.rstrip('/')}/{case['repo']}.git"


def _manifest(case: dict) -> dict:
    """The three keys the import step reads, from the case's own manifest."""
    return {"slug": case["slug"], "repo": case["repo"],
            "clone_addr": case["clone_addr"], "base_commit": case["base_commit"]}


def author(args) -> int:
    """One case's Task authored and recorded; the human's release command printed."""
    case = cases.load_case(CASES_DIR / f"{args.case}.yaml")

    if args.dry_run:
        for line in import_case.run(_manifest(case), client=_client(), dry_run=True):
            print(line, flush=True)
        print(f"run_public_source: prompt for {case['slug']} — would be written and"
              f" handed to the Planner", flush=True)
        return 0

    try:
        for line in import_case.run(_manifest(case), client=_client()):
            print(line, flush=True)

        connection = db.connect("builder")
        try:
            project = public_source.project_for(connection, case)
            prompt = public_source.planner_prompt(case, project["slug"])

            # Write it before the wait, so the file is there the moment the human
            # is told to read it; ``author`` records the same bytes again.
            directory = public_source.evidence_dir(case)
            directory.mkdir(parents=True, exist_ok=True)
            prompt_path = directory / "prompt.md"
            prompt_path.write_text(prompt, encoding="utf-8")
            print(f"run_public_source: prompt written to {prompt_path}", flush=True)
            print("run_public_source: give it to the Planner in the planning view now"
                  " — the channel a prompt reaches it through — and leave it to"
                  " file the Task. The pass is waiting for that Task.", flush=True)

            record = public_source.author(connection, case, prompt=prompt)
        finally:
            connection.close()
    except (PublicSourceRefused, ApiError, config.ConfigError, OSError) as error:
        print(f"run_public_source: {error}", flush=True)
        return 1

    task = record["task"]
    print(f"run_public_source: Task {task['id']} filed by the Planner and parked"
          f" (created_by={task['created_by']}); recorded to {record['task_path']}",
          flush=True)
    print("run_public_source: releasing it is the human's own action, and this pass"
          " never takes it. Run:", flush=True)
    print(f"    agentctl approve {task['id']} && agentctl release {task['id']}",
          flush=True)
    print("    (or press Approve, then Release, on the Task in the panel's board).",
          flush=True)
    return 0


def lessons(args) -> int:
    """Record the lessons the detector computes from the pass's own facts.

    ``lessons --pass <id>`` reads the pass's own rows of ``pass_records`` — the
    Task the Planner filed and the grade the pass computed — and turns the fixed
    rules over them into one insert-only lesson per ``(case, gate, signature)``
    through the lesson store. It spends no tokens, reaches no model and reaches no
    network, and it decides nothing: it runs when the human
    asks, never automatically during a run.
    """
    connection = db.connect("builder")
    try:
        found = lesson_detector.detect(connection, args.pass_id)
        for lesson in found:
            lesson_store.record(
                connection, pass_id=args.pass_id, case_slug=lesson["case_slug"],
                task_id=lesson["task_id"], epoch=lesson["epoch"],
                stage=lesson["stage"], gate=lesson["gate"], reason=lesson["reason"],
                signature=lesson["signature"], evidence=lesson["evidence"])
    finally:
        connection.close()

    print(f"run_public_source: {len(found)} lesson(s) computed from the pass"
          f" {args.pass_id!r} own facts and recorded", flush=True)
    for lesson in found:
        print(f"    {lesson['case_slug']}  {lesson['gate']}  {lesson['signature']}"
              f"  {lesson['reason']}", flush=True)
    return 0


def upstream(args) -> int:
    """Upstream mode: today's base, a patch, and the human's judgement.

    ``upstream --case <slug>`` runs the same path as the historical mode with the
    base taken from **today**: resolve the default branch's tip and record it,
    import the repository and create the case branch there, hand the Planner the
    pinned prompt, record the Task it files, and print the human's release
    command. With ``--task`` — once the human has released it and the builder has
    opened the pull request — the pass grades with :func:`grade_upstream` and
    writes the patch for the human, then stops. Nothing is submitted: the patch
    is a file, and this mode can never say the issue is solved.
    """
    case = cases.load_case(CASES_DIR / f"{args.case}.yaml")
    if case["mode"] != "upstream":
        print(f"run_public_source: the case {case['slug']} is not an upstream case;"
              f" upstream mode is for an issue that is still open", flush=True)
        return 1
    try:
        settings = config.forgejo()
        repo_url = _repo_url(settings, case)
        if args.task is not None:
            return _upstream_grade(args, case, settings, repo_url)
        return _upstream_author(args, case, settings, repo_url)
    except (PublicSourceRefused, ApiError, config.ConfigError, OSError) as error:
        print(f"run_public_source: {error}", flush=True)
        return 1


def _upstream_author(args, case: dict, settings, repo_url: str) -> int:
    """Resolve today's base, import, and author the Task the Planner files."""
    taken = public_source.upstream_case(case, repo_url=repo_url)
    print(f"run_public_source: base for {case['slug']} is {taken['base_commit']}"
          f" ({taken['default_branch']}), taken {taken['taken_at']} — today's"
          f" default-branch tip; this case moves between runs", flush=True)

    manifest = {**_manifest(case), "base_commit": taken["base_commit"]}
    if args.dry_run:
        for line in import_case.run(manifest, client=_client(), dry_run=True):
            print(line, flush=True)
        print(f"run_public_source: upstream prompt for {case['slug']} — would be"
              f" written and handed to the Planner", flush=True)
        return 0

    pinned_case = dict(case, base_commit=taken["base_commit"])
    for line in import_case.run(manifest, client=_client()):
        print(line, flush=True)

    connection = db.connect("builder")
    try:
        project = public_source.project_for(connection, pinned_case)
        prompt = public_source.planner_prompt(pinned_case, project["slug"])
        directory = public_source.evidence_dir(pinned_case)
        directory.mkdir(parents=True, exist_ok=True)
        prompt_path = directory / "prompt.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        print(f"run_public_source: prompt written to {prompt_path}", flush=True)
        print("run_public_source: give it to the Planner in the planning view now,"
              " and leave it to file the Task. The pass is waiting for that Task.",
              flush=True)
        authored = public_source.author(connection, pinned_case, prompt=prompt)
    finally:
        connection.close()

    task = authored["task"]
    print(f"run_public_source: Task {task['id']} filed by the Planner and parked"
          f" (created_by={task['created_by']}); recorded to {authored['task_path']}",
          flush=True)
    print("run_public_source: releasing it is the human's own action, and this pass"
          " never takes it. Run:", flush=True)
    print(f"    agentctl approve {task['id']} && agentctl release {task['id']}",
          flush=True)
    print("run_public_source: after the pull request is open, write the patch with:",
          flush=True)
    print(f"    python3 scripts/run_public_source.py upstream --case {case['slug']}"
          f" --task {task['id']}", flush=True)
    return 0


def _upstream_grade(args, case: dict, settings, repo_url: str) -> int:
    """Grade the released Task's head and write the patch, then stop."""
    deps = _deps(settings)
    connection = db.connect("builder")
    work: Path | None = None
    try:
        task = queue.task(connection, args.task)
        if task is None:
            raise PublicSourceRefused(f"Task {args.task} is not in the queue")
        grade = public_source.grade_upstream(connection, case, task, deps=deps)
        print(f"run_public_source: {case['slug']} graded {grade['verdict']} on"
              f" {grade['head_sha'][:12]} — this mode can never say the patch solves"
              f" the issue; read the diff and the issue yourself", flush=True)
        print(f"run_public_source: evidence at {grade['evidence_path']}", flush=True)

        work = Path(tempfile.mkdtemp(prefix="tomsquad-upstream-patch-"))
        checkout = workspace.Checkout(
            work / "repo", clone_url=repo_url, username=settings.bot_user,
            token=deps.git_token, branch="case/upstream-patch")
        checkout.path.mkdir(parents=True, exist_ok=True)
        checkout._run("clone", "--quiet", repo_url, ".", auth=True)
        path = public_source.patch(task, checkout=checkout)
    finally:
        connection.close()
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)

    print(f"run_public_source: patch for Task {task['id']} written to {path}",
          flush=True)
    print(f"run_public_source: the issue is {case['issue']}; nothing is submitted —"
          f" the patch is a file and the human decides", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    author_p = sub.add_parser(
        "author",
        help="Import the case, build and record its prompt, and record the Task"
             " the Planner files.")
    author_p.add_argument("--case", required=True,
                          help="the case's slug, as its manifest file names it")
    author_p.add_argument("--dry-run", action="store_true",
                          help="print what it would do, and write nothing")
    author_p.set_defaults(run=author)

    lessons_p = sub.add_parser(
        "lessons",
        help="Compute the pass's lessons from its own queue facts and record them"
             " through the insert-only lesson store.")
    lessons_p.add_argument("--pass", dest="pass_id", required=True,
                           help="the pass to read: the case's slug unless the"
                                " operator named one")
    lessons_p.set_defaults(run=lessons)

    upstream_p = sub.add_parser(
        "upstream",
        help="Upstream mode: take today's default-branch tip as the base, author"
             " the Task, then grade the pull request's head and write a patch.")
    upstream_p.add_argument("--case", required=True,
                            help="the upstream case's slug, as its manifest names it")
    upstream_p.add_argument("--task", type=int,
                            help="grade this released Task and write its patch; omit"
                                 " to author with today's base")
    upstream_p.add_argument("--dry-run", action="store_true",
                            help="resolve the base and print what it would do")
    upstream_p.set_defaults(run=upstream)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
