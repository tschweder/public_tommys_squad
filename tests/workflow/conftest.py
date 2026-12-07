"""tests/workflow/conftest.py — the live workflow suite's foundation.

**This suite spends money.** It talks to a real model through the Planner's real
endpoint, creates a real Forgejo repository and a real project row, and it can
take many minutes. It runs only under ``TOMSQUAD_WORKFLOW=1``; no tier, no
``--full`` and no ``--browser`` collects it, and ``tests/test_workflow_suite.py``
proves that on every gate. Every skip message here says what the run would do.

---

THE ANSWER TO THE QUESTION
==========================

*How does a prompt reach the Planner, mechanically, and can a test deliver one?*

**It can. The interface is TPH's own HTTP surface**, the one the panel's chat
uses through the panel's reverse proxy: a session, a
message, and the session's own events.

The path a test takes here is the route the panel takes:

1. ``POST /sessions`` with the panel's service token (``TPH_PANEL_TOKEN``,
   the one credential TPH and the panel share) creates a Planner session.
2. ``POST /sessions/<id>/messages`` starts one turn, which costs money.
3. ``GET /sessions/<id>/events`` and the token counts the turn recorded
   (``planner_events``) are what the run asserts from.

What the test does **not** do is invent a Task: the Task asserted below was
filed by the Planner's own board tool, and ``tasks.created_by`` says so.

WHAT IS AVAILABLE FOR COST
==========================

**The Planner's token counts ARE readable, from TPH's own session store.**
Every model request a Planner turn makes is a ``planner_events`` row
carrying its prompt and completion tokens, so a run prices its
own Planner turn from the Queue. The
reading below is the session's own rows, and it names the source it read.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent

from _support import requires_workflow  # noqa: E402,F401  (the marker)

WORKFLOW = requires_workflow

#: How often the run's sampler looked at a live container. The recorder needs it
#: because a Sandbox read is only possible when a container outlives the poll: the
#: run this records had containers that lived less than a second, and the reason
#: belongs in the document rather than in a shrug.
SAMPLER_POLL_S = 1.5

#: The keys a run needs, by name and in the order a human would set them. They
#: are read through ``agentctl.config``'s own resolution — never by parsing
#: ``.env`` here — and a missing one is a refusal naming the key, never a
#: default invented to make the run start.
REQUIRED_KEYS = (
    "POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
    "BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD",
    "TPH_PANEL_TOKEN",
    "FORGEJO_ROOT_URL", "FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD",
    "FORGEJO_BOT_USER",
)

#: A teardown that ran by default would delete the evidence of the run it is
#: cleaning up after. It is opt-in through this switch, and the fixture PRINTS
#: the commands to run it by hand when it is off.
TEARDOWN = "TOMSQUAD_WORKFLOW_TEARDOWN"

#: TPH is only on the Compose network, publishes no port,
#: and every route but ``/health`` requires the panel's token.
TPH_HOST = "tph"
TPH_PORT = 8092
TPH_TOKEN_HEADER = "X-TPH-Token"
FORGEJO_INTERNAL = "http://forgejo:3000"

#: One turn is the whole budget. The Planner costs money per exchange, and this
#: suite asks for exactly one; the counter below refuses a second rather than
#: trusting the number of tests that happen to ask for the fixture.
PROMPT_BUDGET = 1

_prompts_sent = 0

#: The paths the manager repository owns, hashed before and after the run. A
#: workflow test writes to none of them; the session-scoped fixture proves it.
MANAGED_PATHS = ("profiles", "prompts", "config", "projects")


# --- the .env guard ------------------------------------------------------------


class WorkflowRefused(RuntimeError):
    """The run cannot start, and nothing was created to find that out.

    Raised rather than skipped, so the refusal is a value a test can assert on:
    a skip's message is read by nobody, and this is the one message a person
    gets when their deployment is half-configured.
    """


def refusal_for(name, value) -> str:
    """One sentence: the key's name, whether it is unset or a placeholder, and
    how to set it.

    The value is never in it — not the placeholder, not a fragment of a real
    one. ``config.require`` is what decided this was unusable; this only says so
    in words a person can act on before they have started the stack.
    """
    why = ("is not set" if value is None
           else "is set to a placeholder rather than a value")
    return (f"The live workflow suite needs {name} in .env: {name} {why}. "
            f"Set it in .env, start the stack again, and run the suite with "
            f"TOMSQUAD_WORKFLOW=1. Nothing has been created.")


def check_env():
    """Every key this run needs, resolved through ``agentctl.config``, or refuse.

    The guard is the session fixture every other one in this directory depends
    on, which is what makes the refusal *before* anything is created: a
    deployment missing a key cannot have made a Forgejo repository on its way to
    failing. It reads no ``.env`` of its own and invents no default.
    """
    from agentctl import config

    resolved = {}
    for name in REQUIRED_KEYS:
        try:
            resolved[name] = config.require(name)
        except config.ConfigError:
            raise WorkflowRefused(refusal_for(name, os.environ.get(name))) from None
    return resolved


@pytest.fixture(scope="session")
def workflow_env():
    """The keys, or a skip that says exactly which one and why.

    A skip rather than a failure, because the switch ``TOMSQUAD_WORKFLOW=1`` is
    the human's statement that the keys are there; if they are not, the run is
    absent rather than broken. The sentence names the key and never a value.
    """
    try:
        return check_env()
    except WorkflowRefused as error:
        pytest.skip(str(error))


# --- TPH's own surface, as the panel uses it ---------------------------------


class TphRefused(RuntimeError):
    """TPH answered, and the answer was no."""


class TphSession:
    """A Planner session, driven over TPH's own HTTP surface.

    Three requests are the whole of it: create a session, send one message
    (which starts one turn, in a worker thread, and returns at once), and read
    the session's events. The token is the panel's own service token: it is
    never put in an error message, an assertion, a log line or a repr, and every
    message here names the *request*.
    """

    def __init__(self, token: str):
        self._token = token

    @classmethod
    def open(cls, timeout=60):
        """The panel's service token, as ``.env`` holds it."""
        token = os.environ.get("TPH_PANEL_TOKEN", "")
        if not token:
            raise TphRefused("TPH_PANEL_TOKEN is not set: TPH has no login of its own")
        return cls(token)

    def call(self, method: str, path: str, payload=None, timeout=120):
        """One request to TPH, and its JSON answer or a named refusal."""
        status, _headers, body = _http(
            method, path, {TPH_TOKEN_HEADER: self._token},
            body=json.dumps(payload).encode() if payload is not None else None,
            timeout=timeout)
        if status != 200:
            raise TphRefused(f"{method} {path} answered HTTP {status}")
        return json.loads(body) if body else {}

    def create_session(self, project: str, title: str = "workflow run") -> str:
        """One Planner session over a Target Project."""
        return self.call("POST", "/sessions",
                         {"project": project, "title": title})["id"]

    def prompt(self, session_id: str, text: str, timeout=120) -> None:
        """Deliver one message. This is the call that costs money."""
        global _prompts_sent
        if _prompts_sent >= PROMPT_BUDGET:
            raise RuntimeError(
                f"the workflow suite's budget is {PROMPT_BUDGET} Planner turn(s) and "
                f"it has been spent. Fix the code that asked for a second rather than "
                f"sending one: this suite spends real money."
            )
        _prompts_sent += 1
        self.call("POST", f"/sessions/{session_id}/messages", {"content": text},
                  timeout=timeout)

    def events(self, session_id: str, timeout=60) -> list[dict]:
        """The session's own events, in ``seq`` order."""
        return self.call("GET", f"/sessions/{session_id}/events",
                         timeout=timeout).get("events", [])


def _http(method, path, headers=None, body=None, timeout=60):
    import http.client

    conn = http.client.HTTPConnection(TPH_HOST, TPH_PORT, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def _header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


# --- the temporary project ------------------------------------------------------


@pytest.fixture(scope="session")
def temporary_project(workflow_env, tmp_path_factory):
    """A real project, for a real Planner, in a real forge — left behind.

    A project file is a YAML file with ``PROJECT_KEYS``
    (``agentctl/projects.py:18``) and ``load_project`` takes a **path**, so the
    file is written under the test's own temporary directory and never into the
    manager repository — where ``profiles/``, ``prompts/``, ``config/`` and
    ``projects/`` are hashed by ``manager_repo_unchanged`` to prove it.

    The forge side is ``bootstrap.ensure_project`` — the real organisation, repo,
    collaborator, labels and branch protection, idempotent — and the queue side
    is ``projects.sync_projects``, the one writer of the ``projects`` table.

    Deliberately **not** deleted: a run that removes its own evidence is a run
    nobody can debug. The teardown is opt-in and the fixture prints the
    commands that do it.
    """
    from agentctl import bootstrap, config, forgejo, projects

    slug = f"workflow-{uuid.uuid4().hex[:8]}"
    admin_user = workflow_env["FORGEJO_ADMIN_USER"]

    # Copied from a real project rather than invented: the deployment's own
    # default branch and Worker image, so the temporary project is a real one.
    with conn() as connection:
        template = _real_project(connection)

    body = {
        "slug": slug,
        # The admin account's own repository. `ensure_project` creates an
        # organisation for every *other* owner (`bootstrap.py:78`), and a
        # temporary project should not leave a new organisation behind for
        # `--teardown` to find.
        "owner": admin_user,
        "repo": f"{slug}-sandbox",
        "default_branch": template["default_branch"],
        "concurrency_limit": 1,
        "worker_image": template["worker_image"],
        "protected_paths": [],
        # Opted **out**, deliberately: a code Task would otherwise write
        # documentation units into this repository, and a throwaway
        # repository is not a place to maintain prose.
        "docs": {"enabled": False, "directory": "docs"},
    }
    path = tmp_path_factory.mktemp("workflow-project") / f"{slug}.yaml"
    path.write_text(_as_yaml(body), encoding="utf-8")
    project = projects.load_project(path)          # the real loader, the real rules

    settings = config.forgejo()
    admin = forgejo.ForgejoClient(
        FORGEJO_INTERNAL, basic=(admin_user, workflow_env["FORGEJO_ADMIN_PASSWORD"]))
    bootstrap.ensure_project(admin, project, settings.bot_user, admin_user)
    with conn() as connection:
        projects.sync_projects(connection, [project])

    if os.environ.get(TEARDOWN) == "1":
        _teardown(admin, project, slug)
    else:
        print(f"\n[workflow] the temporary project was left in place, on purpose. "
              f"To remove it:\n"
              f"  TOMSQUAD_WORKFLOW_TEARDOWN=1 docker compose run --rm -e "
              f"TOMSQUAD_WORKFLOW=1 -e {TEARDOWN}=1 check "
              f"\"python3 -m pytest -q -m live tests/workflow\"\n"
              f"  or by hand: delete the Forgejo repository "
              f"{project['owner']}/{project['repo']} and the queue row "
              f"projects.slug='{slug}'.")
    return project


# --- the run record -----------------------------------------------------
#
# What the run did, in a form a recorder can render into a document — and
# nothing else. The rule this file exists to keep:
#
#   **A test's own result is the only source of its row. Nothing is inferred
#   from a passing suite.**
#
# So every fact below is read back out of the run's own rows — `tasks`,
# `attempts`, `events`, Forgejo's pull request — and the *stage table is derived
# from those facts by the recorder*, never transcribed here. A stage the
# deployment could not exercise is therefore a fact the recorder decides, and a
# suite that quietly passed cannot invent one.

#: The record's **shape and place** live here; the writing does not.
#:
#: A conftest fixture cannot resolve a fixture defined in a *test module* — pytest
#: scopes conftest-level resolution to conftest and plugin fixtures, so asking for
#: ``workflow_run`` from here fails with "fixture not found" even when the module
#: that owns it was collected, and the run has already happened by then. So
#: ``build_record`` and :func:`record_path` are here (one owner for the record's
#: shape) and ``tests/workflow/test_run_record.py`` owns the fixture
#: that writes it, because that is the module which can see the run.
RECORD_NAME = "workflow-last-run.json"


def record_path() -> Path:
    """The one path both the writer and the recorder compute."""
    return Path(os.environ.get("TEMP") or os.environ.get("TMPDIR") or "/tmp") / RECORD_NAME


def _iso(value):
    """A timestamp as ISO-8601, or the empty string — the recorder's sections
    carry a blank where a run recorded nothing."""
    return value.isoformat() if value is not None else ""


def _attempt_rows(run, refusals=None) -> list:
    """Each attempt as a row, with the two strings kept **apart**.

    ``attempts.reason`` is a *composition* ``agentctl/carry.py:631`` built from the
    endpoint's own error detail plus the profile it asked; the classification —
    ``{"reason": "model", "profile": "testwriter-small"}`` — is in
    ``events.scheduler.endpoint_refused``. Recording only the composed string
    teaches a reader to go looking for a missing profile, and the file is right
    there.

    The classification arrives as an argument because ``read_events`` filters to
    the kinds the run watches, and an endpoint refusal is not one of them: the first
    version of this record printed ``{}`` next to a reason string, which is a
    document claiming two facts and holding one.
    """
    if refusals is None:
        refusals = {}
        for event in run.events or []:
            if event.get("kind") == "scheduler.endpoint_refused":
                payload = event.get("payload") or {}
                refusals = {"reason": payload.get("reason"),
                            "profile": payload.get("profile")}
                break
    rows = []
    for row in run.attempts or []:
        rows.append({
            "n": row.get("attempt_no"),
            "outcome": row.get("outcome"),
            "reason": row.get("reason"),
            "refused": dict(refusals),
            "duration_ms": row.get("duration_ms"),
            "tokens_in": row.get("tokens_in"),
            "tokens_out": row.get("tokens_out"),
            "turns": row.get("turns"),
            "tests_total": row.get("tests_total"),
            "tests_failed": row.get("tests_failed"),
            "tests_errors": row.get("tests_errors"),
            "exit_code": row.get("exit_code"),
            "model": row.get("model_id"),
            "started_at": _iso(row.get("started_at")),
            "finished_at": _iso(row.get("finished_at")),
        })
    return rows


def _cost_facts(run) -> dict:
    """``_cost``'s own keys, in the shape the recorder reads and checks.

    ``_cost`` answers ``priced_models``/``cost``/``unpriced_tokens`` and an
    ``error`` when the prices file itself is unreadable. The recorder asks
    ``priced``/``prices``/``reason``/``prices_source`` — and it *checks* a price
    against ``config/prices.yaml``, so a shape it cannot read would render a
    price of ``None`` beside a cost that was really computed.
    """
    raw = run.cost if isinstance(run.cost, dict) else {}
    priced = {key: value for key, value in (raw.get("cost") or {}).items()
              if value is not None}
    spent = sum(int(row.get("tokens_in") or 0) + int(row.get("tokens_out") or 0)
                for row in (run.attempts or []))
    if raw.get("error"):
        reason = f"the prices file could not be read — {raw['error']}"
    elif raw.get("unpriced_tokens"):
        reason = (f"{raw['unpriced_tokens']} token(s) across a model "
                  f"config/prices.yaml prices no entry for")
    elif not spent:
        # A third case, and the first version of this conflated it with the second:
        # a run that spent **nothing** has no unpriced tokens *and* no priced ones,
        # so it printed "unpriced_tokens — every model this run used carries a
        # price", which is a sentence that contradicts its own label.
        reason = ("no tokens were spent, so there is no price to compute, and "
                  "config/prices.yaml prices no model")
    else:
        reason = "every model this run used carries a price"
    return {
        "priced": bool(priced) and not raw.get("unpriced_tokens"),
        "prices": priced,
        "priced_models": raw.get("priced_models") or [],
        "unpriced_tokens": raw.get("unpriced_tokens"),
        "reason": reason,
        "prices_source": "config/prices.yaml",
        "attempts": len(run.attempts or []),
    }


def _gate_facts(run) -> dict:
    """The two gates, kept apart, read from the run's own events and rows.

    **Two different gates, and they do not blur together.** The frozen-files gate
    passed while the **acceptance** gate never ran at all — which is why every
    attempt above has no test count and no exit code. A record that said "the
    gate failed" would send a reader looking for a gate bug instead of a missing
    endpoint.
    """
    frozen = {"reached": False, "passed": False, "events": 0, "detail": None}
    committed = None
    for event in run.events or []:
        kind, payload = event.get("kind"), event.get("payload") or {}
        if kind == "scheduler.gate" and payload.get("gate") == "frozen":
            frozen["reached"] = True
            frozen["passed"] = bool(payload.get("passed"))
            frozen["events"] += 1
            frozen["detail"] = payload.get("detail")
        if kind == "checkout.committed":
            files = payload.get("files") or []
            if files:
                committed = files[0]
    counts = [row for row in (run.attempts or []) if row.get("tests_total") is not None]
    junit = None
    if counts:
        junit = {"tests": counts[0].get("tests_total"),
                 "failures": counts[0].get("tests_failed"),
                 "errors": counts[0].get("tests_errors"),
                 "exit_code": counts[0].get("exit_code")}
    reached = bool(junit)
    detail = None
    for event in run.events or []:
        if event.get("kind") == "scheduler.refused":
            detail = (f"the {event['payload'].get('gate')} gate refused before the "
                      f"acceptance command ever ran")
    return {"acceptance": {"reached": reached, "detail": detail, "junit": junit},
            "frozen": frozen,
            "report_committed": committed}


def _release_facts(run) -> dict:
    """``_release_as_the_human``'s own keys, in the shape the recorder reads.

    The run proved the release three ways and recorded all of them under names the
    recorder cannot use: the Planner's role was **refused** first
    (``planner_refused``/``planner_error``), the human's role was allowed
    (``released``), and the row was read back (``state_after``,
    ``claim_epoch_after``, ``released_at``).

    ``role`` is ``"human"`` because that is the literal the fixture passes to
    ``tomsquad_release(%s, 'panel')`` — the function's own second argument, and the
    one string about the release that is a fact about the call rather than an
    inference from a column.
    """
    facts = run.release or {}
    task = run.task or {}
    refused = ["tomsquad_planner"] if facts.get("planner_refused") else []
    return {
        "role": "human",
        "released": bool(facts.get("released")),
        "state_after": facts.get("state_after"),
        "at": _iso(facts.get("released_at") or task.get("released_at")),
        "refused_for": refused,
        "planner_error": facts.get("planner_error"),
        "claim_epoch_after": facts.get("claim_epoch_after"),
        "reclaims_after": facts.get("reclaims_after"),
    }


def _image_facts(run) -> dict:
    """``_image_facts``'s own keys, in the shape the recorder reads.

    The probe answers ``overlay``/``tag``/``present``/``created``; the
    recorder asks ``image``/``built``/``reason``. Translated here rather than in
    the recorder, because the recorder must not know a probe's key names — it
    reads facts, and one owner per statement is a repository rule, not
    a style note.
    """
    facts = run.image or {}
    tag = facts.get("tag")
    overlay = facts.get("overlay")
    return {
        "image": tag,
        "present": facts.get("present"),
        "overlay": overlay,
        "built": False,
        "reason": (f"no project names a worker_image, so the base image {tag} is "
                   "what a Worker runs" if not overlay else
                   f"the project names {overlay}"),
        "error": facts.get("error"),
    }


def _usage_rows(run) -> list:
    """``_usage``'s totals as per-model rows, which is what the recorder sums.

    The probe returns one dict of totals (``worker_tokens_in`` and friends);
    the recorder wants a row per model so a document can say *which* model spent
    what. One number with no model behind it is a figure nobody can act on.
    """
    totals = run.usage if isinstance(run.usage, dict) else {}
    models = totals.get("models") or [None]
    return [{"model": model, "role": "worker",
             "turns": totals.get("worker_turns"),
             "tokens_in": totals.get("worker_tokens_in"),
             "tokens_out": totals.get("worker_tokens_out")} for model in models]


def build_record(run, project, *, prompt=None, usage=None, commit=None,
                 refusals=None) -> dict:
    """The record, from the run's own rows. Pure, so a case can drive it."""
    task = run.task or {}
    pull = run.pull or {}
    sampler = run.sandboxes or []
    release = run.release or {}
    claim_event = next((event for event in (run.events or [])
                        if event.get("kind") == "claim.won"), {})
    usage = usage or {}
    prompt = prompt or {}
    attempts = _attempt_rows(run, refusals)

    return {
        "schema": 1,
        "recorded_at": _iso(datetime.now(timezone.utc)),
        "commit": commit,
        "outcome": task.get("state") or "unknown",
        "project": {"slug": project.get("slug"), "owner": project.get("owner"),
                    "repo": project.get("repo")},
        "planner": {
            "prompt_sha256": prompt.get("sha256"),
            "prompt_chars": prompt.get("chars"),
            "turns": prompt.get("turns"),
            "tasks_filed": prompt.get("tasks_filed") or [],
            "tokens_in": usage.get("uncached_input_tokens"),
            "tokens_out": usage.get("output_tokens"),
            "cache_read": usage.get("cache_read_tokens"),
        },
        "task": {
            "id": task.get("id"), "title": task.get("title"),
            "state": task.get("state"), "created_by": task.get("created_by"),
            "branch": task.get("branch"), "reclaims": task.get("reclaims"),
            "claim_epoch": task.get("claim_epoch"),
            "released_at": _iso(task.get("released_at")),
            "finished_at": _iso(task.get("updated_at")),
            "filed_at": _iso(task.get("created_at")),
        },
        "release": _release_facts(run),
        "claim": {"at": _iso(claim_event.get("created_at")),
                  "claimant": (claim_event.get("payload") or {}).get("claimant"),
                  "events": len([event for event in (run.events or [])
                                 if event.get("kind") == "claim.won"])},
        "image": _image_facts(run),
        # Only what the sampler actually observed: how many containers it read
        # across a poll of this length. A *lifetime* is not recorded, because the
        # sampler does not measure one — and a document that quoted an invented
        # lifetime would be a number nobody measured.
        "sampler": {"poll_s": SAMPLER_POLL_S, "containers": len(sampler)},
        "attempts": attempts,
        "gate": _gate_facts(run),
        "pull_request": {
            "number": task.get("pr_number"),
            "state": pull.get("state"),
            "draft": pull.get("draft"),
            "branch": task.get("branch"),
            "head": task.get("default_branch") or project.get("default_branch"),
            "label": f"{task.get('owner') or project.get('owner')}/"
                     f"{task.get('repo') or project.get('repo')}"
                     + (f"#{task['pr_number']}" if task.get("pr_number") else ""),
        },
        "usage": _usage_rows(run),
        "cost": _cost_facts(run),
        "timings": {
            "release_to_failed_s": round(run.elapsed_s, 1),
            "whole_run_s": round(run.elapsed_s, 1),
            "longest_wait_s": getattr(run, "longest_wait_s", None),
            "reference_task": 73,
            "reference": "task 73: 189 s claim->reviewing, 5 attempts, 52604 in / "
                         "5001 out, 15 tests green, one open PR",
        },
    }



def _teardown(admin, project, slug):
    """Opt-in: remove the forge side and the queue row the run created.

    Forgejo's own route through this client (``request`` prefixes ``/api/v1/``);
    the bot token cannot delete anything, and the admin's basic auth can, which
    is why the fixture holds one.
    """
    admin.delete(f"repos/{project['owner']}/{project['repo']}")
    with conn() as connection:
        connection.execute("DELETE FROM projects WHERE slug = %s", (slug,))
        connection.commit()
    print(f"\n[workflow] teardown: removed {project['owner']}/{project['repo']} "
          f"and the queue row for {slug}.")


def _real_project(connection):
    """One of this deployment's own projects, to copy conventions from."""
    row = connection.execute(
        "SELECT default_branch, worker_image FROM projects"
        " WHERE slug <> 'workflow%' ORDER BY slug LIMIT 1").fetchone()
    assert row, "the stack has no project to copy its conventions from"
    return {"default_branch": row[0], "worker_image": row[1]}


def _as_yaml(body: dict) -> str:
    import yaml

    return yaml.safe_dump(body, sort_keys=False, allow_unicode=True)


@pytest.fixture(scope="session")
def queue():
    """A connection factory to the *running* queue, as its owner.

    Not the suite's throwaway ``conn`` fixture: the Planner's MCP server and the
    builder are pointed at ``POSTGRES_DB``, so a workflow test that created its
    own database would be talking to a queue nobody else can see. A factory
    rather than a connection, so each use closes what it opened.
    """
    import psycopg

    from agentctl import config

    def connect():
        return psycopg.connect(config.db_dsn("owner"), connect_timeout=10)

    return connect


def conn():
    """``queue()`` for the fixtures that run before it exists."""
    import psycopg

    from agentctl import config

    return psycopg.connect(config.db_dsn("owner"), connect_timeout=10)


@pytest.fixture(scope="session")
def tph_session():
    """TPH's own surface, opened the way the panel opens the planning view.

    One handle for the whole run: the token is read once, and every request
    carries it under the header TPH's own server checks.
    """
    return TphSession.open()


# --- the prompt -------------------------------------------------------------------


@pytest.fixture(scope="session")
def planner_prompt(temporary_project, tmp_path_factory):
    """The one prompt the Planner is given, written where a test may write.

    It names the project by its slug and asks for exactly one small parked code
    Task. It never asks the Planner to release anything: release is a human
    action the Planner's role cannot perform, and the
    prompt is not the place to try.
    """
    slug = temporary_project["slug"]
    text = (
        f"Plan one small code Task for the project '{slug}'.\n"
        f"\n"
        f"Use your board tools: call `board_status` first, then `create_task`, and "
        f"nothing else. Create exactly ONE task, for this project and no other.\n"
        f"\n"
        f"What the task is for: it adds a single new file at the repository root "
        f"named GREETING.md containing exactly one line, `hello from the squad`.\n"
        f"\n"
        f"Two things are the system's rules, not yours to invent: `board_status` "
        f"lists the profiles each Stage may name, and the Acceptance Command must "
        f"write its JUnit report to $TOMSQUAD_JUNIT. If a tool refuses a call, read "
        f"what it said and fix that call.\n"
        f"\n"
        f"Leave the task parked. Do not release it, do not cancel anything. When you "
        f"have filed it, say the task id."
    )
    path = tmp_path_factory.mktemp("workflow-prompt") / "planner-prompt.md"
    path.write_text(text, encoding="utf-8")
    return {"path": path, "text": text, "slug": slug}


@pytest.fixture(scope="session")
def planner_turn(planner_prompt, tph_session, temporary_project):
    """The one Planner turn, sent once, with what it cost and when.

    Session-scoped, so a second test that asks for it reuses the turn instead of
    paying for another; ``TphSession.prompt`` additionally refuses a second send
    outright. Returns the session id, the elapsed seconds, and the session's own
    events — which is where the turn's token counts live.
    """
    session_id = tph_session.create_session(temporary_project["slug"])
    started = time.monotonic()
    tph_session.prompt(session_id, planner_prompt["text"])
    elapsed = time.monotonic() - started
    return {"session_id": session_id, "accepted_at": started, "elapsed_s": elapsed,
            "summary": _summarise(tph_session, session_id)}


def _summarise(session, session_id):
    """What TPH says about the session, read the way a person would.

    Best-effort by design: a failure here must not turn a delivered prompt into
    a failed test, so the call is guarded and the answer is labelled.
    """
    try:
        events = session.events(session_id, timeout=30)
        return {"events": len(events), "last_seq": events[-1].get("seq") if events else None}
    except TphRefused as error:
        return {"unavailable": str(error)}


@pytest.fixture(scope="session")
def session_usage(tph_session):
    """TPH's own per-session accounting, read after the fact.

    Takes a session id and nothing else — the handle is this run's, opened once
    — and is read *after* the turn has done its work, because the turn runs in
    its own thread: an early reading is a floor.
    """
    def usage_of(session_id):
        return token_usage(tph_session, session_id)

    return usage_of


def token_usage(tph_session, session_id):
    """The Planner's own accounting for one session, from TPH's rows.

    Every model request is a ``planner_events`` row with its own token counts.
    The reading is the session's events, summed — the
    source is named here so a reader never mistakes it for a provider's bill.
    Read *after* the turn has done its work: a turn still running bills more.
    """
    events = tph_session.events(session_id, timeout=30)
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "requests": 0}
    for event in events:
        if event.get("kind") != "assistant":
            continue  # one row per model answer, with that request's own tokens
        usage["requests"] += 1
        usage["prompt_tokens"] += int(event.get("tokens_in") or 0)
        usage["completion_tokens"] += int(event.get("tokens_out") or 0)
    last = events[-1]["kind"] if events else None
    return {"usage": usage, "stats": {"turns": usage["requests"]},
            "running": last not in ("assistant", "question", "error", "notice"),
            "source": "planner_events"}


# --- the manager repository must not change --------------------------------------


def _fingerprint():
    """A hash of every path the manager repository owns, and of their contents."""
    import hashlib

    state = {}
    for name in MANAGED_PATHS:
        root = REPO / name
        if not root.exists():
            state[name] = "absent"
            continue
        digest = hashlib.sha256()
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            digest.update(str(path.relative_to(REPO)).encode())
            digest.update(b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        state[name] = digest.hexdigest()
    return state


@pytest.fixture(scope="session", autouse=True)
def manager_repo_unchanged():
    """The suite writes nothing into the manager repository — proven, not promised.

    Session-scoped and autouse, so the comparison brackets every test in the
    suite. A failure here names the path that changed and nothing else.
    """
    before = _fingerprint()
    yield
    after = _fingerprint()
    changed = sorted(name for name in MANAGED_PATHS if before.get(name) != after.get(name))
    assert not changed, (
        f"the workflow suite changed the manager repository: {', '.join(changed)}. "
        f"A temporary project belongs under the test's own temporary directory."
    )
