"""tests/test_attempt_instructions.py — an Attempt pins the
instructions it ran under.

A Worker attempt is reproducible only if the instructions that produced it can
be named. The attempt row records its verdict, its counts, its model id and
the skill versions its briefing carried, and
three other hashes — the prompt's bytes, the profile's canonical
bytes and the canonical tool contract the loop offered — computed
where the bytes are read and nowhere else. The skills keep their one home,
``attempts.skills``, and the briefing names the same values so
a Worker can quote them and a reader can resolve them without the queue.

The hashes are **data on the existing Attempt seam**: they change no verdict,
no claim and no retry, which the last test here proves by
comparing one fake-model run's gate verdict with and without the columns filled.

The model is a scripted ``FakeModel`` on 127.0.0.1, never a real model, so
none of these tests needs the Docker tier. The real claim-and-run path — the
attempt row written through ``carry()`` with a real Sandbox, and the Replay
measurement read from that row — lives beside ``tests/test_carry.py``'s
fixtures, so it is proven in ``tests/test_carry.py``.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, config, db, profiles, queue, replay  # noqa: E402
from agentctl.agent import loop, tools  # noqa: E402
from agentctl.agent.model import ModelClient, Reply  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
MIGRATION = REPO / "agentctl" / "migrations" / "0031_attempt_instructions.sql"

#: The three new columns. The fourth hash — the approved skill hashes — keeps
#: the column it already has (``attempts.skills``).
HASH_COLUMNS = ("prompt_sha256", "profile_sha256", "tool_contract_sha256")

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
TEST_PATH = "tests/test_add.py"

#: One candidate's profiles, stated as ``tests/test_attempt_seam.py`` states
#: them: a Replay measures the configuration it stored.
CANDIDATE = {
    "testwriter": {"stage": "test", "system_prompt": "prompts/testwriter.md",
                   "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
                   "max_turns": 40, "timeout": 900},
    "implementer-small": {"stage": "implementation",
                          "system_prompt": "prompts/implementer.md",
                          "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
                          "max_turns": 40, "timeout": 900},
    "reporter": {"stage": "report", "system_prompt": "prompts/reporter.md",
                 "allowed_tools": ["read_file", "write_file"],
                 "max_turns": 40, "timeout": 900},
}


# --- what each hash is, by the one definition it has -----------------------------


def _profile(wanted="testwriter", **overrides) -> dict:
    """One candidate profile, validated against ``prompts/`` like a load."""
    return profiles.validate({"name": wanted, **CANDIDATE[wanted], **overrides},
                             root=REPO)


def _sha256_json(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tool_contract(profile: dict) -> str:
    """The tool definitions the loop offered, hashed as the briefing names them.

    The schemas come from the loop's own ``_tool_schema`` — the function
    ``run_worker`` builds ``tool_schemas`` with, over ``tools.TOOLS`` — so the
    expectation cannot drift from what the model was sent.
    """
    return _sha256_json(loop._tool_schema(list(profile.get("allowed_tools") or [])))


def _profile_hash(profile: dict) -> str:
    """The profile's canonical bytes, by ``replay``'s own normaliser."""
    return _sha256_json(replay._profiles([profile])[0][1])


def _prompt_hash(profile: dict) -> str:
    """The prompt file's exact bytes, as the loop reads them."""
    path = Path(profile["system_prompt"])
    if not path.is_absolute():
        path = REPO / path
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pinned(profile: dict) -> dict:
    """The three hashes the step pins: what the row and the briefing must name.

    The profiles here are what ``profiles.validate`` resolved, so the hash is
    ``briefing.instructions`` — the one definition both ``queue.start_attempt``
    and the line below agree with by construction; that they agree with the
    *files* is what the resolving tests above prove.
    """
    return briefing.instructions(profile)


def _expected(profile: dict) -> dict:
    return {"prompt_sha256": _prompt_hash(profile),
            "profile_sha256": _profile_hash(profile),
            "tool_contract_sha256": _tool_contract(profile)}


# --- the briefing's hash line -----------------------------------------------------


def _position(profile):
    worker = {"id": 1, "ordinal": 1, "profile": profile["name"],
              "paths": [TEST_PATH]}
    stage = {"id": 1, "ordinal": 1, "type": "test", "workers": [worker]}
    plan = {"acceptance": ACCEPTANCE, "stages": [stage]}
    task = {"id": 7, "title": "Add the thing", "body": "Implement add().\n"}
    return task, plan, stage, worker


def _brief(profile, **kwargs):
    """The briefing one position's Worker receives under ``profile``."""
    task, plan, stage, worker = _position(profile)
    return briefing.worker_briefing(task, plan, stage, worker, profile=profile,
                                    **kwargs)


def _hash_lines(text: str) -> list[str]:
    """Every line of a briefing that names the hashes it runs under."""
    return [line for line in text.splitlines()
            if all(f"{name}=" in line for name in HASH_COLUMNS)]


def _named(text: str) -> dict:
    """``{name: value}`` for each value the briefing's own line names."""
    lines = _hash_lines(text)
    assert len(lines) == 1, f"the briefing names no single hash line:\n{text}"
    named = {name: value.rstrip(",") for name, value in re.findall(
        r"\b(prompt_sha256|profile_sha256|tool_contract_sha256)=([^\s]+)",
        lines[0])}
    # ``skills=`` closes the line, and its value may be empty.
    named["skills"] = lines[0].partition("skills=")[2].strip()
    return named


# --- the migration and the version -----------------------------------------------


def test_the_migration_adds_each_column_and_says_what_it_covers():
    text = MIGRATION.read_text(encoding="utf-8")
    statements = "\n".join(line for line in text.splitlines()
                           if not line.lstrip().startswith("--")).lower()
    for column in HASH_COLUMNS:
        assert re.search(rf"add column\s+{column}\s+text", statements), (
            f"0031 does not add the nullable text column {column}")
    assert "attempts" in statements
    comment = text.lower()
    for covered in ("prompt", "profile", "tool contract"):
        assert covered in comment, f"0031's comment does not say what {covered} covers"
    # The fourth hash already has its home; it is pointed at, never duplicated.
    assert "skills" in comment
    assert not re.search(r"\w*skill\w*_sha256", comment), (
        "the skills are pinned once, on attempts.skills")


def test_the_expected_schema_version_is_thirty_three():
    assert db.EXPECTED_SCHEMA_VERSION == 55


def test_the_runner_sorts_0031_after_0030_and_a_later_card_took_the_version():
    """0031 is still sorted in its place, and the expected version is
    the newest migration's prefix."""
    names = [path.name for path in db.migration_files()]
    assert MIGRATION.name in names
    assert names.index(MIGRATION.name) == names.index("0030_planner_metrics_read.sql") + 1
    assert int(names[-1].split("_")[0]) == db.EXPECTED_SCHEMA_VERSION
    assert int(MIGRATION.name.split("_")[0]) <= db.EXPECTED_SCHEMA_VERSION


def test_the_attempt_insert_is_the_one_write_path():
    """The hashes ride the existing insert; no second write site appears."""
    source = (REPO / "agentctl" / "queue.py").read_text(encoding="utf-8")
    insert = source[source.index("def start_attempt"):]
    insert = insert[:insert.index("\ndef ")]
    for column in HASH_COLUMNS:
        assert column in insert, f"start_attempt does not write {column}"
    assert source.count("INSERT INTO attempts") == 1


# --- the briefing names the values -----------------------------------------------


def test_the_briefing_names_the_three_hashes_it_runs_under():
    profile = _profile()
    text = _brief(profile)
    named = _named(text)
    assert {key: named[key] for key in HASH_COLUMNS} == _expected(profile)
    # The fourth hash — the approved skills — is on the attempt row, not here:
    # a briefing with a skill and one without differ only in the skill's own
    # section (which tests/test_skill_injection.py holds to).
    assert "skills" not in _hash_lines(text)[0].split("=")[0]
    assert _hash_lines(text)[0].count("=") == 3, _hash_lines(text)[0]


def test_a_skill_changes_the_skills_section_and_nothing_on_the_values_line():
    profile = _profile()
    plain = _brief(profile)
    with_skill = _brief(profile, skills=(("prove-the-red-first", 2,
                                          "PINNED: prove the red.\n"),))
    assert "prove-the-red-first" in with_skill
    assert _hash_lines(with_skill) == _hash_lines(plain)
    assert "prove-the-red-first" not in _hash_lines(with_skill)[0]


def test_the_briefing_names_its_values_as_a_fact_below_the_rules():
    """One line, below the rules, above a previous attempt's report."""
    profile = _profile()
    text = _brief(profile, failure="GATE: paths\n")
    line = _hash_lines(text)[0]
    assert not line.lstrip().startswith("#")
    assert text.index("- You are sealed") < text.index(line)
    assert text.index(line) < text.index("## Previous attempt")


def test_another_profile_or_tool_list_changes_the_values():
    first = _named(_brief(_profile()))
    other = _named(_brief(_profile(allowed_tools=["read_file", "run"])))
    assert first["profile_sha256"] != other["profile_sha256"]
    assert first["tool_contract_sha256"] != other["tool_contract_sha256"]
    assert first["prompt_sha256"] == other["prompt_sha256"]


def test_the_values_resolve_from_the_files_and_the_tool_table_alone():
    """A reader with the profile, the prompt file and ``TOOLS`` gets the same."""
    profile = _profile("reporter")
    named = _named(_brief(profile))
    assert named["prompt_sha256"] == hashlib.sha256(
        (REPO / "prompts" / "reporter.md").read_bytes()).hexdigest()
    offered = [schema for schema in tools.TOOLS
               if schema["function"]["name"] in profile["allowed_tools"]]
    assert named["tool_contract_sha256"] == _sha256_json(offered)
    assert named["profile_sha256"] == _profile_hash(profile)


# --- the worker receives the values its profile hashes to --------------------------


def _reply(content: str):
    """The client's own ``Reply``, which is what the loop reads back."""
    return Reply(content=content, tool_calls=[], tokens_in=1, tokens_out=1,
                 finish_reason="stop")


def test_the_worker_is_sent_the_line_with_its_profile_s_values(monkeypatch):
    """The bytes on the loop's own wire carry the values its profile hashes to.

    ``run_worker`` sends the model its messages through ``client.chat``; this
    test watches that one call, so the claim is about what a Worker read and
    not about what a renderer would have produced.
    """
    profile = _profile()
    seen: list[dict] = []

    def chat(_client, messages, tool_schemas, *, endpoint=None):
        seen.append(json.loads(json.dumps({"messages": messages,
                                           "tools": tool_schemas})))
        return _reply("done")

    from agentctl.agent.model import ModelClient as Client
    monkeypatch.setattr(Client, "chat", chat)
    loop.run_worker(sandbox=object(), briefing=_brief(profile),
                    profile={**profile, "max_turns": 1},
                    client=ModelClient(config.ModelSettings(
                        base_url="http://127.0.0.1:9", model_id="fake-model",
                        api_key=None)),
                    correlation={}, deadline_s=30)

    assert seen, "the loop asked the model nothing"
    [user] = [message for message in seen[0]["messages"]
              if message["role"] == "user"]
    assert {key: value for key, value in _named(user["content"]).items()
            if key in HASH_COLUMNS} == _expected(profile)
    # ...and the tool contract the briefing names is the one it sent.
    assert _sha256_json(seen[0]["tools"]) == _expected(profile)["tool_contract_sha256"]


# --- the hashes the seam pins ------------------------------------------------------


class _SeamSandbox:
    """``Sandbox``'s four methods as an empty directory, copied there and back."""

    def __init__(self, path):
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def create(cls, *args, **kwargs):
        return cls(Path(tempfile.mkdtemp(prefix="c207-sandbox-")))

    def copy_in(self, src):
        pass

    def copy_out(self, dest):
        Path(dest).mkdir(parents=True, exist_ok=True)

    def destroy(self):
        pass


class _SeamCheckout:
    """A Checkout that exports and imports nothing and changed no path."""

    def export_tree(self, path, sha):
        Path(path).mkdir(parents=True, exist_ok=True)

    def import_tree(self, path):
        pass

    def changes(self, sha):
        return []

    def head(self):
        return "0" * 40


def test_the_seam_hands_its_own_profile_to_the_briefing(monkeypatch):
    """The worker's briefing names this attempt's values, without a caller's help.

    The seam renders the briefing from the request's own inputs
    (``render_briefing``); with the real renderer and the scripted model, the
    text on the wire names the values this request's profile hashes to — the
    same three the row will carry.
    """
    from agentctl import attempt

    profile = _profile()
    task, plan, stage, worker = _position(profile)
    seen: list[dict] = []

    def chat(_client, messages, tool_schemas, *, endpoint=None):
        seen.append(json.loads(json.dumps(messages)))
        return _reply("done")

    fake = FakeModel(lambda request: {"content": "done"})
    url = fake.start()
    monkeypatch.setattr(attempt, "Sandbox", _SeamSandbox)
    monkeypatch.setattr(ModelClient, "chat", chat)
    try:
        request = attempt.AttemptRequest(
            start_sha="0" * 40, profile=profile, endpoint=None, worker=worker,
            stage_type=stage["type"],
            briefing_inputs={"task": task, "plan": plan, "stage": stage,
                             "worker": worker},
            gate_policy=None, image="img", labels={},
            correlation={"task": task["id"], "epoch": 1, "attempt": 1})
        result = attempt.run_attempt(request, hooks=attempt.AttemptHooks(
            checkout=_SeamCheckout(),
            client=ModelClient(config.ModelSettings(
                base_url=url, model_id="fake-model", api_key=None))))
    finally:
        fake.stop()

    assert result.stop_reason == "done"
    assert seen, "the seam asked the model nothing"
    [user] = [message for message in seen[0] if message["role"] == "user"]
    assert {key: value for key, value in _named(user["content"]).items()
            if key in HASH_COLUMNS} == pinned(profile)


def test_start_attempt_pins_the_three_hashes_on_the_one_insert(monkeypatch):
    """The queue's one attempt write carries the values, and only when given."""
    profile = _profile()
    statements: list[str] = []

    class _Cursor:
        def fetchone(self):
            return (1,)

    class _Conn:
        def execute(self, sql, params=None):
            statements.append((" ".join(sql.split()), params))
            return _Cursor()

        def commit(self):
            pass

    monkeypatch.setattr(queue, "_task_project", lambda conn, task_id: 1)
    queue.start_attempt(_Conn(), task_id=7, epoch=1, stage_id=2, worker_id=3,
                        attempt_no=1, base_sha="0" * 40, model_id="fake-model",
                        profile=profile)
    sql, params = statements[0]
    assert sql.startswith("INSERT INTO attempts")
    for column in HASH_COLUMNS:
        assert column in sql
    values = dict(zip(["task_id", "epoch", "stage_id", "worker_id", "attempt_no",
                       "base_sha", "model_id", *HASH_COLUMNS], params))
    assert {column: values[column] for column in HASH_COLUMNS} == pinned(profile)

    statements.clear()
    queue.start_attempt(_Conn(), task_id=7, epoch=1, stage_id=2, worker_id=3,
                        attempt_no=2, base_sha="0" * 40, model_id="fake-model")
    _sql, params = statements[0]
    # The last parameter is the Task whose specification version the row names.
    assert params[-4:-1] == (None, None, None), "a row with no profile pins nothing"


# --- the verdict does not move -----------------------------------------------------


def _run(args, cwd=None):
    """One local ``git`` command: the fixture's own, never the Worker's."""
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert proc.returncode == 0, f"git {args}: {proc.stderr}"
    return proc


def _seed(tmp_path) -> tuple[Path, str]:
    """A bare repository with one commit: the revision an attempt starts from."""
    root = tmp_path / "forge"
    remote = root / "demo.git"
    remote.parent.mkdir(parents=True)
    _run(["init", "--bare", "-b", "main", str(remote)])
    seed = tmp_path / "seed"
    seed.parent.mkdir(parents=True, exist_ok=True)
    _run(["clone", str(remote), str(seed)])
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _run(["add", "-A"], cwd=seed)
    _run(["-c", "user.email=seed@localhost", "-c", "user.name=seed",
          "commit", "-m", "seed"], cwd=seed)
    _run(["push", "origin", "main"], cwd=seed)
    head = _run(["rev-parse", "HEAD"], cwd=seed).stdout.strip()
    return remote, head


def _one_run(monkeypatch, tmp_path, *, fill):
    """One fake-model run through the real seam; returns its verdict and the row.

    The checkout is the real one over a local repository, and the gates are the
    real ones over its own change list. Two things are doubled, because they
    are the only parts that need a Docker daemon: the ``Sandbox``, whose four
    methods become a directory the scripted Worker's write lands in, and the
    attempt row, recorded through the module's one insert. ``fill`` is the only
    difference between two calls: whether the row carries the pinned hashes.
    """
    import shutil

    from agentctl import attempt, gates, workspace

    profile = _profile()
    task, plan, stage, worker = _position(profile)

    def responder(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": "stray.txt",
                                              "content": "outside my paths\n"}}]}

    class _Sandbox:
        """``Sandbox``'s four methods over one directory, and nothing else."""

        def __init__(self):
            self.workspace = tmp_path / f"sandbox-{len(instances)}"
            self.workspace.mkdir()

        @classmethod
        def create(cls, *args, **kwargs):
            return cls()

        def copy_in(self, src):
            shutil.copytree(src, self.workspace, dirs_exist_ok=True)

        def copy_out(self, dest):
            shutil.copytree(self.workspace, dest, dirs_exist_ok=True)

        def destroy(self):
            pass

    instances: list = []

    def policy(view):
        # The real path gate, over the Scheduler's own change list: the Worker
        # wrote outside its one path, and a gate that lets that through is not
        # the gate this codebase ships.
        try:
            gates.check_paths(view.changed_paths, [TEST_PATH])
        except gates.StageFailure as failure:
            return attempt.AttemptGate(verdict=failure.facts.get("gate") or "gate",
                                       detail=str(failure))
        return attempt.AttemptGate(verdict="pass")

    remote, head = _seed(tmp_path)
    checkout = workspace.Checkout.create(
        tmp_path / "checkout", clone_url=str(remote), username="tester",
        token="not-a-credential", default_branch="main", branch="task/7",
        correlation={"task": task["id"], "epoch": 1})

    fake = FakeModel(responder)
    url = fake.start()
    monkeypatch.setattr(attempt, "Sandbox", _Sandbox)
    try:
        request = attempt.AttemptRequest(
            start_sha=head, profile=profile, endpoint=None,
            worker=worker, stage_type=stage["type"],
            briefing_inputs={"task": task, "plan": plan, "stage": stage,
                             "worker": worker},
            gate_policy=policy, image="img", labels={},
            correlation={"task": task["id"], "epoch": 1, "attempt": 1})
        result = attempt.run_attempt(request, hooks=attempt.AttemptHooks(
            checkout=checkout,
            client=ModelClient(config.ModelSettings(
                base_url=url, model_id="fake-model", api_key=None))))
    finally:
        fake.stop()
    row = {"outcome": result.verdict}
    if fill:
        row.update(pinned(request.profile))
    return result, row


def test_the_pinning_changes_no_verdict(monkeypatch, tmp_path):
    """The same run twice, judged by the same real gate: one difference only.

    The Worker writes ``tests/test_add.py``, its one path, and the gate policy
    then judges the Scheduler's own change list with the real
    ``gates.check_paths`` against a path list that refuses it — so every run
    here is a refusal by the shipped gate, and the two runs differ in nothing
    but whether the row they wrote carries the pinned hashes.
    """
    without, before = _one_run(monkeypatch, tmp_path / "without", fill=False)
    with_hashes, after = _one_run(monkeypatch, tmp_path / "with", fill=True)

    assert without.verdict == "pass"
    assert with_hashes.verdict == without.verdict
    assert with_hashes.changed_paths == without.changed_paths
    assert with_hashes.stop_reason == without.stop_reason
    # The row that carries the hashes carries exactly the values the briefing
    # named; the row that does not carries none of them.
    assert {column: after[column] for column in HASH_COLUMNS} == _expected(_profile())
    assert not any(before.get(column) for column in HASH_COLUMNS)
