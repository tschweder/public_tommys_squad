"""tests/test_replay_runner.py — the replay runner and the
promotion gate.

A configuration change is measured before it is kept: ``run_case`` runs a
replay case's Stages under a candidate configuration — its profiles, its
prompts and its Worker model id — through the **real gates** in fresh
Sandboxes, against a clean export of the case's base SHA, and records one
``replay_runs`` row. It writes no branch, opens no pull request and touches no
live ``tasks`` or ``attempts`` row: a replay is measurement, not a Task
execution. ``run_set`` pairs the candidate's runs with the active baseline's
over a set of cases and reports the paired samples, the mean delta and the
per-case win rate, which the panel's human promotion function reads the
deployment's thresholds against.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the repository the replay clones — a bare repository in
``tmp_path``, exactly as ``test_carry.py`` seeds one. The Sandbox is real, the
gates are real, and every assertion reads what git and PostgreSQL actually
hold. The replay tests are skipped unless ``TOMSQUAD_DOCKER == "1"`` (the check
service sets it); the registry, aggregation and promotion tests need only the
database and always run.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import config, debuglog, endpoints, replay  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import _git, _release_debug_sink, _stage_of, requires_docker  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
# The import lives INSIDE the test function: the module still collects, so the
# red run is one failing test rather than a collection error.
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
NOTE = "Replayed the same three Stages.\n"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "replay-testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "replay-implementer", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "replay-reporter", "paths": []}]},
]

# One position per endpoint under measurement, so the test Stage and the
# implementation Stage each name their own profile and nothing else runs.
TWO_STAGES = [STAGES[0], STAGES[1]]

# The project every case below belongs to. A candidate's profiles are custom,
# so each names the project it is for — there is no global scope.
SLUG = "demo"
SCOPE = f"project:{SLUG}"

# The candidate under measurement: three profiles, three prompts, a model id
# and no skill versions (the candidate's four keys exactly). Each profile carries the
# scope of the project whose history it is measured on, so the stored
# configuration says which project it means.
CANDIDATE = {
    "profiles": [
        {"name": "replay-testwriter", "stage": "test", "scope": SCOPE,
         "system_prompt": "prompts/testwriter.md",
         "allowed_tools": ["write_file", "read_file", "list_dir", "run"],
         "max_turns": 20, "timeout": 300},
        {"name": "replay-implementer", "stage": "implementation", "scope": SCOPE,
         "system_prompt": "prompts/implementer.md",
         "allowed_tools": ["write_file", "read_file", "list_dir", "run"],
         "max_turns": 20, "timeout": 300},
        {"name": "replay-reporter", "stage": "report", "scope": SCOPE,
         "system_prompt": "prompts/reporter.md",
         "allowed_tools": ["read_file", "write_file"],
         "max_turns": 10, "timeout": 300},
    ],
    "prompts": [
        {"name": "testwriter", "text": "REPLAY PROMPT: write the failing test."},
        {"name": "implementer", "text": "REPLAY PROMPT: make the test pass."},
        {"name": "reporter", "text": "REPLAY PROMPT: write the note."},
    ],
    "worker_model_id": "fake-model",
    "skill_versions": [],
}

docker = requires_docker


@pytest.fixture(autouse=True)
def _thresholds(monkeypatch):
    """The thresholds the deployment resolves, with the defaults in force."""
    for name in ("REPLAY_MIN_SAMPLES", "REPLAY_MIN_MEAN_DELTA",
                 "REPLAY_MIN_WIN_RATE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def image():
    from agentctl import sandbox as sb
    sb.ensure_base_image()
    return sb.BASE_IMAGE


# --- the remote: a bare repository, as a forge would hold it -------------------


@pytest.fixture
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git` with one seed commit; its SHA is the base."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    head = _git("rev-parse", "HEAD", cwd=seed).stdout.strip()
    return root, head


def _remote_branches(remote) -> list:
    proc = _git("ls-remote", "--heads", str(remote))
    return sorted(line.split("refs/heads/")[-1] for line in proc.stdout.splitlines() if line)


# --- only one fake: the model ------------------------------------------------


def _responder(files, seen=None):
    """A scripted Worker: write `files[stage]`, then stop."""
    def respond(request):
        messages = request.get("messages") or []
        if seen is not None:
            seen.append(messages)
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_stage_of(messages)) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _green():
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)]}


def _client(url, model_id="fake-model"):
    return ModelClient(config.ModelSettings(base_url=url, model_id=model_id,
                                            api_key=None))


def _endpoint_settings(profile, model, url, api_key_env) -> dict:
    """One profile's canonical Endpoint Settings, pointing at ``url``.

    The shape is ``endpoints.canonical``'s, which a candidate stores and the
    runner rebuilds; it names the key's variable and holds no key value.
    """
    provider = endpoints.Provider(
        name="replay-fake",
        api=endpoints.API,
        base_url=url,
        api_key_env=api_key_env,
        thinking_format="none",
        levels=None,
        temperature="always",
        tool_choice=True,
        passback="none",
        locality=endpoints.LOCALITY_LOCAL,
    )
    endpoint = endpoints.Endpoint(
        profile=profile,
        provider=provider,
        base_url=None,
        model=model,
        api_key_env=api_key_env,
        temperature=None,
        reasoning=None,
        context_window=None,
        version="",
        locality=endpoints.LOCALITY_LOCAL,
    )
    return endpoints.canonical(endpoint)


def _recording_responder(files, seen):
    """A scripted Worker that records the model and Stage of every request."""
    respond = _responder(files)

    def record(request):
        messages = request.get("messages") or []
        seen.append({"model": request.get("model"), "stage": _stage_of(messages)})
        return respond(request)
    return record


# --- the queue's side of the setup --------------------------------------------


def _project(conn, slug="demo") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH),
    ).fetchone()[0]


def _task(conn, slug="demo", *, base_sha, acceptance=ACCEPTANCE, stages=None) -> int:
    """A finished code Task with its plan, inserted as the owner.

    The queue's lifecycle guard allows an owner's superuser insert of a
    terminal state (as test_replay_store.py's seed does), which is how a
    finished Task is produced without running one.
    """
    project = conn.execute(
        "SELECT id FROM projects WHERE slug = %s", (slug,)).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, created_by,"
        " state, kind, base_sha, claim_epoch)"
        " VALUES (%s, 'add a function', 'a goal', %s, 'planner', 'done', 'code',"
        " %s, 1) RETURNING id",
        (project, acceptance, base_sha),
    ).fetchone()[0]
    for ordinal, stage in enumerate(stages or STAGES, start=1):
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id", (task_id, ordinal, stage["type"]),
        ).fetchone()[0]
        for worker_ordinal, worker in enumerate(stage["workers"], start=1):
            conn.execute(
                "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
                " VALUES (%s, %s, %s, %s)",
                (stage_id, worker_ordinal, worker["profile"], worker["paths"]),
            )
    conn.commit()
    return task_id


def _frozen(conn, task_id, epoch=1) -> None:
    """The original execution's frozen test hash — the case's frozen record."""
    attempt = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, %s, 1)"
        " RETURNING id", (task_id, epoch),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
        " VALUES (%s, %s, %s, %s, %s)",
        (task_id, epoch, TEST_PATH,
         hashlib.sha256(TEST_SOURCE.encode()).hexdigest(), attempt),
    )
    conn.commit()


def _case(conn, task_id) -> int:
    return replay.case_from_task(conn, task_id)


def _repository(forge_root, tmp_path) -> dict:
    """The repository a replay clones, in the shape the runner reads.

    A replay is measured against a case's base SHA, so it needs the repository
    that SHA lives in. ``run_case`` resolves that from the deployment
    and accepts a case that names it, which is what a test without a forge uses.
    """
    root, _head = forge_root
    return {"clone_url": str(root / OWNER / f"{REPO_NAME}.git"),
            "git_user": "tester", "git_token": "not-a-credential",
            "root": str(tmp_path / "replay-checkouts")}


def _case_row(conn, case_id) -> dict:
    row = conn.execute(
        "SELECT id, task_id, base_sha, acceptance, frozen FROM replay_cases"
        " WHERE id = %s", (case_id,)).fetchone()
    return {"id": row[0], "task_id": row[1], "base_sha": row[2],
            "acceptance": row[3], "frozen": row[4]}


def _seed(conn, base_shas, *, baseline=None, candidate=None) -> list:
    """A project, its finished Tasks and cases, and the set that names them."""
    _project(conn, SLUG)
    cases = []
    for base_sha in base_shas:
        task_id = _task(conn, base_sha=base_sha)
        _frozen(conn, task_id)
        cases.append(_case(conn, task_id))
    conn.execute("INSERT INTO replay_sets (name, case_ids) VALUES ('corpus', %s)",
                 (cases,))
    conn.commit()
    return cases


def _store(conn, **changed):
    return replay.store_candidate(conn, dict(CANDIDATE, **changed))


def _other():
    """A second candidate: the same configuration under another model id."""
    return dict(CANDIDATE, worker_model_id="another-model")


def _run(conn, sha, case_id, *, score, verdict="pass"):
    return conn.execute(
        "INSERT INTO replay_runs (candidate, case_id, verdict, attempts,"
        " tokens_in, tokens_out, evidence) VALUES (%s, %s, %s, 1, 10, 5, %s)"
        " RETURNING id",
        (sha, case_id, verdict, Jsonb({"score": score})),
    ).fetchone()[0]


# --- the candidate's pinned Skills ---------------------------------------------


def _skill(conn, name, *, stages=("test",), active=True, current_version=None,
           project_id=None) -> int:
    """One Worker skill row, inserted as the migration's own owner.

    The queue's roles may only SELECT these tables, so a test seeds
    a skill the way the fixture seeds a Task: directly, as the owner.
    """
    return conn.execute(
        "INSERT INTO skills (audience, project_id, name, stages, active,"
        " current_version) VALUES ('worker', %s, %s, %s, %s, %s) RETURNING id",
        (project_id, name, list(stages), active,
         current_version if current_version is not None else 0),
    ).fetchone()[0]


def _skill_version(conn, skill_id, version, body, *, sha256=None) -> None:
    """One approved version: the body, and the hash approval recorded for it.

    ``sha256`` is overridden only by the corruption case, where the stored bytes
    and the recorded hash deliberately disagree.
    """
    conn.execute(
        "INSERT INTO skill_versions (skill_id, version, body, sha256,"
        " approved_by) VALUES (%s, %s, %s, %s, 'panel')",
        (skill_id, version, body,
         sha256 or hashlib.sha256(body.encode("utf-8")).hexdigest()),
    )
    conn.commit()


def _stage_briefings(seen, stage) -> list:
    """Every user message of a Stage's requests, in arrival order.

    ``seen`` is the fake model's record of the requests it actually received
    (``_responder(..., seen=...)``), so this reads the briefing the model was
    sent rather than what the runner believes it sent.
    """
    texts = []
    for messages in seen:
        if _stage_of(messages) != stage:
            continue
        texts.extend(message.get("content") or "" for message in messages
                     if message.get("role") == "user")
    return texts


def _carried_repository(tmp_path) -> dict:
    """A case's repository, named by the caller so no forge is reached.

    The refusal cases must fail before any clone, so the URL points at a
    checkout root that does not exist: if the runner got as far as cloning, the
    test would fail there instead of on the refusal it asserts.
    """
    return {"clone_url": str(tmp_path / "missing.git"), "git_user": "tester",
            "git_token": "not-a-credential",
            "root": str(tmp_path / "replay-checkouts")}


def _carried(forge_root, tmp_path) -> dict:
    """A case that names the repository it is measured against.

    The same shape ``_repository`` gives a run, which is what the refusals that
    happen before the clone need too: they must reach the scope check, not stop
    at a repository they cannot resolve.
    """
    return dict(_repository(forge_root, tmp_path), git_token="not-a-credential")


def _pinned_case(conn, tmp_path, *, base_sha="0" * 40, skill_versions,
                 forge_root=None):
    """A stored candidate and the case row it will be refused on.

    ``forge_root`` names a real repository for a refusal that happens *after*
    the repository is resolved — the candidate's own scope check: with
    the default, an unresolvable repository would refuse first and the test
    would pass for the wrong reason.
    """
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn, skill_versions=skill_versions)
    case = _case_row(conn, case_id)
    if forge_root is not None:
        case["repository"] = _carried(forge_root, tmp_path)
    else:
        case["repository"] = _carried_repository(tmp_path)
    return sha, case


# --- run_case: the measurement -------------------------------------------------


@docker
def test_a_passing_candidate_is_recorded_as_a_run(conn, fresh_db, forge_root,
                                                  tmp_path, image):
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn)

    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        result = replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert result["verdict"] == "pass"
    assert result["attempts"] == 3
    assert result["tokens_in"] > 0 and result["tokens_out"] > 0

    row = conn.execute(
        "SELECT candidate, case_id, verdict, attempts, tokens_in, tokens_out,"
        " evidence FROM replay_runs WHERE id = %s", (result["id"],)).fetchone()
    assert row[0] == sha
    assert row[1] == case_id
    assert row[2] == "pass"
    assert row[3] == 3
    # The gate's own score, recorded as the run's evidence, is the fraction of
    # the plan's positions whose gates passed.
    assert row[6]["score"] == 1.0
    assert row[6]["base_sha"] == base_sha
    assert row[6]["positions"] == 3
    assert [gate["gate"] for gate in row[6]["gates"]] == ["pass", "pass", "pass"]
    # The candidate's profiles are custom, so each names the project it
    # is for, and the run's own evidence records the scope it applied.
    assert row[6]["profile_scopes"] == {"replay-testwriter": SCOPE,
                                        "replay-implementer": SCOPE,
                                        "replay-reporter": SCOPE}


@docker
def test_a_replay_leaves_the_live_queue_untouched(conn, fresh_db, forge_root,
                                                  tmp_path, image):
    root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn)

    def counts():
        return conn.execute(
            "SELECT (SELECT count(*) FROM tasks),"
            " (SELECT count(*) FROM attempts),"
            " (SELECT count(*) FROM frozen_files),"
            " (SELECT count(*) FROM task_stages),"
            " (SELECT count(*) FROM task_workers)"
        ).fetchone()

    before = counts()
    status_before = conn.execute(
        "SELECT state, branch, head_sha, pr_number, pr_url, failure_reason"
        " FROM tasks WHERE id = %s", (task_id,)).fetchone()
    branches_before = _remote_branches(root / OWNER / f"{REPO_NAME}.git")

    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    # no Task, no attempt, no frozen file, no Stage: only a replay_runs row
    assert counts() == before
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 1
    assert conn.execute(
        "SELECT state, branch, head_sha, pr_number, pr_url, failure_reason"
        " FROM tasks WHERE id = %s", (task_id,)).fetchone() == status_before
    # no branch reached the remote, so no pull request could have been opened
    assert _remote_branches(root / OWNER / f"{REPO_NAME}.git") == branches_before


@docker
def test_a_refused_candidate_records_the_gate_that_refused_it(conn, fresh_db,
                                                              forge_root, tmp_path,
                                                              image):
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn)

    # The test Worker writes the implementation too: outside its paths.
    files = _green()
    files["test"] = [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]
    fake = FakeModel(_responder(files))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        result = replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert result["verdict"] == "paths"
    assert result["attempts"] == 1
    assert result["evidence"]["positions"] == 3   # the plan names three
    assert result["evidence"]["score"] == 0.0
    assert "add.py" in result["evidence"]["gates"][0]["detail"]


@docker
def test_the_candidate_s_prompts_and_profiles_run_the_workers(conn, fresh_db,
                                                              forge_root, tmp_path,
                                                              image):
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn)

    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    # Every Worker's system message was the candidate's own prompt, not the
    # repository's profile file.
    systems = [message.get("content") or ""
               for messages in seen for message in messages
               if message.get("role") == "system"]
    assert "REPLAY PROMPT: write the failing test." in systems
    assert "REPLAY PROMPT: make the test pass." in systems
    assert not any("You implement the change." in text for text in systems)
    # A candidate that pins no skill renders the briefing it always did.
    assert all("## Skills" not in text
               for text in _stage_briefings(seen, "test"))


def test_a_candidate_the_client_does_not_serve_is_refused(conn, fresh_db):
    # A replay of a candidate whose model id the client is not serving measures
    # nothing: the client's own model id is the one that would answer.
    _project(conn, SLUG)
    task_id = _task(conn, base_sha="0" * 40)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    sha = _store(conn)

    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, _case_row(conn, case_id),
                            client=_client(url, model_id="another-model"))
    finally:
        fake.stop()
    assert "another-model" in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


# --- each position runs against the endpoint its profile names -----------------


@docker
def test_each_position_runs_against_its_own_endpoint(conn, fresh_db, forge_root,
                                                     tmp_path, image, monkeypatch):
    """Two profiles, two servers, and each request reaches the one it names.

    The candidate's endpoint also names its own model, which differs from the
    client's default: the position is judged and run under the model its
    endpoint states, not the client's deployment model.
    """
    _root, base_sha = forge_root
    monkeypatch.setenv("REPLAY_ENDPOINT_A_API_KEY", "not-a-credential-a")
    monkeypatch.setenv("REPLAY_ENDPOINT_B_API_KEY", "not-a-credential-b")
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha, stages=TWO_STAGES)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)

    seen_a: list = []
    seen_b: list = []
    fake_a = FakeModel(_recording_responder(_green(), seen_a))
    fake_b = FakeModel(_recording_responder(_green(), seen_b))
    url_a = fake_a.start()
    url_b = fake_b.start()
    try:
        endpoints_by_profile = {
            "replay-testwriter": _endpoint_settings(
                "replay-testwriter", "endpoint-model-a", url_a,
                "REPLAY_ENDPOINT_A_API_KEY"),
            "replay-implementer": _endpoint_settings(
                "replay-implementer", "endpoint-model-b", url_b,
                "REPLAY_ENDPOINT_B_API_KEY"),
        }
        sha = replay.store_candidate(
            conn, dict(CANDIDATE, endpoints=endpoints_by_profile))
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        result = replay.run_case(conn, sha, case, client=_client(url_a))
    finally:
        fake_a.stop()
        fake_b.stop()

    assert result["verdict"] == "pass"
    assert result["attempts"] == 2
    # Each server saw the Stage whose profile names it, and no other Stage.
    assert {row["stage"] for row in seen_a} == {"test"}
    assert {row["stage"] for row in seen_b} == {"implementation"}
    # The request carried the endpoint's model, not the client's default.
    assert {row["model"] for row in seen_a} == {"endpoint-model-a"}
    assert {row["model"] for row in seen_b} == {"endpoint-model-b"}


def test_an_unset_endpoint_key_refuses_before_a_run_row_exists(conn, fresh_db,
                                                               forge_root, tmp_path,
                                                               monkeypatch):
    """A key variable the candidate names but the deployment does not hold.

    The refusal names the variable and happens before a run record (and before
    a model request): a row claiming a verdict for a configuration that never
    ran would be the false record the measurement forbids.
    """
    monkeypatch.delenv("C83_ENDPOINT_KEY_IS_UNSET_API_KEY", raising=False)
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha, stages=TWO_STAGES)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        sha = replay.store_candidate(conn, dict(CANDIDATE, endpoints={
            "replay-testwriter": _endpoint_settings(
                "replay-testwriter", "endpoint-model-a", url,
                "C83_ENDPOINT_KEY_IS_UNSET_API_KEY"),
        }))
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert "C83_ENDPOINT_KEY_IS_UNSET_API_KEY" in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0
    assert fake.requests == 0


# --- the candidate's pinned Skills ---------------------------------------------

SKILL_NAME = "write-the-failing-test"
SKILL_BODY = "PINNED SKILL: prove the red before you make it green."


@docker
def test_a_replay_applies_the_candidate_s_pinned_skills(conn, fresh_db, forge_root,
                                                        tmp_path, image):
    """The model request carries the pinned text, its version and its name.

    A replay measures a candidate configuration, and a candidate names a set of
    active skill versions; a replay that briefs its Workers without them
    measures a configuration nobody stored. The skill is pinned for the test
    Stage only, so the same run shows the stage rule.
    """
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    skill_id = _skill(conn, SKILL_NAME, stages=["test"], current_version=1)
    _skill_version(conn, skill_id, 1, SKILL_BODY)
    sha = _store(conn, skill_versions=[{"name": SKILL_NAME, "version": 1}])

    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _repository(forge_root, tmp_path)
        result = replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert result["verdict"] == "pass"
    briefings = _stage_briefings(seen, "test")
    assert briefings, "the test Worker was never briefed"
    text = briefings[0]
    assert SKILL_BODY in text
    assert f"### {SKILL_NAME} (version 1)" in text
    # Below the binding rules, never instead of them.
    assert text.index(SKILL_BODY) > text.index("You are sealed")
    # A pin for one Stage type does not leak into a Stage it does not name.
    assert all(SKILL_BODY not in other
               for other in _stage_briefings(seen, "implementation"))
    assert all(SKILL_BODY not in other
               for other in _stage_briefings(seen, "report"))
    # The candidate address and the run's own evidence report the same pin.
    assert result["candidate"] == sha
    assert result["evidence"]["skill_versions"] == [[SKILL_NAME, 1]]


@docker
def test_two_candidates_that_differ_only_in_a_skill_send_different_briefings(
        conn, fresh_db, forge_root, tmp_path, image):
    """Two pins into one skill differ, so their requests must differ.

    The two candidates store the same profiles, prompts and model id and pin
    different immutable versions of one skill — the measured configuration
    differs, so the briefing the model receives has to.
    """
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    skill_id = _skill(conn, SKILL_NAME, stages=["test"], current_version=2)
    _skill_version(conn, skill_id, 1, "PINNED SKILL: the first guidance.")
    _skill_version(conn, skill_id, 2, "PINNED SKILL: the second guidance.")
    first = _store(conn, skill_versions=[{"name": SKILL_NAME, "version": 1}])
    second = _store(conn, skill_versions=[{"name": SKILL_NAME, "version": 2}])
    assert first != second

    def briefed(sha):
        seen = []
        fake = FakeModel(_responder(_green(), seen=seen))
        url = fake.start()
        try:
            case = _case_row(conn, case_id)
            case["repository"] = _repository(forge_root, tmp_path)
            replay.run_case(conn, sha, case, client=_client(url))
        finally:
            fake.stop()
        return _stage_briefings(seen, "test")

    first_text = briefed(first)
    second_text = briefed(second)
    assert first_text and second_text
    assert first_text[0] != second_text[0]
    assert "the first guidance." in first_text[0]
    assert "the second guidance." in second_text[0]
    assert "the second guidance." not in first_text[0]


# --- the candidate's profiles are scoped to the case's project ----------------


def _scoped(scope, **changed):
    """The candidate with every profile naming ``scope``."""
    profiles = [dict(profile, scope=scope) for profile in CANDIDATE["profiles"]]
    return dict(CANDIDATE, profiles=profiles, **changed)


def _unscoped(**changed):
    """The candidate with no profile naming a scope — the older shape."""
    profiles = [{key: value for key, value in profile.items() if key != "scope"}
                for profile in CANDIDATE["profiles"]]
    return dict(CANDIDATE, profiles=profiles, **changed)


def test_the_candidate_s_own_scope_is_the_one_the_replay_applies(tmp_path):
    """The stored configuration says which project it means; replay applies it.

    A custom profile declares no global scope. A candidate that is to be
    replayed therefore names its project, and a replay applies exactly that
    scope — it does not invent one for the case, or the candidate the run
    records would not be the candidate the registry holds.
    """
    with tempfile.TemporaryDirectory(prefix="tsq-replay-scratch-") as scratch:
        applied = replay._apply_candidate(
            replay._canonical_config(CANDIDATE), Path(scratch))

    assert {name: profile["scope"] for name, profile in applied.items()} == {
        "replay-testwriter": SCOPE, "replay-implementer": SCOPE,
        "replay-reporter": SCOPE}
    # The scope is part of what the profile runs as, so it is part of the hash
    # the briefing pins — two candidates that differ only in scope differ.
    assert (replay.canonical_sha256(CANDIDATE)
            != replay.canonical_sha256(_scoped("project:elsewhere")))


def test_a_candidate_profile_with_no_scope_is_refused_by_name(conn, fresh_db,
                                                              forge_root, tmp_path):
    """A custom profile names a project: the refusal says which one it needs.

    The scope rule holds for a candidate too, and the refusal a replay gives is
    the case's project, not a scope guessed for it and not a global one — a
    candidate stored without a scope cannot be replayed as it stands.
    """
    # A real base SHA too: the refusal asserted is the profile's, so the case
    # must be one a replay would otherwise run.
    sha, case = _pinned_case(conn, tmp_path, skill_versions=[],
                             base_sha=forge_root[1], forge_root=forge_root)
    sha = replay.store_candidate(conn, _unscoped())
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert "declares no scope" in str(excinfo.value)
    assert SCOPE in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


@docker
def test_a_candidate_scoped_to_another_project_is_refused(conn, fresh_db,
                                                          forge_root, tmp_path,
                                                          image):
    """A case is a Task of one project; a profile for another measures nothing.

    The candidate would replay green in every other respect, so the scope is
    the only thing that can refuse it — and it refuses before any Worker is
    briefed, naming both scopes.
    """
    _root, base_sha = forge_root
    _project(conn, SLUG)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    case_id = _case(conn, task_id)
    # A valid scope for a different project: the format is right and the
    # project is wrong, which is the mismatch this test is about.
    sha = replay.store_candidate(conn, _scoped("project:elsewhere"))
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        case = _case_row(conn, case_id)
        case["repository"] = _carried(forge_root, tmp_path)
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert "project:elsewhere" in str(excinfo.value)
    assert SCOPE in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


# --- a candidate that names a shipped built-in --------------------------------
#
# The line is drawn at the file a profile *is*, and a candidate's profile is
# a custom file: it does not exist in `profiles/`, so it names its project. A
# name that IS a built-in's name is the one case where it may not — the
# candidate is replaying the shipped profile, and a custom file may never carry
# a built-in's name.

# The shipped profile each custom name stands in for: the same Stage type, the
# candidate's own prompt.
BUILT_INS = (("replay-testwriter", "testwriter", "REPLAY PROMPT: write the failing test."),
             ("replay-implementer", "implementer-small",
              "REPLAY PROMPT: make the test pass."),
             ("replay-reporter", "reporter", "REPLAY PROMPT: write the note."))


def _built_in_candidate(**changed):
    """The same configuration, naming the shipped profiles it re-uses."""
    profiles, prompts = [], []
    for custom, shipped, text in BUILT_INS:
        body = next(profile for profile in CANDIDATE["profiles"]
                    if profile["name"] == custom)
        body = {key: value for key, value in body.items() if key != "scope"}
        body["name"] = shipped
        body["system_prompt"] = f"prompts/{shipped}.md"
        profiles.append(body)
        prompts.append({"name": shipped, "text": text})
    return dict(CANDIDATE, profiles=profiles, prompts=prompts, **changed)


def test_a_built_in_name_is_normalised_exactly_as_the_shipped_profile():
    """A candidate's built-in profile validates as the shipped one does.

    The candidate's own prompt text still replaces the shipped prompt — that is
    what a candidate measures — and the profile carries no scope, exactly as a
    built-in file may not.
    """
    with tempfile.TemporaryDirectory(prefix="tsq-replay-scratch-") as scratch:
        root = Path(scratch)
        applied = replay._apply_candidate(
            replay._canonical_config(_built_in_candidate()), root)

        assert sorted(applied) == ["implementer-small", "reporter", "testwriter"]
        assert all("scope" not in profile for profile in applied.values())
        for custom, shipped, text in BUILT_INS:
            # The candidate's prompt, under the built-in's own prompt path.
            assert applied[shipped]["system_prompt"] == str(
                root / "prompts" / f"{shipped}.md")
            assert Path(applied[shipped]["system_prompt"]).read_text() == text


def test_a_built_in_name_may_not_carry_a_scope(conn, fresh_db, forge_root,
                                               tmp_path):
    """A custom profile may not take a built-in's name — no scope on one either."""
    candidate = _built_in_candidate()
    candidate["profiles"] = [dict(profile, scope=SCOPE) if profile["name"] == "reporter"
                             else profile for profile in candidate["profiles"]]
    # A real base SHA too: the refusal asserted is the profile's, so the case
    # must be one a replay would otherwise run.
    sha, case = _pinned_case(conn, tmp_path, skill_versions=[],
                             base_sha=forge_root[1], forge_root=forge_root)
    sha = replay.store_candidate(conn, candidate)
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert "built-in" in str(excinfo.value)
    assert "reporter" in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


def test_an_unknown_pinned_skill_refuses_before_the_model_is_asked(
        conn, fresh_db, tmp_path):
    sha, case = _pinned_case(conn, tmp_path,
                             skill_versions=[{"name": "ghost-skill",
                                              "version": 1}])
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert "ghost-skill" in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


def test_a_pinned_skill_with_no_such_version_is_refused(conn, fresh_db, tmp_path):
    skill_id = _skill(conn, SKILL_NAME, stages=["test"], current_version=1)
    _skill_version(conn, skill_id, 1, SKILL_BODY)
    sha, case = _pinned_case(conn, tmp_path,
                             skill_versions=[{"name": SKILL_NAME,
                                              "version": 99}])
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert SKILL_NAME in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


def test_a_corrupted_pinned_skill_is_refused_before_evidence(conn, fresh_db,
                                                             tmp_path):
    """A version whose bytes moved is a version no human approved."""
    skill_id = _skill(conn, SKILL_NAME, stages=["test"], current_version=1)
    _skill_version(conn, skill_id, 1, SKILL_BODY, sha256="0" * 64)
    sha, case = _pinned_case(conn, tmp_path,
                             skill_versions=[{"name": SKILL_NAME,
                                              "version": 1}])
    seen = []
    fake = FakeModel(_responder(_green(), seen=seen))
    url = fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            replay.run_case(conn, sha, case, client=_client(url))
    finally:
        fake.stop()

    assert SKILL_NAME in str(excinfo.value)
    assert seen == []
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0



# --- run_set: paired samples, mean delta, win rate -----------------------------


def test_run_set_pairs_the_candidate_with_the_baseline(conn, fresh_db):
    cases = _seed(conn, [f"{index + 1:040d}" for index in range(3)])
    conn.execute("INSERT INTO replay_sets (name, case_ids) VALUES ('before', %s)",
                 (cases,))
    conn.commit()

    baseline = _store(conn)
    candidate = _store(conn, **{"worker_model_id": "another-model"})
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (baseline,))
    conn.commit()

    # The baseline: 0.0, 0.25, 0.5. The candidate: 0.5, 0.5, 0.75.
    for case_id, score in zip(cases, [0.0, 0.25, 0.5]):
        _run(conn, baseline, case_id, score=score)
    for case_id, score in zip(cases, [0.5, 0.5, 0.75]):
        _run(conn, candidate, case_id, score=score)
    conn.commit()

    summary = replay.run_set(conn, candidate, None)

    assert summary["baseline"] == baseline
    assert summary["samples"] == 3
    assert summary["mean_delta"] == pytest.approx(1 / 3)
    assert summary["win_rate"] == pytest.approx(1.0)
    assert summary["meets"] is True          # 3 samples, +0.33 mean, +1.0 win
    assert [case["delta"] for case in summary["cases"]] == pytest.approx(
        [0.5, 0.25, 0.25])


def test_run_set_only_pairs_cases_both_sides_ran(conn, fresh_db):
    cases = _seed(conn, [f"{index + 1:040d}" for index in range(2)])
    baseline = _store(conn)
    candidate = _store(conn, **{"worker_model_id": "another-model"})
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (baseline,))
    conn.commit()
    _run(conn, baseline, cases[0], score=0.0)
    _run(conn, baseline, cases[1], score=0.0)
    _run(conn, candidate, cases[0], score=1.0)
    conn.commit()

    summary = replay.run_set(conn, candidate, {"case_ids": cases})

    # One paired sample of two cases, so the default minimum of two samples is
    # not met and the mean delta is the paired one.
    assert summary["samples"] == 1
    assert summary["mean_delta"] == pytest.approx(1.0)
    assert summary["meets"] is False
    assert any("samples" in reason for reason in summary["reasons"])


def test_run_set_without_a_baseline_reports_no_pairs(conn, fresh_db):
    cases = _seed(conn, ["a" * 40])
    candidate = _store(conn)
    _run(conn, candidate, cases[0], score=1.0)
    conn.commit()

    summary = replay.run_set(conn, candidate, None)

    assert summary["baseline"] is None
    assert summary["samples"] == 0
    assert summary["mean_delta"] is None
    assert summary["win_rate"] is None
    assert summary["meets"] is False
    assert any("baseline" in reason for reason in summary["reasons"])


def test_the_thresholds_come_from_the_deployment(conn, fresh_db, monkeypatch):
    # A threshold is a documented default plus an env-var name, never
    # a constant in the code.
    monkeypatch.setenv("REPLAY_MIN_SAMPLES", "3")
    monkeypatch.setenv("REPLAY_MIN_MEAN_DELTA", "0.5")
    monkeypatch.setenv("REPLAY_MIN_WIN_RATE", "0.9")
    cases = _seed(conn, [f"{index + 1:040d}" for index in range(3)])
    baseline = _store(conn)
    candidate = _store(conn, **{"worker_model_id": "another-model"})
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (baseline,))
    conn.commit()
    for case_id in cases:
        _run(conn, baseline, case_id, score=0.0)
        _run(conn, candidate, case_id, score=1.0 if case_id == cases[0] else 0.0)
    conn.commit()

    summary = replay.run_set(conn, candidate, None)

    assert summary["thresholds"] == {"min_samples": 3, "min_mean_delta": 0.5,
                                     "min_win_rate": 0.9}
    assert summary["meets"] is False
    assert any("mean delta" in reason for reason in summary["reasons"])
    assert any("win rate" in reason for reason in summary["reasons"])


# --- the promotion function ----------------------------------------------------


def _promotable(conn):
    """One stored candidate, ready to be promoted."""
    cases = _seed(conn, ["b" * 40])
    assert cases
    return _store(conn)


def test_promotion_writes_the_pointer_and_an_audit_row(conn, fresh_db):
    sha = _promotable(conn)

    promoted = conn.execute(
        "SELECT tomsquad_promote_baseline(%s, 'panel')", (sha,)).fetchone()[0]
    conn.commit()

    assert promoted is True
    assert conn.execute("SELECT sha256, actor FROM replay_baseline").fetchone() == (
        sha, "panel")
    assert conn.execute(
        "SELECT sha256, actor FROM replay_promotions").fetchall() == [(sha, "panel")]


def test_promotion_moves_the_one_baseline_row(conn, fresh_db):
    first = _promotable(conn)
    second = _store(conn, **{"worker_model_id": "another-model"})

    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (first,))
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (second,))
    conn.commit()

    # The active baseline is a single mutable row: the pointer moves and both
    # promotions stay as evidence.
    assert conn.execute("SELECT count(*) FROM replay_baseline").fetchone()[0] == 1
    assert conn.execute("SELECT sha256 FROM replay_baseline").fetchone()[0] == second
    assert [row[0] for row in conn.execute(
        "SELECT sha256 FROM replay_promotions ORDER BY id").fetchall()] == [
            first, second]


def test_the_audit_row_cannot_be_altered(conn, fresh_db):
    sha = _promotable(conn)
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (sha,))
    conn.commit()

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE replay_promotions SET sha256 = 'tampered'")
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM replay_promotions")
    conn.rollback()
    assert conn.execute("SELECT sha256 FROM replay_promotions").fetchone()[0] == sha


def test_an_unknown_candidate_cannot_be_promoted(conn, fresh_db):
    with pytest.raises(psycopg.Error) as excinfo:
        conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", ("f" * 64,))
    conn.rollback()
    assert "f" * 8 in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM replay_baseline").fetchone()[0] == 0


def test_the_panel_role_may_promote_the_builder_may_not(conn, fresh_db):
    sha = _promotable(conn)

    conn.execute("SET ROLE tomsquad_panel")
    assert conn.execute(
        "SELECT tomsquad_promote_baseline(%s, 'human')", (sha,)).fetchone()[0] is True
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()
    assert conn.execute("SELECT sha256 FROM replay_baseline").fetchone()[0] == sha

    # The builder measures; it never promotes (promotion is the
    # human's act).
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_promote_baseline(%s, 'builder')", (sha,))
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def test_the_builder_records_a_run_and_the_panel_may_not(conn, fresh_db):
    # The store's own migration left replay_runs without INSERT: the grant belongs with
    # the runner that uses it. The builder runs replays; the panel
    # shows them and promotes, and writes no run.
    cases = _seed(conn, ["c" * 40])
    sha = _store(conn)

    conn.execute("SET ROLE tomsquad_builder")
    run = conn.execute(
        "INSERT INTO replay_runs (candidate, case_id, verdict, evidence)"
        " VALUES (%s, %s, 'pass', '{}') RETURNING id", (sha, cases[0]),
    ).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()
    assert run == 1

    conn.execute("SET ROLE tomsquad_panel")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO replay_runs (candidate, case_id, verdict)"
            " VALUES (%s, %s, 'pass')", (sha, cases[0]))
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


# --- instrumentation -----------------------------------------------------------


def test_the_runner_emits_its_summary_event(conn, fresh_db, monkeypatch):
    seen = []

    def capture(component, kind, **fields):
        seen.append((component, kind))
        return None

    monkeypatch.setattr(debuglog, "emit", capture)
    cases = _seed(conn, [f"{index + 1:040d}" for index in range(2)])
    baseline = _store(conn)
    candidate = _store(conn, **{"worker_model_id": "another-model"})
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (baseline,))
    conn.commit()
    for case_id in cases:
        _run(conn, baseline, case_id, score=0.0)
        _run(conn, candidate, case_id, score=1.0)
    conn.commit()

    replay.run_set(conn, candidate, None)

    assert ("replay", "replay.summary") in seen
    assert debuglog.COMPONENTS["replay"].strip()
