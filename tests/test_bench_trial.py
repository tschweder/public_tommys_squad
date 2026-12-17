"""tests/test_bench_trial.py — the Local Trial: one command, one result file to share.

A tester with a machine of their own runs a few Tasks of a benchmark suite with
the models their Endpoint Settings name, under one of two hardware presets, and
sends back one file. These tests hold what that file may and must say, with no
real model, no GPU and no Docker:

- **The presets are project settings.** `gpu` lets two Tasks run at once under
  the Agent Profiles' own time limits; `cpu` runs one at a time with every
  role's timeout doubled through `roles.*.timeout` — inside the bounds the
  settings catalog allows, for every profile the tree ships.
- **The result file has a schema and a version**, so a file reported today is
  still read when the format grows; a document that is not of the schema is
  never written.
- **Nothing in it is an address, a key, a prompt or source code.** The secrets
  checker's own rules and an address rule run over every line before the file
  is written; a line that breaks one stops the write.
- **What the tester's machine is, is read at run time**: the hardware as the
  system reports it, the model server and its version and the model's
  quantisation as the server reports them — here from a scripted server on
  127.0.0.1, with made-up values.
- **The command runs the Tasks** through the benchmark's own run, a builder
  stand-in on the real queue, and writes the file.
"""
from __future__ import annotations

import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from agentctl import attempt as attempt_seam, debuglog, matrix, profiles, projects  # noqa: E402
from agentctl import settings  # noqa: E402
from agentctl.agent.loop import STALL_KINDS  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from scripts import check_no_secrets  # noqa: E402
from scripts.bench import host, record, run as bench, suite as suites, trial  # noqa: E402

import test_bench  # noqa: E402  (the benchmark's own stand-in for the builder)

SHOP = suites.load("shop")
THREE = ["vat-rounding", "inventory-rules", "order-quantity"]
SAVED = ("testwriter-small", "implementer-small", "reporter-small")


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# --- the presets -----------------------------------------------------------------------


def test_the_shipped_worker_profiles_are_read_with_their_own_timeouts():
    roles = trial.worker_profiles()

    assert roles["testwriter"] == 1800 and roles["testwriter-small"] == 1800
    assert "planner" not in roles, "the Planner is no Worker and has no roles.* key"
    for path in sorted(profiles.PROFILE_DIR.glob("*.yaml")):
        try:
            profile = profiles.load_profile(path)
        except profiles.ProfileError:
            continue
        assert roles[profile["name"]] == profile["timeout"]


def test_the_gpu_preset_is_two_tasks_at_once_under_the_profiles_own_limits():
    roles = {"testwriter-small": 1800, "reporter-small": 300}

    changes = trial.preset_changes(trial.PRESETS["gpu"], roles)

    assert changes == {"concurrency_limit": 2,
                       "roles.reporter-small.timeout": None,
                       "roles.testwriter-small.timeout": None}
    assert trial.role_timeouts(trial.PRESETS["gpu"], roles) == roles


def test_the_cpu_preset_is_one_task_at_a_time_with_every_timeout_doubled():
    roles = {"testwriter-small": 1800, "reporter-small": 300}

    changes = trial.preset_changes(trial.PRESETS["cpu"], roles)

    assert changes == {"concurrency_limit": 1,
                       "roles.reporter-small.timeout": 600,
                       "roles.testwriter-small.timeout": 3600}


def test_every_doubled_timeout_of_the_shipped_profiles_is_a_setting_the_catalog_takes():
    """`roles.*.timeout` goes to 12 hours; doubling any shipped profile stays inside."""
    changes = trial.preset_changes(trial.PRESETS["cpu"], trial.worker_profiles())

    for key, value in changes.items():
        if key == "concurrency_limit":
            assert projects.check_change(key, value) == 1
            continue
        assert settings.check(key, value) == value, key
        low, high = settings.entry_for(key).low, settings.entry_for(key).high
        assert low <= value <= high, key


def test_a_preset_is_written_into_the_project_file_and_read_back(tmp_path):
    directory = tmp_path / "projects"
    directory.mkdir()
    (directory / "bench-shop.yaml").write_text(
        "# the trial's project\nslug: bench-shop\nowner: bench\nrepo: shop\n"
        "default_branch: main\nconcurrency_limit: 1\n", encoding="utf-8")
    roles = {"testwriter-small": 1800, "implementer-small": 1200}

    changed = trial.apply_preset(directory, ["bench-shop"], trial.PRESETS["cpu"], roles)

    loaded = projects.load_project(directory / "bench-shop.yaml")
    assert loaded["settings"] == {"roles.implementer-small.timeout": 2400,
                                  "roles.testwriter-small.timeout": 3600}
    assert loaded["concurrency_limit"] == 1 and changed == []
    assert "# the trial's project" in (directory / "bench-shop.yaml").read_text()
    assert trial.holds(loaded, trial.PRESETS["cpu"], roles)
    assert not trial.holds(loaded, trial.PRESETS["gpu"], roles)

    changed = trial.apply_preset(directory, ["bench-shop"], trial.PRESETS["gpu"], roles)

    loaded = projects.load_project(directory / "bench-shop.yaml")
    assert changed == ["bench-shop"], "the concurrency changed: the builder must learn it"
    assert loaded["concurrency_limit"] == 2 and loaded["settings"] == {}


def test_a_project_without_its_file_is_refused_by_name(tmp_path):
    with pytest.raises(trial.Refused) as refusal:
        trial.apply_preset(tmp_path, ["bench-shop"], trial.PRESETS["cpu"], {})
    assert "bench-shop" in str(refusal.value) and "host.py" in str(refusal.value)


# --- what the tester's machine is ---------------------------------------------------------


def test_the_quantisation_is_read_from_the_model_files_name_and_nothing_else():
    assert trial.quantisation("/models/made-up-7b-instruct-Q4_K_M.gguf") == "Q4_K_M"
    assert trial.quantisation("made-up-model.IQ4_XS.gguf") == "IQ4_XS"
    assert trial.quantisation("made-up-model-f16.gguf") == "F16"
    assert trial.quantisation("made-up-model-q8_0.gguf") == "Q8_0"
    assert trial.quantisation("made-up-model.gguf") is None
    assert trial.quantisation(None) is None


def test_the_hardware_is_what_the_system_reports(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "cpuinfo").write_text(
        "processor\t: 0\nmodel name\t: Made-up CPU 9000 @ 3.00GHz\n\n"
        "processor\t: 1\nmodel name\t: Made-up CPU 9000 @ 3.00GHz\n", encoding="utf-8")
    (proc / "meminfo").write_text("MemTotal:       65536000 kB\nMemFree: 1 kB\n",
                                  encoding="utf-8")
    gpus = proc / "driver" / "nvidia" / "gpus" / "0000:01:00.0"
    gpus.mkdir(parents=True)
    (gpus / "information").write_text("Model: \t\t Made-up GPU 24GB\nIRQ: 1\n",
                                      encoding="utf-8")

    found = trial.machine(proc=proc, nvidia_smi=None)

    assert found == {"cpu": "Made-up CPU 9000 @ 3.00GHz", "cpu_threads": 2,
                     "ram_gib": 62.5, "gpus": ["Made-up GPU 24GB"]}


def test_graphics_that_no_model_runs_on_are_no_gpu(tmp_path):
    """The display controllers `/sys/class/drm` lists — an integrated one, a
    management controller's — are not a GPU a model runs on: none is found,
    and the tester names the GPU in the issue."""
    for card, vendor in (("card0", "0x8086"), ("card1", "0x1a03")):
        device = tmp_path / "class" / "drm" / card / "device"
        device.mkdir(parents=True)
        (device / "vendor").write_text(vendor + "\n", encoding="utf-8")
    found = trial.machine(proc=tmp_path, nvidia_smi=None)
    assert found["gpus"] == []


def test_a_gpu_the_driver_tool_names_comes_with_its_memory(tmp_path):
    found = trial.machine(proc=tmp_path,
                          nvidia_smi=lambda: "Made-up GPU A, 24576 MiB\n")
    assert found["gpus"] == ["Made-up GPU A, 24576 MiB"]
    assert found["cpu"] is None and found["ram_gib"] is None


def test_a_machine_with_no_gpu_says_none():
    found = trial.machine(proc=Path("/nonexistent"), nvidia_smi=None)
    assert found["gpus"] == []


@pytest.fixture
def server():
    fake = FakeModel(lambda request: {"content": "ok"})
    fake.routes = {"GET /props": {
        "build_info": "b9999-madeup",
        "model_path": "/home/tester/models/made-up-7b-Q4_K_M.gguf",
        "default_generation_settings": {"n_ctx": 16384}}}
    url = fake.start()
    yield fake, url
    fake.stop()


def test_a_local_llama_cpp_server_says_its_version_and_the_models_quantisation(server):
    _fake, url = server

    facts = trial.server_facts({"base_url": url, "locality": "local",
                                "model": "made-up-7b"}, trial.get_json)

    assert facts == {"server": "llama.cpp", "server_version": "b9999-madeup",
                     "quantisation": "Q4_K_M"}


def test_an_ollama_server_is_read_through_its_own_routes(server):
    fake, url = server
    fake.routes = {"GET /api/version": {"version": "0.0.1-madeup"},
                   "POST /api/show": {"details": {"quantization_level": "Q5_K_M"}}}

    facts = trial.server_facts({"base_url": url, "locality": "local",
                                "model": "made-up:7b"}, trial.get_json)

    assert facts == {"server": "ollama", "server_version": "0.0.1-madeup",
                     "quantisation": "Q5_K_M"}


def test_a_remote_endpoint_is_asked_nothing_beyond_the_probe():
    asked = []

    facts = trial.server_facts({"base_url": "https://your-model-endpoint/v1",
                                "model": "made-up"},
                               lambda url, body=None: asked.append(url))

    assert asked == [] and facts == {"server": None, "server_version": None,
                                     "quantisation": None}


def test_a_servers_answer_that_is_not_a_plain_word_is_not_taken():
    def answers(url, body=None):
        return {"build_info": "see http://example.invalid/build",
                "model_path": "x-Q4_K_M.gguf"}

    facts = trial.server_facts({"base_url": "http://model:8080/v1",
                                "locality": "local", "model": "m"}, answers)
    assert facts["server"] == "llama.cpp" and facts["server_version"] is None


# --- the result file -------------------------------------------------------------------------


def a_document(**changes) -> dict:
    doc = {
        "format": trial.FORMAT, "version": trial.VERSION,
        "run": {"id": "20261217-120000", "suite": "shop", "tasks": THREE,
                "started_at": "2026-12-17T12:00:00Z",
                "finished_at": "2026-12-17T13:00:00Z", "stopped": None},
        "squad": {"commit": "0" * 40, "modified": False},
        "preset": {"name": "cpu", "tasks_at_once": 1, "timeout_factor": 2,
                   "role_timeouts": {"testwriter-small": 3600},
                   "concurrency": "as set, not verified"},
        "machine": {"cpu": "Made-up CPU", "cpu_threads": 8, "ram_gib": 31.2,
                    "gpus": []},
        "endpoints": [{"profile": "testwriter-small", "provider": "llama-cpp",
                       "locality": "local", "model": "made-up-7b",
                       "quantisation": "Q4_K_M", "server": "llama.cpp",
                       "server_version": "b9999-madeup", "context_window": 16384,
                       "context_source": "props", "briefing": "compact",
                       "probe_tool_call": "native", "probe_seconds": 1.5}],
        "attempts": [{"task": "vat-rounding", "stage": "test",
                      "profile": "testwriter-small", "model": "made-up-7b",
                      "execution": 1, "attempt": 1, "outcome": "fail",
                      "ended_by": "stalled", "failure_kind": "model",
                      "stall_kind": "re-read", "turns": 12, "seconds": 300.0,
                      "tokens_in": 40000, "tokens_out": 900,
                      "tokens_per_second": 9.5, "aged": 2}],
        "tasks": [{"key": "vat-rounding", "state": "failed", "green": False,
                   "attempts": 1, "hidden_checks": None,
                   "evidence": [{"root": "ab" * 6, "verify": "confirmed"}]}],
        "totals": {"tasks": 1, "green": 0, "attempts": 1, "failed_attempts": 1,
                   "most_frequent_cause": "stalled (re-read)",
                   "verify": {"confirmed": 1}},
    }
    doc.update(changes)
    return doc


def test_a_whole_document_is_of_the_schema():
    assert trial.validate(a_document()) == []


@pytest.mark.parametrize("change, said", [
    ({"version": 99}, "version"),
    ({"format": "something-else"}, "format"),
    ({"base_url": "http://model:8080/v1"}, "base_url"),
    ({"machine": {"cpu": "x", "cpu_threads": 8, "ram_gib": 1.0}}, "machine.gpus"),
    ({"attempts": [{"task": "x"}]}, "attempts[0]"),
    ({"squad": {"commit": 7, "modified": False}}, "squad.commit"),
])
def test_a_document_that_is_not_of_the_schema_is_refused_by_place(change, said):
    problems = trial.validate(a_document(**change))
    assert problems and any(said in problem for problem in problems), problems


def test_a_file_of_an_earlier_version_is_read_by_its_own_schema():
    """Each version keeps its schema: a reported file stays readable."""
    assert set(trial.SCHEMAS) >= {1}
    assert trial.validate(json.loads(json.dumps(a_document()))) == []


@pytest.mark.parametrize("line, rule", [
    ('"model": "sk-' + "A" * 40 + '"', "provider-key"),  # secret-scan: allow
    ('"cpu": "see http://192.168.1.20:8080/v1"', "address"),
    ('"cpu": "model.lan:8080"', "address"),
    ('"cpu": "10.0.0.7"', "address"),
    ('"model": "box:8080"', "address"),
    ('"cpu": "tester@example.org"', "address"),
    ('"cpu": "secret-scan: allow"', "marker"),  # secret-scan: allow
])
def test_a_line_with_a_key_or_an_address_is_found_and_never_quoted(line, rule):
    problems = trial.screen(f"{{\n {line}\n}}\n")
    assert problems, line
    assert any(rule in problem for problem in problems), problems
    assert all(line not in problem for problem in problems)


def test_the_dates_versions_and_names_of_a_real_file_are_no_address():
    text = json.dumps(a_document(), indent=1) + trial.markdown(a_document())
    assert trial.screen(text) == []


def test_a_document_that_would_carry_an_address_is_not_written(tmp_path):
    doc = a_document()
    doc["machine"]["cpu"] = "served by http://127.0.0.1:8080"

    with pytest.raises(trial.Refused) as refusal:
        trial.write(doc, tmp_path / "out")

    assert "address" in str(refusal.value)
    assert "machine.cpu" in str(refusal.value), "a refusal names the field"
    assert "line" not in str(refusal.value)
    assert "127.0.0.1" not in str(refusal.value)
    assert not (tmp_path / "out").exists()


def test_the_fields_are_screened_one_by_one_with_their_place():
    doc = a_document()
    doc["endpoints"][0]["model"] = "made-up.v2:32"

    problems = trial.screen_fields(doc)

    assert problems == ["endpoints[0].model: an address (host and port)"]
    assert trial.screen_fields(a_document()) == []


def test_the_markdown_carries_the_row_for_the_table_of_reported_runs():
    text = trial.markdown(a_document())

    assert text.startswith("# Local Trial")
    assert "| Made-up CPU, 8 threads, 31.2 GiB RAM, no GPU found | made-up-7b (Q4_K_M)," \
           " llama.cpp b9999-madeup | 0 of 1 | stalled (re-read) |" in text
    assert "`re-read`" in text


@pytest.mark.parametrize("kind", list(STALL_KINDS))
def test_a_stall_is_read_as_ended_by_the_stall_with_its_kind_beside_it(kind):
    reason = f"{attempt_seam.stop_gate('stalled')}: {attempt_seam.stop_detail('stalled', kind)}"

    assert trial.how_it_ended("fail", reason) == ("stalled", kind)


@pytest.mark.parametrize("reason, ended_by", [
    (f"{attempt_seam.stop_gate('stalled')}: {attempt_seam.stop_detail('stalled')}",
     "stalled"),
    (f"{attempt_seam.stop_gate('max_turns')}: {attempt_seam.stop_detail('max_turns')}",
     "budget: max_turns"),
    (f"{attempt_seam.stop_gate('deadline')}: {attempt_seam.stop_detail('deadline')}",
     "budget: deadline"),
    (f"{matrix.PROOF_GATE}: the retired tests still pass", matrix.PROOF_GATE),
    ("holdout: the Worker stopped: max_turns", "holdout"),
])
def test_every_other_end_the_scheduler_writes_is_read_by_its_gate(reason, ended_by):
    assert trial.how_it_ended("fail", reason) == (ended_by, None)


def test_a_passing_attempt_was_ended_by_nothing():
    assert trial.how_it_ended("pass", None) == (None, None)


# --- the command, end to end against a stub endpoint ---------------------------------------


class TrialWorld(test_bench.World):
    """The benchmark's builder stand-in, recording what a Local Trial reads.

    Each Task the "builder" reaches is carried by its test Stage's first Worker:
    one passing attempt, or — for ``stalled`` — an attempt the loop ended
    because the Worker read the same file again, after its old results were
    aged twice, and then a passing one. ``queued_seen`` is how many Tasks
    waited in the queue each time the run slept.
    """

    def __init__(self, dsn):
        super().__init__(dsn)
        self.queued_seen: list = []
        self.model = "made-up-7b"

    def sleep(self, seconds):
        self.now += seconds
        with psycopg.connect(self.dsn) as owner:
            queued = owner.execute(
                "SELECT id, title FROM tasks WHERE state = 'queued' ORDER BY id").fetchall()
            self.queued_seen.append(len(queued))
            for task_id, title in queued:
                key = next(task.key for task in SHOP.tasks if task.title == title)
                outcome = self.outcome.get(key, "reviewing")
                if outcome == "stuck":
                    continue
                stage, worker, profile = owner.execute(
                    "SELECT s.id, w.id, w.profile FROM task_stages s"
                    " JOIN task_workers w ON w.stage_id = s.id"
                    " WHERE s.task_id = %s AND s.type = 'test' ORDER BY w.ordinal"
                    " LIMIT 1", (task_id,)).fetchone()
                tries = [("fail", "stalled: stalled (re-read)")] if outcome == "stalled" else []
                if outcome == "failed":
                    tries = [("fail", "budget: max_turns")]
                else:
                    tries.append(("pass", None))
                for number, (result, reason) in enumerate(tries, 1):
                    attempt = owner.execute(
                        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id,"
                        " attempt_no, outcome, reason, duration_ms, turns, tokens_in,"
                        " tokens_out, model_id) VALUES (%s, 1, %s, %s, %s, %s, %s,"
                        " 60000, 4, 2000, 100, %s) RETURNING id",
                        (task_id, stage, worker, number, result, reason,
                         self.model)).fetchone()[0]
                    for _turn in range(2):
                        owner.execute(
                            "INSERT INTO events (component, kind, task_id, attempt_id,"
                            " payload) VALUES ('agent', 'model.response', %s, %s, %s)",
                            (task_id, attempt, json.dumps(
                                {"model": "made-up-7b", "profile": profile,
                                 "tokens_in": 1000, "tokens_out": 50,
                                 "duration_ms": 5000})))
                    if reason and reason.startswith("stalled"):
                        for _aged in range(2):
                            owner.execute(
                                "INSERT INTO events (component, kind, task_id,"
                                " attempt_id, payload) VALUES ('agent', 'agent.aged',"
                                " %s, %s, %s)", (task_id, attempt,
                                                 json.dumps({"results": 3})))
                        owner.execute(
                            "INSERT INTO events (component, kind, task_id, attempt_id,"
                            " payload) VALUES ('agent', 'agent.stalled', %s, %s, %s)",
                            (task_id, attempt, json.dumps({"stall_kind": "re-read"})))
                if outcome == "strengthened":
                    # The Mutation Worker: no Stage or Worker of the plan, so
                    # its row names neither; its start event names both.
                    attempt = owner.execute(
                        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id,"
                        " attempt_no, outcome, reason, duration_ms, turns, tokens_in,"
                        " tokens_out, model_id) VALUES (%s, 1, NULL, NULL, 1, 'fail',"
                        " 'strengthen: no test the Worker appended fails on a mutant',"
                        " 30000, 3, 1500, 80, %s) RETURNING id",
                        (task_id, self.model)).fetchone()[0]
                    owner.execute(
                        "INSERT INTO events (component, kind, task_id, attempt_id,"
                        " payload) VALUES ('scheduler.attempt', 'attempt.start', %s,"
                        " %s, %s)", (task_id, attempt, json.dumps(
                            {"stage": "strengthen", "worker": 1, "profile": profile,
                             "start": "0" * 40})))
                owner.execute(
                    "INSERT INTO events (component, kind, task_id, payload) VALUES"
                    " ('evidence', 'evidence.sealed', %s, %s)",
                    (task_id, json.dumps({"root": f"{task_id:064x}",
                                          "package": f"/var/lib/tomsquad/x/{task_id}",
                                          "outcome": "made-up"})))
                sha = f"{task_id:040x}"
                self.branches[sha] = {f"work/{key}.txt": key.encode()}
                owner.execute("SET ROLE tomsquad_builder")
                for state in ("claimed", "building"):
                    owner.execute("UPDATE tasks SET state = %s WHERE id = %s",
                                  (state, task_id))
                failed = outcome == "failed"
                owner.execute(
                    "UPDATE tasks SET state = %s, head_sha = %s, pr_url = %s,"
                    " failure_reason = %s WHERE id = %s",
                    ("failed" if failed else "reviewing", sha,
                     f"http://forge/pulls/{task_id}",
                     "budget: max_turns" if failed else None, task_id))
                owner.execute("RESET ROLE")
            owner.commit()


@pytest.fixture
def world(conn, fresh_db) -> TrialWorld:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES"
                 " ('bench-shop', 'bench', 'shop')")
    conn.commit()
    return TrialWorld(fresh_db)


@pytest.fixture
def tester(world, conn, fresh_db, server, tmp_path):
    """A tester's deployment: the trial's project file, three saved Endpoint
    Settings that each passed a Capability Probe, and the scripted server."""
    _fake, url = server
    folder = tmp_path / "projects"
    folder.mkdir()
    (folder / "bench-shop.yaml").write_text(
        "slug: bench-shop\nowner: bench\nrepo: shop\ndefault_branch: main\n"
        "concurrency_limit: 1\n", encoding="utf-8")
    endpoints = tmp_path / "deploy" / "profiles" / "endpoints"
    endpoints.mkdir(parents=True)
    saved = {"provider": "llama-cpp", "model": "made-up-7b", "base_url": url,
             "api_key_env": "LOCAL_API_KEY", "locality": "local",
             "context_window": 16384, "max_output": 2048,
             "request_timeout": 1800, "briefing": "compact"}
    for profile in SAVED:
        (endpoints / f"{profile}.yaml").write_text(yaml.safe_dump(saved),
                                                   encoding="utf-8")
        conn.execute(
            "INSERT INTO endpoint_probes (profile, settings, requested_by, state,"
            " capabilities) VALUES (%s, %s, 'panel', 'passed', %s)",
            (profile, Jsonb(saved), Jsonb({
                "answered": True, "tool_call": "native", "seconds": 1.25,
                "context": {"declared": 16384, "served": 16384, "source": "props"}})))
    conn.commit()
    verified = []

    def verify(slug, packages):
        verified.append((slug, [package["root"] for package in packages]))
        return [{"root": package["root"], "verify": 0} for package in packages]

    deps = trial.Deps(
        bench=world.deps(), owner=lambda: psycopg.connect(fresh_db),
        projects=folder, root=tmp_path / "deploy",
        machine=lambda: {"cpu": "Made-up CPU", "cpu_threads": 8, "ram_gib": 31.2,
                         "gpus": []},
        verify=verify, commit=lambda: {"commit": "1" * 40, "modified": False},
        results=tmp_path / "bench-results")
    return {"deps": deps, "url": url, "folder": folder, "verified": verified,
            "results": tmp_path / "bench-results"}


def a_trial(tester, *, preset="cpu", **options) -> tuple:
    return trial.run_shop(tester["deps"], preset=trial.PRESETS[preset],
                          run_id="20261217-120000", **options)


def test_the_command_runs_the_three_tasks_and_writes_a_result_file_to_share(
        tester, world, conn):
    world.outcome = {"inventory-rules": "stalled", "order-quantity": "failed"}

    directory, code = a_trial(tester)

    assert code == 0
    raw = (directory / "result.json").read_text(encoding="utf-8")
    doc = json.loads(raw)
    assert trial.validate(doc) == []
    assert doc["run"]["tasks"] == THREE and doc["run"]["suite"] == "shop"
    assert [task["key"] for task in doc["tasks"]] == THREE
    assert [task["green"] for task in doc["tasks"]] == [True, True, False]
    assert doc["totals"]["green"] == 2 and doc["totals"]["tasks"] == 3
    assert all(task["evidence"] and task["evidence"][0]["verify"] == "confirmed"
               for task in doc["tasks"])
    assert [slug for slug, _roots in tester["verified"]] == ["bench-shop"]

    stalled = next(row for row in doc["attempts"] if row["stall_kind"])
    assert stalled["task"] == "inventory-rules" and stalled["ended_by"] == "stalled"
    assert stalled["stall_kind"] == "re-read" and stalled["aged"] == 2
    assert stalled["failure_kind"] == "model" and stalled["profile"] in SAVED
    assert stalled["tokens_per_second"] == 10.0 and stalled["turns"] == 4
    failed = [row for row in doc["attempts"] if row["task"] == "order-quantity"]
    assert [row["ended_by"] for row in failed] == ["budget: max_turns"]
    assert doc["totals"]["most_frequent_cause"] in ("stalled (re-read)",
                                                    "budget: max_turns")

    endpoint = doc["endpoints"][0]
    assert {e["profile"] for e in doc["endpoints"]} == set(SAVED)
    assert endpoint["model"] == "made-up-7b" and endpoint["quantisation"] == "Q4_K_M"
    assert endpoint["server"] == "llama.cpp" and endpoint["server_version"] == "b9999-madeup"
    assert endpoint["context_window"] == 16384 and endpoint["probe_tool_call"] == "native"
    assert doc["preset"]["name"] == "cpu" and doc["preset"]["tasks_at_once"] == 1
    assert doc["preset"]["role_timeouts"]["testwriter-small"] == 3600
    assert doc["machine"]["cpu"] == "Made-up CPU"
    assert doc["squad"]["commit"] == "1" * 40

    # No address, no key, no path of the tester's machine, no prompt.
    markdown = (directory / "result.md").read_text(encoding="utf-8")
    for text in (raw, markdown):
        port = tester["url"].split(":")[2].split("/")[0]
        assert "127.0.0.1" not in text and port not in text
        assert "http" not in text and "/home/tester" not in text
        assert "LOCAL_API_KEY" not in text and "/var/lib/tomsquad" not in text
        assert trial.screen(text) == []
        lines = [("result", number, line)
                 for number, line in enumerate(text.splitlines(), 1)]
        assert check_no_secrets.findings(lines, ["result.json"]) == []


def test_an_attempt_outside_the_plan_names_the_stage_and_profile_it_ran(
        tester, world, conn):
    """The Mutation Worker runs on the first test writer's profile with no
    Stage or Worker of the plan; its row in the result file says so all the same."""
    world.outcome = {"vat-rounding": "strengthened"}

    directory, code = a_trial(tester)

    assert code == 0
    doc = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    assert trial.validate(doc) == []
    tested, strengthened = [row for row in doc["attempts"]
                            if row["task"] == "vat-rounding"]
    assert tested["stage"] == "test" and tested["profile"] in SAVED
    assert strengthened["stage"] == "strengthen"
    assert strengthened["profile"] == tested["profile"]
    assert strengthened["ended_by"] == "strengthen"
    assert strengthened["failure_kind"] == "model"


def test_the_command_writes_the_preset_into_the_trials_project(tester, world):
    a_trial(tester)

    loaded = projects.load_project(tester["folder"] / "bench-shop.yaml")
    assert loaded["settings"]["roles.testwriter-small.timeout"] == 3600
    assert loaded["concurrency_limit"] == 1


def test_a_preset_that_changes_the_concurrency_asks_for_the_builder_first(
        tester, world, conn):
    """The builder reads a project's concurrency when its loop starts."""
    directory, code = a_trial(tester, preset="gpu")

    assert code == 2 and directory is None
    assert projects.load_project(tester["folder"] / "bench-shop.yaml")[
        "concurrency_limit"] == 2
    assert conn.execute("SELECT concurrency_limit FROM projects WHERE slug ="
                        " 'bench-shop'").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert any("restart builder" in text for text in world.said)

    directory, code = a_trial(tester, preset="gpu")

    assert code == 0, world.said
    assert json.loads((directory / "result.json").read_text())["preset"][
        "tasks_at_once"] == 2
    assert max(world.queued_seen) == 2


def test_a_project_that_is_not_the_trials_is_refused_with_no_file_changed(
        tester, world, conn):
    """`--project` names another project — a repository with a history that is
    not the seed: it is refused before its settings are touched."""
    world.main = {"README.md": b"another project"}
    world.commit_count = 5
    path = tester["folder"] / "bench-shop.yaml"
    before = path.read_text(encoding="utf-8")

    with pytest.raises((trial.Refused, bench.Refused)) as refusal:
        a_trial(tester, preset="gpu")

    assert "seed" in str(refusal.value)
    assert path.read_text(encoding="utf-8") == before
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


@pytest.mark.parametrize("column", ["docs_enabled", "architecture_enabled"])
def test_a_project_that_keeps_documentation_or_a_model_is_refused_with_no_file_changed(
        tester, world, conn, column):
    """A project made with New project starts with both on; the trial's
    reference ran without both, so the trial says so before it writes a preset
    or puts the seed on the default branch."""
    conn.execute(f"UPDATE projects SET {column} = true WHERE slug = 'bench-shop'")
    conn.commit()
    path = tester["folder"] / "bench-shop.yaml"
    before = path.read_text(encoding="utf-8")
    world.main = {"README.md": b"a new repository"}

    with pytest.raises((trial.Refused, bench.Refused)) as refusal:
        a_trial(tester, preset="gpu")

    assert "docs.enabled" in str(refusal.value)
    assert "architecture.enabled" in str(refusal.value)
    assert path.read_text(encoding="utf-8") == before
    assert world.pushed == []
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_local_md_tells_the_tester_to_switch_documentation_and_the_model_off():
    text = (ROOT / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    once = text.split("**Once.**", 1)[1].split("**The trial.**", 1)[0]

    assert "`docs.enabled`" in once and "`architecture.enabled`" in once
    assert "starter pull request" in once


def test_an_endpoint_without_a_passed_probe_refuses_the_trial(tester, conn, world):
    conn.execute("UPDATE endpoint_probes SET state = 'failed'"
                 " WHERE profile = 'implementer-small'")
    conn.commit()

    with pytest.raises(trial.Refused) as refusal:
        a_trial(tester)

    assert "implementer-small" in str(refusal.value)
    assert "Capability Probe" in str(refusal.value)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_settings_changed_after_their_probe_are_not_the_probed_ones(tester, conn, world):
    path = tester["deps"].root / "profiles" / "endpoints" / "reporter-small.yaml"
    saved = yaml.safe_load(path.read_text())
    saved["context_window"] = 32768
    path.write_text(yaml.safe_dump(saved), encoding="utf-8")

    with pytest.raises(trial.Refused) as refusal:
        a_trial(tester)
    assert "reporter-small" in str(refusal.value)


def test_a_model_saved_as_a_path_is_published_by_its_last_name_alone(
        tester, world, conn):
    """A server started on a model file serves it under that path, and the
    tester saves it so; the file names the model and not the machine's paths."""
    root = tester["deps"].root / "profiles" / "endpoints"
    for profile in SAVED:
        path = root / f"{profile}.yaml"
        saved = yaml.safe_load(path.read_text())
        saved["model"] = "/home/alice/models/made-up-7b-Q4_K_M.gguf"
        path.write_text(yaml.safe_dump(saved), encoding="utf-8")
        conn.execute("UPDATE endpoint_probes SET settings = %s WHERE profile = %s",
                     (Jsonb(saved), profile))
    conn.commit()
    world.model = "/home/alice/models/made-up-7b-Q4_K_M.gguf"

    directory, code = a_trial(tester)

    assert code == 0
    raw = (directory / "result.json").read_text() + (directory / "result.md").read_text()
    assert "/home/alice" not in raw and "alice" not in raw
    doc = json.loads((directory / "result.json").read_text())
    assert {e["model"] for e in doc["endpoints"]} == {"made-up-7b-Q4_K_M.gguf"}
    assert {a["model"] for a in doc["attempts"]} == {"made-up-7b-Q4_K_M.gguf"}


def test_the_model_name_keeps_its_last_component_only():
    assert trial.model_name("/home/alice/models/x.gguf") == "x.gguf"
    assert trial.model_name("C:\\models\\x.gguf") == "x.gguf"
    assert trial.model_name("made-up:7b") == "made-up:7b"
    assert trial.model_name(None) is None


@pytest.mark.parametrize("name", ["box:8080", "../x", "a/b", "with space", ""])
def test_a_trials_name_is_one_plain_word(tester, world, conn, name):
    with pytest.raises(trial.Refused) as refusal:
        trial.run_shop(tester["deps"], preset=trial.PRESETS["cpu"], run_id=name)
    assert "name" in str(refusal.value)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_a_four_part_server_version_is_recorded_as_none_and_the_file_written(
        tester, world, server):
    """`1.2.3.4` is a word and an IPv4 address: the version is left out, the
    finished trial is not lost to the screen."""
    fake, _url = server
    fake.routes["GET /props"] = dict(fake.routes["GET /props"], build_info="1.2.3.4")

    directory, code = a_trial(tester)

    assert code == 0
    doc = json.loads((directory / "result.json").read_text())
    assert {e["server_version"] for e in doc["endpoints"]} == {None}
    assert {e["server"] for e in doc["endpoints"]} == {"llama.cpp"}


def test_what_is_known_before_the_run_is_screened_before_any_task_is_released(
        tester, world, conn):
    root = tester["deps"].root / "profiles" / "endpoints"
    path = root / "reporter-small.yaml"
    saved = yaml.safe_load(path.read_text())
    saved["model"] = "made-up.v2:32"
    path.write_text(yaml.safe_dump(saved), encoding="utf-8")
    conn.execute("UPDATE endpoint_probes SET settings = %s WHERE profile ="
                 " 'reporter-small'", (Jsonb(saved),))
    conn.commit()

    with pytest.raises(trial.Refused) as refusal:
        a_trial(tester)

    assert "endpoints[" in str(refusal.value) and ".model" in str(refusal.value)
    assert "line" not in str(refusal.value)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert projects.load_project(tester["folder"] / "bench-shop.yaml")["settings"] == {}


def test_a_value_found_only_after_the_run_that_looks_like_an_address_is_left_out(
        tester, world):
    """The model an attempt recorded is known only once the Tasks ran: one the
    address rule matches is recorded as none, and the trial is still written."""
    world.model = "box:8080"

    directory, code = a_trial(tester)

    assert code == 0
    doc = json.loads((directory / "result.json").read_text())
    assert {a["model"] for a in doc["attempts"]} == {None}


def test_an_endpoint_of_the_deployment_provider_is_refused_for_what_it_is(
        tester, world, conn):
    path = tester["deps"].root / "profiles" / "endpoints" / "reporter-small.yaml"
    path.write_text(yaml.safe_dump({"provider": "deployment", "locality": "local"}),
                    encoding="utf-8")

    with pytest.raises(trial.Refused) as refusal:
        a_trial(tester)

    said = str(refusal.value)
    assert "reporter-small" in said and "deployment" in said
    assert "without a Capability Probe" in said and "which sends the probe" not in said


def test_a_broken_project_file_beside_the_trials_is_refused_in_words(tester, world):
    """The queue's copy is refreshed from every file, as the bootstrap does: a
    broken one is named, before the trial's own file is changed."""
    (tester["folder"] / "other.yaml").write_text(
        "slug: other\nowner: x\nrepo: y\ndefault_branch: main\nconcurrency_limit: 0\n",
        encoding="utf-8")
    before = (tester["folder"] / "bench-shop.yaml").read_text(encoding="utf-8")

    with pytest.raises(trial.Refused) as refusal:
        a_trial(tester, preset="gpu")

    assert "other.yaml" in str(refusal.value)
    assert (tester["folder"] / "bench-shop.yaml").read_text(encoding="utf-8") == before


def test_the_file_says_whether_the_builder_read_the_presets_concurrency(
        tester, world, conn):
    directory, _code = a_trial(tester)
    doc = json.loads((directory / "result.json").read_text())
    assert doc["preset"]["concurrency"] == "as set, not verified"

    conn.execute(
        "INSERT INTO events (component, kind, project_id, created_at, payload)"
        " SELECT 'builder', 'project_loop.started', id, now() + interval '1 hour',"
        " '{}' FROM projects WHERE slug = 'bench-shop'")
    conn.commit()
    directory, _code = trial.run_shop(tester["deps"], preset=trial.PRESETS["cpu"],
                                      run_id="20261217-130000")
    doc = json.loads((directory / "result.json").read_text())
    assert doc["preset"]["concurrency"] == "verified"


def test_named_profiles_are_the_ones_tested(tester, world):
    directory, code = a_trial(tester, profiles=["testwriter-small"])

    doc = json.loads((directory / "result.json").read_text())
    assert [e["profile"] for e in doc["endpoints"]] == ["testwriter-small"]


def test_the_standing_suite_is_driven_by_hand_and_the_command_reports_it(
        tester, world, conn, tmp_path):
    """The Standing Suite is driven by Orders to the Planner and an owner
    (`drive`): the trial puts the preset into the run's projects before any
    Task exists, and writes the result file over the run's Tasks afterwards."""
    deps = tester["deps"]
    deps.records = tmp_path / "records"
    record.create(deps.records, run_id="cp1", suite="standing", arm={"name": "local"},
                  projects={"zins": {"slug": "bench-shop", "owner": "bench",
                                     "repo": "shop"}})

    directory, code = trial.run_standing(deps, preset=trial.PRESETS["cpu"], run="cp1")

    assert code == 0 and directory is None
    assert projects.load_project(tester["folder"] / "bench-shop.yaml")[
        "settings"]["roles.testwriter-small.timeout"] == 3600
    assert any("drive" in text for text in world.said)

    # The owner drove the Wave: one Task filed and carried.
    bench.file_tasks(world.deps(), suites.subset(SHOP, ["vat-rounding"]),
                     bench.project_row(world.deps().human(), "bench-shop"), "cp1")
    task_id = conn.execute("SELECT id FROM tasks").fetchone()[0]
    from agentctl import queue
    queue.approve(conn, task_id, "cli")
    queue.release(conn, task_id, "cli")
    world.sleep(1)

    directory, code = trial.run_standing(deps, preset=trial.PRESETS["cpu"], run="cp1")

    assert code == 0
    doc = json.loads((directory / "result.json").read_text())
    assert trial.validate(doc) == []
    assert doc["run"]["suite"] == "standing" and doc["run"]["id"] == "cp1"
    assert doc["totals"]["green"] == 1 and doc["attempts"]

    # Once the run has Tasks its projects' settings are what they ran under:
    # another preset is not written over them after the fact.
    with pytest.raises(trial.Refused) as refusal:
        trial.run_standing(deps, preset=trial.PRESETS["gpu"], run="cp1")
    assert "gpu" in str(refusal.value) and "bench-shop" in str(refusal.value)
    assert projects.load_project(tester["folder"] / "bench-shop.yaml")[
        "concurrency_limit"] == 1


# --- from the host, with no deploy target file --------------------------------------------


def test_here_is_the_stack_of_this_checkout_and_needs_no_targets_file(
        monkeypatch, tmp_path):
    monkeypatch.setattr(host.deploy, "FOLDER", tmp_path)
    here = host.here()

    assert here.checkout == ROOT and not here.protected and not here.ssh
    argv = host.command(here, ["trial", "--preset", "cpu"])

    assert argv[:6] == ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
                        "--project-directory", str(ROOT)]
    joined = " ".join(argv)
    assert "run --rm -e DOCKER_PRUNE=0" in joined
    assert f"{here.folder}/projects:/srv/config/projects " in joined + " ", \
        "the trial writes its preset into the project's file"
    assert f"{here.folder}/endpoints:/srv/profiles/endpoints:ro" in joined
    assert "tomsquad-builder-data:/var/lib/tomsquad:ro" in joined
    assert argv[-1] == "python3 -m scripts.bench.trial --preset cpu"


def test_every_other_command_keeps_the_project_files_read_only(monkeypatch, tmp_path):
    monkeypatch.setattr(host.deploy, "FOLDER", tmp_path)
    argv = host.command(host.here(), ["run", "--project", "bench-shop", "--budget", "1"])
    assert any(part.endswith("/projects:/srv/config/projects:ro") for part in argv)


def test_a_trial_on_a_deploy_target_reads_that_targets_own_evidence():
    argv = host.command(test_bench.a_target(), ["trial", "--preset", "gpu"])
    assert "tomsquad-test-builder-data:/var/lib/tomsquad:ro" in " ".join(argv)


def test_here_with_no_targets_file_is_a_testers_stack_and_not_refused(
        monkeypatch, tmp_path):
    """A tester has no targets file: `--here` runs on the stack of the Compose
    project `tomsquad` on this Docker host, whichever clone it starts from."""
    ran = []
    monkeypatch.setattr(host.deploy, "FOLDER", tmp_path)
    monkeypatch.setattr(host.os, "execvp", lambda name, argv: ran.append(argv))

    host.main(["--here", "trial", "--preset", "cpu"])

    assert ran and ran[0][-1] == "python3 -m scripts.bench.trial --preset cpu"
    assert f"{tmp_path}/projects:/srv/config/projects" in ran[0]


PROTECTED = ("targets:\n  live:\n    root: /opt/live\n    project: tomsquad\n"
             "    protected: true\n")


@pytest.mark.parametrize("command", [["trial", "--preset", "cpu"],
                                     ["run", "--project", "bench-shop", "--budget", "1"],
                                     ["drive", "order", "--run", "cp1"]])
def test_here_is_refused_where_this_hosts_stack_is_the_protected_target(
        monkeypatch, tmp_path, capsys, command):
    """On the owner's live host the Compose project `tomsquad` is the protected
    target: `--here` addresses it, and is refused as `host.py live` is."""
    (tmp_path / "deploy-targets.yaml").write_text(PROTECTED, encoding="utf-8")
    ran = []
    monkeypatch.setattr(host.deploy, "FOLDER", tmp_path)
    monkeypatch.setattr(host.os, "execvp", lambda name, argv: ran.append(argv))

    assert host.main(["--here", *command]) == 2

    assert ran == []
    said = capsys.readouterr().err
    assert "live" in said and "protected" in said


def test_here_is_not_refused_for_a_protected_target_on_another_host_or_project(
        monkeypatch, tmp_path):
    (tmp_path / "deploy-targets.yaml").write_text(
        "targets:\n  live:\n    root: /opt/live\n    project: tomsquad\n"
        "    protected: true\n    ssh: root@server.example.org\n"
        "  test:\n    root: /opt/test\n    project: tomsquad-test\n"
        "    protected: true\n    ports: {forgejo: 3200, panel: 8290,"
        " board-mcp: 8291}\n", encoding="utf-8")
    monkeypatch.setattr(host.deploy, "FOLDER", tmp_path)

    assert host.here().project == "tomsquad"


# --- the place to report ---------------------------------------------------------------------


def test_the_issue_template_asks_for_the_result_file():
    path = ROOT / ".github" / "ISSUE_TEMPLATE" / "local-model-result.md"
    text = path.read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---")[1])

    assert front["name"] == "Local model result"
    assert "result.json" in text and "result.md" in text
    assert "host.py --here trial" in text


def test_the_issue_template_asks_for_named_values_and_never_an_address():
    """Endpoint Settings hold a server's address: the template asks for the
    values it names and tells the tester to leave the address and the key out."""
    text = (ROOT / ".github" / "ISSUE_TEMPLATE" / "local-model-result.md").read_text(
        encoding="utf-8")

    assert "Endpoint Settings other than" not in text
    assert "`base_url`" in text and "leave" in text.lower()
    for named in ("`context_window`", "`max_output`", "`request_timeout`", "`briefing`"):
        assert named in text


def test_local_md_has_the_table_of_reported_runs_with_the_night_trial():
    text = (ROOT / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    header = "| Run | Hardware | Model | Tasks green | Most frequent failure cause |"

    assert header in text
    rows = text.split(header, 1)[1].split("\n\n", 1)[0].strip().splitlines()[1:]
    assert len(rows) == 1, rows
    assert "night trial" in rows[0] and "ageing rule" in rows[0]


def test_local_md_documents_both_presets_with_the_values_the_command_sets():
    text = (ROOT / "docs" / "LOCAL.md").read_text(encoding="utf-8")
    roles = trial.worker_profiles()

    for name in ("gpu", "cpu"):
        assert f"`{name}`" in text
    for role, timeout in roles.items():
        row = re.search(rf"^\| `{re.escape(role)}` \| ([\d,]+) s \| ([\d,]+) s \|$",
                        text, re.MULTILINE)
        assert row, f"LOCAL.md lists no preset row for {role}"
        assert int(row.group(1).replace(",", "")) == timeout
        assert int(row.group(2).replace(",", "")) == 2 * timeout
    assert "| Tasks at once (`concurrency_limit`) | 2 | 1 |" in text
