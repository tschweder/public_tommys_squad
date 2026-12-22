"""tests/test_bench_drive.py — the arms of an order-driven run, and the commands that drive it.

What is proved here, with no model, no Docker and no panel:

- **An arm is data of the run.** Which Agent Profile uses which Endpoint
  Settings is read from a file given at run time; the repository names the
  shapes — mixed, all-cheap, all-strong — and no model.
- **Claude Code alone is one fresh session per order**, sealed as the run of
  2026-12-14 was, with everything of the deployment given at run time, and its
  cost is what the session reported for itself.
- **The blind review hides which arm made which repository**, and its key is
  kept away from the reviewer.
- **The watcher says what waits for the owner** and reads the money guard
  after every Task.
- **Hidden checks are graded in a sealed Sandbox**, and what comes back from
  it is treated as hostile data.
- **Every command the owner needs exists**, and the host's command hands a
  token to the harness by name, never by value.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from scripts.bench import (actions, arms, claude_code, drive, grading, host,  # noqa: E402
                           money, orders, record, review, watch)

STANDING = orders.load("standing")
PROFILES = ["crosscheck", "docwriter", "holdout", "implementer-small", "modelwriter",
            "planner",
            "reporter", "reporter-small", "reviewer", "testwriter",
            "testwriter-security", "testwriter-small"]
STRONG = {"provider": "anthropic-native", "model": "a-strong-model"}
CHEAP = {"provider": "openrouter", "model": "a-cheap-model"}


def a_run(tmp_path, **arm) -> record.Run:
    return record.create(
        tmp_path, run_id="r1", suite="standing",
        arm={"name": "all-cheap", "kind": "squad", **arm},
        projects={project.key: {"slug": f"bd-{project.key}", "owner": "bench",
                                "repo": f"bd-{project.key}"}
                  for project in STANDING.projects}, clock=lambda: 0.0)


# --- arms ------------------------------------------------------------------------------


def test_the_shipped_profiles_are_the_ones_an_arm_configures():
    assert arms.profile_names() == PROFILES


def test_the_mixed_arm_puts_strong_models_where_the_tests_are_written():
    arm = arms.validate({"name": "mixed", "kind": "squad", "shape": "mixed",
                         "strong": STRONG, "cheap": CHEAP})
    found = arms.endpoints(arm, PROFILES)
    assert {profile for profile, settings in found.items() if settings == STRONG} == {
        "planner", "testwriter", "testwriter-small", "testwriter-security",
        "crosscheck", "reviewer"}
    assert {profile for profile, settings in found.items() if settings == CHEAP} == {
        "implementer-small", "reporter", "reporter-small", "docwriter", "holdout",
        "modelwriter"}


def test_all_cheap_and_all_strong_put_one_model_everywhere():
    cheap = arms.endpoints(arms.validate(
        {"name": "all-cheap", "kind": "squad", "shape": "all-cheap",
         "strong": STRONG, "cheap": CHEAP}), PROFILES)
    assert set(cheap) == set(PROFILES) and all(s == CHEAP for s in cheap.values())
    strong = arms.endpoints(arms.validate(
        {"name": "all-strong", "kind": "squad", "shape": "all-strong",
         "strong": STRONG}), PROFILES)
    assert all(settings == STRONG for settings in strong.values())


def test_all_cheap_may_name_another_model_for_the_planner_as_the_baseline_did():
    planner = {"provider": "openrouter", "model": "a-larger-cheap-model"}
    found = arms.endpoints(arms.validate(
        {"name": "all-cheap", "kind": "squad", "shape": "all-cheap", "cheap": CHEAP,
         "endpoints": {"planner": planner}}), PROFILES)
    assert found["planner"] == planner and found["testwriter"] == CHEAP


def test_a_custom_arm_names_every_profile_itself():
    with pytest.raises(arms.ArmError, match="names no Endpoint Settings for"):
        arms.endpoints(arms.validate(
            {"name": "x", "kind": "squad", "shape": "custom",
             "endpoints": {"planner": STRONG}}), PROFILES)


@pytest.mark.parametrize("arm, said", [
    ({"kind": "squad", "shape": "mixed", "strong": STRONG, "cheap": CHEAP}, "name"),
    ({"name": "x", "kind": "team"}, "kind"),
    ({"name": "x", "kind": "squad", "shape": "fast"}, "shape"),
    ({"name": "x", "kind": "squad", "shape": "mixed", "strong": STRONG}, "cheap"),
    ({"name": "x", "kind": "squad", "shape": "all-cheap",
      "cheap": {"provider": "openrouter"}}, "model"),
    ({"name": "x", "kind": "squad", "shape": "all-cheap",
      "cheap": {**CHEAP, "api_key": "k"}}, "api_key"),
    ({"name": "x", "kind": "squad", "shape": "all-cheap", "cheap": CHEAP,
      "holdout": "yes"}, "holdout"),
    ({"name": "x", "kind": "squad", "shape": "all-cheap",
      "cheap": {**CHEAP, "api_key_env": "sk-or-v1-not-a-name"}}, "name of a variable"),
    ({"name": "x", "kind": "claude-code", "model": "m"}, "image"),
    ({"name": "x", "kind": "claude-code", "model": "m", "image": "i"}, "max_usd"),
])
def test_an_arm_that_cannot_be_run_is_refused_by_what_is_wrong(arm, said):
    with pytest.raises(arms.ArmError, match=said):
        arms.validate(arm)


def test_a_key_the_harness_does_not_know_is_refused_with_the_keys_it_knows(tmp_path):
    """A key dropped without a word would let a run be paid for as one
    configuration and run as another: the refusal names the key and every key
    the arm's kind knows, from the file as from a mapping."""
    with pytest.raises(arms.ArmError) as refused:
        arms.validate({"name": "x", "kind": "squad", "shape": "all-cheap",
                       "cheap": CHEAP, "holdut": True})
    said = str(refused.value)
    assert "`holdut`" in said
    assert all(f"`{key}`" in said for key in arms.SQUAD_KEYS)
    assert "holdout" in arms.SQUAD_KEYS and "holdut" not in arms.SQUAD_KEYS
    with pytest.raises(arms.ArmError) as refused:
        arms.validate(dict(CC_ARM, shape="mixed", cheap=CHEAP))
    said = str(refused.value)
    assert "`cheap`" in said and "`shape`" in said
    assert all(f"`{key}`" in said for key in ("name", "kind", *arms.CLAUDE_CODE_KEYS))
    path = tmp_path / "arm.yaml"
    path.write_text("name: x\nkind: squad\nshape: all-cheap\n"
                    "cheap: {provider: openrouter, model: a-cheap-model}\n"
                    "hold-out: true\n")
    with pytest.raises(arms.ArmError, match="`hold-out`"):
        arms.load(path)


def test_a_squad_arm_switches_documentation_and_the_model_with_two_known_keys():
    """`docs` and `architecture` are keys of a squad Arm: each kept as the file
    gives it, and absent when the file says nothing, so the suite decides."""
    assert "docs" in arms.SQUAD_KEYS and "architecture" in arms.SQUAD_KEYS
    checked = arms.validate({"name": "on", "kind": "squad", "shape": "all-cheap",
                             "cheap": CHEAP, "docs": True, "architecture": False})
    assert checked["docs"] is True and checked["architecture"] is False
    silent = arms.validate({"name": "as-the-suite", "kind": "squad",
                            "shape": "all-cheap", "cheap": CHEAP})
    assert "docs" not in silent and "architecture" not in silent


@pytest.mark.parametrize("key", ["docs", "architecture"])
@pytest.mark.parametrize("value", ["yes", 1, "on", None])
def test_a_switch_that_is_not_true_or_false_is_refused(key, value):
    with pytest.raises(arms.ArmError, match=f"`{key}` is true or false"):
        arms.validate({"name": "x", "kind": "squad", "shape": "all-cheap",
                       "cheap": CHEAP, key: value})


def test_claude_code_alone_has_no_switch():
    """Claude Code alone gets the seed's files as they are: the switch is the
    squad's, and a Claude Code Arm that names it is refused as an unknown key."""
    for key in ("docs", "architecture"):
        with pytest.raises(arms.ArmError, match=f"`{key}`"):
            arms.validate(dict(CC_ARM, **{key: True}))


def _create(tmp_path, run: str, extra: str = "") -> record.Run:
    arm = tmp_path / f"{run}.yaml"
    arm.write_text("name: all-cheap\nkind: squad\nshape: all-cheap\n"
                   "cheap: {provider: openrouter, model: a-cheap-model}\n" + extra)
    code = drive.main(["create", "--run", run, "--suite", "standing", "--arm",
                       str(arm), "--prefix", "bd-", "--owner", "bench",
                       "--results", str(tmp_path)])
    assert code == 0
    return record.load(tmp_path, run)


def _project_files(run: record.Run) -> dict:
    import yaml
    return {path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
            for path in sorted((run.directory / "projects").iterdir())}


def test_an_arm_with_docs_true_writes_enabled_true_into_the_project_file(tmp_path):
    from agentctl import projects
    run = _create(tmp_path, "on", "docs: true\narchitecture: true\n")
    assert run.arm["docs"] is True and run.arm["architecture"] is True
    for name in _project_files(run):
        loaded = projects.load_project(run.directory / "projects" / name)
        assert loaded["docs"]["enabled"] is True, name
        assert loaded["architecture"]["enabled"] is True, name


def test_the_standing_suite_is_named_as_the_glossary_names_it():
    """The glossary's term is "Standing Suite". The benchmark's page, the
    documents beside it and the harness's code and tests write it so, never in
    lower case."""
    term = "Standing Suite"
    assert f"**{term}**:" in (ROOT / "CONTEXT.md").read_text(encoding="utf-8")
    places = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")),
              *sorted((ROOT / "scripts" / "bench").rglob("*.py")),
              *sorted((ROOT / "scripts" / "bench").rglob("*.yaml")),
              *sorted((ROOT / "tests").glob("test_bench*.py"))]
    for path in places:
        said = " ".join(path.read_text(encoding="utf-8").split())
        assert term.lower() not in said, path


def test_an_arm_that_says_nothing_leaves_the_switch_to_the_suite(tmp_path):
    """The Standing Suite runs with both off, so that its numbers stay
    comparable with its baseline; an Arm that names no switch keeps that."""
    assert STANDING.settings["docs"] is False
    assert STANDING.settings["architecture"] is False
    run = _create(tmp_path, "silent")
    for name, written in _project_files(run).items():
        assert written["docs"]["enabled"] is False, name
        assert written["architecture"]["enabled"] is False, name
    run = _create(tmp_path, "one", "docs: true\n")
    for name, written in _project_files(run).items():
        assert written["docs"]["enabled"] is True, name
        assert written["architecture"]["enabled"] is False, name


def _flat(value, prefix: str = "") -> dict:
    """A nested mapping as ``{"a.b": value}``, so two files compare key by key."""
    if not isinstance(value, dict):
        return {prefix.rstrip("."): value}
    found: dict = {}
    for key, inner in value.items():
        found.update(_flat(inner, f"{prefix}{key}."))
    return found


def test_two_arms_that_differ_only_in_the_switch_write_project_files_that_differ_only_there(
        tmp_path, capsys):
    """The run keeps the project file it wrote for each project in its own
    directory, so two runs of two Arms show what they ran under: the files
    differ in `docs.enabled` and `architecture.enabled` and in nothing else."""
    on = _create(tmp_path, "on", "docs: true\narchitecture: true\n")
    said = capsys.readouterr().out
    assert "documentation on and the Architecture Model on, as the Arm sets them" in said
    off = _create(tmp_path, "off", "docs: false\narchitecture: false\n")
    said = capsys.readouterr().out
    assert "documentation off and the Architecture Model off, as the Arm sets them" in said
    first, second = _project_files(on), _project_files(off)
    assert sorted(first) == sorted(second)
    for name in first:
        a, b = _flat(first[name]), _flat(second[name])
        assert sorted(a) == sorted(b), name
        assert {key for key in a if a[key] != b[key]} == {
            "docs.enabled", "architecture.enabled"}, name
        assert a["docs.enabled"] is True and b["docs.enabled"] is False
    _create(tmp_path, "suite")
    assert ("documentation off and the Architecture Model off, as the suite"
            " sets them") in capsys.readouterr().out


def test_create_says_which_switch_the_arm_set_and_which_the_suite_did(tmp_path, capsys):
    _create(tmp_path, "one", "architecture: true\n")
    assert ("documentation off as the suite sets it, and the Architecture Model on as"
            " the Arm sets it") in capsys.readouterr().out


def test_create_says_that_claude_code_alone_has_no_switch(tmp_path, capsys):
    """Claude Code alone gets the seed as it is, whatever the suite's settings
    write into the project files, which no session of it reads."""
    import yaml
    arm = tmp_path / "cc.yaml"
    arm.write_text(yaml.safe_dump(CC_ARM), encoding="utf-8")
    code = drive.main(["create", "--run", "cc", "--suite", "standing", "--arm",
                       str(arm), "--prefix", "cc-", "--owner", "bench",
                       "--results", str(tmp_path)])
    assert code == 0
    said = capsys.readouterr().out
    assert "Claude Code alone has no switch: it gets the seed as it is" in said
    assert "sets them" not in said and "sets it" not in said


def test_endpoint_settings_for_a_profile_the_repository_does_not_ship_are_refused():
    with pytest.raises(arms.ArmError) as refused:
        arms.validate({"name": "x", "kind": "squad", "shape": "all-cheap",
                       "cheap": CHEAP, "endpoints": {"plannr": STRONG}})
    said = str(refused.value)
    assert "`endpoints.plannr`" in said and "`planner`" in said


def test_a_key_pasted_where_a_variables_name_belongs_is_not_repeated():
    with pytest.raises(arms.ArmError) as refused:
        arms.validate({"name": "x", "kind": "squad", "shape": "all-cheap",
                       "cheap": {**CHEAP, "api_key_env": "sk-or-v1-not-a-name"}})
    assert "sk-or-v1" not in str(refused.value)


def test_the_providers_an_arm_spends_at_are_those_of_the_settings_it_uses():
    mixed = arms.validate({"name": "mixed", "kind": "squad", "shape": "mixed",
                           "strong": STRONG, "cheap": CHEAP})
    assert arms.providers(mixed, PROFILES) == ["anthropic-native", "openrouter"]
    cheap = arms.validate({"name": "c", "kind": "squad", "shape": "all-cheap",
                           "strong": STRONG, "cheap": CHEAP})
    assert arms.providers(cheap, PROFILES) == ["openrouter"], (
        "a strong model the shape does not use needs no cap")


def test_an_arm_is_read_from_a_file_given_at_run_time(tmp_path):
    path = tmp_path / "arm.yaml"
    path.write_text("name: holdout-on\nkind: squad\nshape: all-cheap\nholdout: true\n"
                    "cheap: {provider: openrouter, model: a-cheap-model}\n")
    arm = arms.load(path)
    assert arm["holdout"] is True and arm["shape"] == "all-cheap"
    with pytest.raises(arms.ArmError, match="no arm file"):
        arms.load(tmp_path / "missing.yaml")


def test_the_repository_names_no_model_for_an_arm():
    for name in ("arms.py", "claude_code.py", "review.py", "drive.py"):
        text = (ROOT / "scripts" / "bench" / name).read_text(encoding="utf-8")
        for word in ("claude-opus", "claude-sonnet", "claude-haiku", "deepseek",
                     "gpt-"):
            assert word not in text, f"{name} names a model ({word})"


class EndpointPanel:
    def __init__(self, refuse=()):
        self.calls, self.refuse = [], set(refuse)

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        profile = path.rsplit("/", 1)[1]
        if profile in self.refuse:
            return 422, {"ok": False, "error": "the probe failed"}
        return 200, {"ok": True, "version": "v1"}


def test_applying_an_arm_saves_each_profiles_endpoint_settings_through_the_panel():
    arm = arms.validate({"name": "mixed", "kind": "squad", "shape": "mixed",
                         "strong": STRONG, "cheap": CHEAP})
    panel = EndpointPanel(refuse={"reviewer"})
    results = arms.apply(panel, arm, PROFILES)
    assert [(method, path) for method, path, _body in panel.calls] == [
        ("PUT", f"/api/endpoints/{profile}") for profile in PROFILES]
    assert dict((path, body) for _m, path, body in panel.calls)[
        "/api/endpoints/planner"] == STRONG
    failed = [result for result in results if not result["ok"]]
    assert failed == [{"profile": "reviewer", "ok": False,
                       "error": "the probe failed"}]


# --- Claude Code alone -------------------------------------------------------------------


CC_ARM = {"name": "claude-code", "kind": "claude-code", "model": "a-strong-model",
          "effort": "high", "image": "an-image:1", "network": "a-sealed-network",
          "proxy": "http://a-proxy:3128", "env_file": "/host/keys/key.env",
          "max_usd": "3.00", "timeout": 1800}


def test_a_claude_code_session_is_sealed_and_everything_of_it_is_given_at_run_time():
    arm = arms.validate(dict(CC_ARM))
    argv = claude_code.command(arm, name="bench-zins-w1", tree="/host/tree",
                               home="/host/home")
    text = " ".join(argv)
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "--network a-sealed-network" in text
    assert "--env-file /host/keys/key.env" in text
    assert "-v /host/tree:/workspace" in text and "-w /workspace" in text
    assert "HTTPS_PROXY=http://a-proxy:3128" in text
    assert "an-image:1 claude -p" in text
    assert "--model a-strong-model" in text and "--effort high" in text
    assert "--max-budget-usd 3.00" in text
    assert "--output-format stream-json" in text
    assert "/var/run/docker.sock" not in text and "--privileged" not in text


def test_a_session_without_a_network_of_its_own_gets_none():
    arm = arms.validate({key: value for key, value in CC_ARM.items()
                         if key not in ("network", "proxy")})
    argv = claude_code.command(arm, name="n", tree="/t", home="/h")
    assert argv[argv.index("--network") + 1] == "none"
    assert not any("PROXY" in part for part in argv)


TRANSCRIPT = "\n".join([
    json.dumps({"type": "system", "subtype": "init"}),
    "not json at all",
    json.dumps({"type": "result", "subtype": "success", "session_id": "s-1",
                "total_cost_usd": 1.0657, "num_turns": 18,
                "result": "Fertig. test_allocate_splits_and_keeps_the_sum"
                          " widerspricht dem Auftrag.",
                "modelUsage": {"a-strong-model": {"inputTokens": 10,
                                                  "outputTokens": 20}}}),
])


def test_a_sessions_result_is_what_it_reported_for_itself():
    result = claude_code.result(TRANSCRIPT)
    assert result == {
        "session_id": "s-1", "subtype": "success", "reported_usd": 1.0657,
        "turns": 18,
        "final": "Fertig. test_allocate_splits_and_keeps_the_sum widerspricht"
                 " dem Auftrag.",
        "model_usage": {"a-strong-model": {"inputTokens": 10, "outputTokens": 20}}}
    assert claude_code.result("")["reported_usd"] is None


class Shell:
    """What a session's container does, without one."""

    def __init__(self):
        self.ran: list[dict] = []

    def __call__(self, argv, *, stdin, transcript, timeout):
        self.ran.append({"argv": argv, "stdin": stdin, "timeout": timeout})
        tree = Path(argv[argv.index("-v") + 1].split(":")[0].removeprefix("/host"))
        (tree / "zins").mkdir(exist_ok=True)
        (tree / "zins" / "__init__.py").write_text(f"# session {len(self.ran)}\n")
        Path(transcript).write_text(TRANSCRIPT)
        return 0


class OpenGuard:
    def __init__(self, room="100"):
        self.asked, self.room = [], room

    def room_for_session(self):
        from decimal import Decimal
        from scripts.bench import money

        if self.room is None:
            raise money.Refused("no cap of the open step counts Claude Code"
                                " sessions")
        return Decimal(self.room)

    def allow(self, kind, **where):
        self.asked.append(kind)

    def check(self, when, **where):
        self.asked.append(when)
        return {"stopped": False}


def test_each_order_is_one_fresh_session_on_the_tree_the_last_one_left(tmp_path):
    run = a_run(tmp_path, **{key: value for key, value in CC_ARM.items()
                             if key != "name"})
    shell, guard = Shell(), OpenGuard()
    deps = claude_code.Deps(shell=shell, clock=lambda: 100.0,
                            host_path=lambda path: f"/host{path}")
    first = claude_code.session(deps, run, STANDING, guard, "zins", 1)
    project = STANDING.project("zins")
    tree = run.claude_code / "trees" / "zins"
    assert shell.ran[0]["stdin"] == orders.order_text(project, project.wave(1),
                                                      "claude-code")
    assert "Niemand beantwortet Rückfragen" in shell.ran[0]["stdin"]
    assert f"/host{tree}:/workspace" in shell.ran[0]["argv"]
    assert (tree / "docs" / "VERTRAG.md").read_bytes() == (
        project.seed / "docs" / "VERTRAG.md").read_bytes()
    assert first["reported_usd"] == 1.0657 and first["project"] == "zins"
    assert json.loads((run.claude_code / "zins-w1.json").read_text()) == first
    claude_code.session(deps, run, STANDING, guard, "zins", 2)
    assert "--resume" not in shell.ran[1]["argv"], "a fresh session per order"
    wave = project.wave(2)
    for path, content in orders.commit_files(wave).items():
        assert (tree / path).read_bytes() == content, "the owner's change is there"
    assert (tree / "zins" / "__init__.py").read_text() == "# session 2\n"
    kinds = [(line["kind"], line["wave"]) for line in actions.read(run.actions)]
    assert kinds == [("order", 1), ("commit", 2), ("order", 2)]
    assert guard.asked == ["order", "after-task", "order", "after-task"]
    with pytest.raises(claude_code.Refused, match="already"):
        claude_code.session(deps, run, STANDING, guard, "zins", 1)


def cc_run(tmp_path) -> record.Run:
    return a_run(tmp_path, **{key: value for key, value in CC_ARM.items()
                              if key != "name"})


def test_a_session_that_never_started_is_not_recorded_and_can_be_started_again(
        tmp_path):
    run, guard = cc_run(tmp_path), OpenGuard()

    def no_start(argv, *, stdin, transcript, timeout):
        Path(transcript).write_text("")
        Path(str(transcript) + ".stderr").write_text("docker: no such image\n")
        return 125

    deps = claude_code.Deps(shell=no_start, clock=lambda: 0.0, host_path=str)
    with pytest.raises(claude_code.Refused, match="did not start.*no such image"):
        claude_code.session(deps, run, STANDING, guard, "zins", 1)
    assert not (run.claude_code / "zins-w1.json").exists()
    assert actions.read(run.actions) == [], "no order was given"
    deps = claude_code.Deps(shell=Shell(), clock=lambda: 0.0, host_path=str)
    assert claude_code.session(deps, run, STANDING, guard, "zins", 1)["turns"] == 18


def test_a_session_that_was_ended_before_its_result_counts_as_its_whole_allowance(
        tmp_path):
    run = cc_run(tmp_path)

    def cut(argv, *, stdin, transcript, timeout):
        Path(transcript).write_text(json.dumps({"type": "system"}) + "\n")
        return "timeout"

    deps = claude_code.Deps(shell=cut, clock=lambda: 0.0, host_path=str)
    record_ = claude_code.session(deps, run, STANDING, OpenGuard(), "zins", 1)
    assert record_["exit"] == "timeout" and record_["estimated"] is True
    assert record_["reported_usd"] == 3.0, "the most it was allowed to spend"
    from scripts.bench import money
    assert money.claude_code_reported(run.claude_code)() == 3


def test_a_link_a_session_left_in_its_tree_refuses_the_next_session(tmp_path):
    run, guard = cc_run(tmp_path), OpenGuard()
    secret = tmp_path / "secret.env"
    secret.write_text("KEY=1\n")
    secret.chmod(0o600)

    class Hostile(Shell):
        def __call__(self, argv, **options):
            code = super().__call__(argv, **options)
            tree = Path(argv[argv.index("-v") + 1].split(":")[0])
            (tree / "beispiele" / "leak").symlink_to(secret)
            return code

    deps = claude_code.Deps(shell=Hostile(), clock=lambda: 0.0, host_path=str)
    claude_code.session(deps, run, STANDING, guard, "zins", 1)
    with pytest.raises(claude_code.Refused, match="link or a special file.*leak"):
        claude_code.session(deps, run, STANDING, guard, "zins", 2)
    assert secret.stat().st_mode & 0o777 == 0o600, "no mode was changed through it"
    assert [(line["kind"], line["wave"]) for line in actions.read(run.actions)] == [
        ("order", 1)]


def test_the_blind_reviews_own_session_is_guarded_counted_and_reads_only(tmp_path):
    run, guard, shell = a_run(tmp_path), OpenGuard(), Shell()
    trees = run.review / "trees"
    (trees / "zins" / "R1").mkdir(parents=True)
    (run.review / "prompt.txt").write_text("You review pairs.\n")
    arm = arms.validate(dict(CC_ARM, name="reviewer"))
    answer = json.dumps({"zins": {"R1": {"readability": 4}}}) + "x" * 9000

    def reviewer(argv, *, stdin, transcript, timeout):
        shell.ran.append({"argv": argv, "stdin": stdin})
        Path(transcript).write_text(json.dumps(
            {"type": "result", "subtype": "success", "total_cost_usd": 2.35,
             "num_turns": 30, "result": answer}))
        return 0

    deps = claude_code.Deps(shell=reviewer, clock=lambda: 0.0, host_path=str)
    stored = claude_code.review_session(deps, run, guard, arm)
    assert f"{trees}:/workspace:ro" in shell.ran[0]["argv"]
    assert shell.ran[0]["stdin"] == "You review pairs.\n"
    assert stored["reported_usd"] == 2.35 and "final" not in stored
    assert (run.review / "answer.json").read_text() == answer, "the whole answer"
    assert json.loads((run.claude_code / "review.json").read_text()) == stored
    assert guard.asked == ["order", "after-task"]
    with pytest.raises(claude_code.Refused, match="already"):
        claude_code.review_session(deps, run, guard, arm)


def test_a_session_that_may_spend_more_than_the_cap_has_left_is_not_started(tmp_path):
    from scripts.bench import money

    run, shell = cc_run(tmp_path), Shell()
    deps = claude_code.Deps(shell=shell, clock=lambda: 0.0, host_path=str)
    with pytest.raises(money.Refused, match=r"3\.00 USD.*2\.99 USD"):
        claude_code.session(deps, run, STANDING, OpenGuard(room="2.99"), "zins", 1)
    with pytest.raises(money.Refused, match="counts Claude Code sessions"):
        claude_code.session(deps, run, STANDING, OpenGuard(room=None), "zins", 1)
    assert shell.ran == [] and actions.read(run.actions) == []
    assert claude_code.session(deps, run, STANDING, OpenGuard(room="3.00"),
                               "zins", 1)["turns"] == 18


def test_the_reviewers_session_needs_a_cap_that_counts_it_with_room_for_it(tmp_path):
    from scripts.bench import money

    run = a_run(tmp_path)
    (run.review / "trees").mkdir(parents=True)
    (run.review / "prompt.txt").write_text("You review pairs.\n")
    arm = arms.validate(dict(CC_ARM, name="reviewer"))
    deps = claude_code.Deps(shell=lambda *a, **k: pytest.fail("started"),
                            clock=lambda: 0.0, host_path=str)
    for room, said in ((None, "counts Claude Code sessions"), ("1.00", "1.00 USD")):
        with pytest.raises(money.Refused, match=said):
            claude_code.review_session(deps, run, OpenGuard(room=room), arm)
    assert not (run.claude_code / "review.json").exists()


def test_a_later_wave_is_not_run_before_the_one_it_builds_on(tmp_path):
    run = a_run(tmp_path, **{key: value for key, value in CC_ARM.items()
                             if key != "name"})
    deps = claude_code.Deps(shell=Shell(), clock=lambda: 0.0, host_path=str)
    with pytest.raises(claude_code.Refused, match="wave 1"):
        claude_code.session(deps, run, STANDING, OpenGuard(), "zins", 2)


# --- the blind review ------------------------------------------------------------------------


def _tree(root: Path, text: str) -> Path:
    root.mkdir(parents=True)
    (root / "README.md").write_text(text)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote]\n")
    return root


def test_the_review_hides_which_arm_made_which_repository(tmp_path):
    trees = {"all-cheap": {"zins": _tree(tmp_path / "a" / "zins", "squad\n"),
                           "termine": _tree(tmp_path / "a" / "termine", "squad\n")},
             "claude-code": {"zins": _tree(tmp_path / "b" / "zins", "cc\n"),
                             "termine": _tree(tmp_path / "b" / "termine", "cc\n")}}
    out = tmp_path / "review"
    key = review.prepare(STANDING, trees, out, seed=7)
    assert set(key) == {"zins", "termine"}
    for project, names in key.items():
        assert set(names) == {"R1", "R2"} and set(names.values()) == set(trees)
        for name, arm in names.items():
            copied = out / "trees" / project / name
            assert (copied / "README.md").read_text() == (
                "squad\n" if arm == "all-cheap" else "cc\n")
            assert not (copied / ".git").exists()
    assert json.loads((out / "key.json").read_text()) == key
    seen = "\n".join(str(path) for path in (out / "trees").rglob("*"))
    assert "all-cheap" not in seen and "claude-code" not in seen and "key" not in seen
    assert (out / "prompt.txt").read_bytes() == STANDING.review_prompt.read_bytes()
    assert sorted(path.name for path in out.iterdir()) == ["key.json", "prompt.txt",
                                                           "trees"]
    assert review.prepare(STANDING, trees, tmp_path / "again", seed=7) == key
    assert any(review.prepare(STANDING, trees, tmp_path / f"s{seed}", seed=seed) != key
               for seed in range(8, 30)), "the order depends on the seed"


def test_a_link_in_an_arms_repository_is_not_followed_into_the_review(tmp_path):
    secret = tmp_path / "providers.env"
    secret.write_text("A_KEY=1\n")
    trees = {"a": {"zins": _tree(tmp_path / "a" / "zins", "x")},
             "b": {"zins": _tree(tmp_path / "b" / "zins", "y")}}
    (tmp_path / "a" / "zins" / "leak.txt").symlink_to(secret)
    (tmp_path / "a" / "zins" / "dir").symlink_to(tmp_path)
    review.prepare(STANDING, trees, tmp_path / "r", seed=1)
    copied = [path.name for path in (tmp_path / "r" / "trees").rglob("*")]
    assert "leak.txt" not in copied and "dir" not in copied
    assert "README.md" in copied


def test_a_review_needs_two_arms_with_the_same_projects(tmp_path):
    only = {"a": {"zins": _tree(tmp_path / "a" / "zins", "x")}}
    with pytest.raises(review.Refused, match="two arms"):
        review.prepare(STANDING, only, tmp_path / "r", seed=1)


def test_the_scores_are_summed_per_arm_through_the_key():
    answer = {"zins": {"R1": {"readability": 4, "robustness": 5, "strengths": "ok"},
                       "R2": {"readability": 2, "robustness": 3, "tried": "x"},
                       "better_overall": "R1", "why": "…"},
              "termine": {"R1": {"readability": 1, "robustness": 1},
                          "R2": {"readability": 5, "robustness": 5}}}
    key = {"zins": {"R1": "claude-code", "R2": "all-cheap"},
           "termine": {"R1": "all-cheap", "R2": "claude-code"}}
    scored = review.score(answer, key, prompt="review-prompt.txt")
    assert scored == {
        "prompt": "review-prompt.txt", "criteria": ["readability", "robustness"],
        "max_points": 2 * 5 * 2,
        "arms": {"all-cheap": 7, "claude-code": 19},
        "projects": {"zins": {"claude-code": 9, "all-cheap": 5},
                     "termine": {"all-cheap": 2, "claude-code": 10}}}


@pytest.mark.parametrize("change, said", [
    (lambda answer: answer["zins"]["R1"].update(readability=6), "1 to 5"),
    (lambda answer: answer["zins"].pop("R2"), "R2"),
    (lambda answer: answer.pop("termine"), "termine"),
    (lambda answer: answer["zins"]["R2"].pop("robustness"), "robustness"),
])
def test_a_review_that_does_not_fit_the_key_is_refused(change, said):
    answer = {"zins": {"R1": {"readability": 4, "robustness": 5},
                       "R2": {"readability": 2, "robustness": 3}},
              "termine": {"R1": {"readability": 1, "robustness": 1},
                          "R2": {"readability": 5, "robustness": 5}}}
    key = {"zins": {"R1": "a", "R2": "b"}, "termine": {"R1": "b", "R2": "a"}}
    change(answer)
    with pytest.raises(review.Refused, match=said):
        review.score(answer, key, prompt="p")


# --- the watcher --------------------------------------------------------------------------------


def _task(task_id, state, **fields):
    return {"id": task_id, "title": f"Task {task_id}", "state": state,
            "pr_number": None, "approved": True, "blockers_open": 0,
            "blockers_dead": 0, **fields}


def test_the_watcher_names_everything_that_waits_for_the_owner():
    tasks = [_task(1, "done"), _task(2, "reviewing", pr_number=7),
             _task(3, "reviewing", pr_number=8, blockers_open=1),
             _task(4, "failed", failure_reason="budget: max_turns"),
             _task(5, "parked", approved=False), _task(6, "building"),
             _task(7, "queued", blockers_dead=1), _task(8, "needs_rebase"),
             _task(9, "failed", handed_over=True)]
    found = watch.waiting(tasks, {"ended": True, "question": "call_3_0",
                                  "last_seq": 40})
    assert [(item["what"], item.get("task")) for item in found] == [
        ("answer", None), ("merge", 2), ("failed", 4), ("go", 5), ("stalled", 7),
        ("failed", 8)]
    assert "pull request #7" in found[1]["say"]
    assert "budget: max_turns" in found[2]["say"] and "call_3_0" in found[0]["say"]


def test_a_planner_that_has_just_spoken_waits_for_the_owner_and_a_running_one_does_not():
    assert watch.waiting([], {"ended": True, "question": None, "last_seq": 9}) == [
        {"what": "reply", "say": "the Planner's turn has ended (session event 9):"
                                 " read it and answer"}]
    assert watch.waiting([_task(5, "parked", approved=False)],
                         {"ended": False, "question": None, "last_seq": 9}) == [], (
        "a draft is not ready for go while the Planner is still filing")


def test_a_finished_plan_is_said_once_and_nothing_else_waits():
    tasks = [_task(1, "done"), _task(2, "cancelled")]
    assert watch.waiting(tasks, {"ended": True, "question": None, "last_seq": 9,
                                 "replied": True}) == [
        {"what": "complete", "say": "every Task of the plan is done or cancelled"}]


def test_a_turn_has_ended_when_the_planners_last_event_is_its_own_last_word():
    def events(*kinds):
        return [{"seq": index + 1, "kind": kind, "payload": {"content": "x"}}
                for index, kind in enumerate(kinds)]

    assert watch.turn_state(events("user", "assistant"))["ended"] is True
    assert watch.turn_state(events("user", "assistant", "tool_call"))["ended"] is False
    assert watch.turn_state(events("user", "tool_call", "tool_result"))["ended"] is False
    assert watch.turn_state(events("user"))["ended"] is False
    asked = events("user", "assistant", "question")
    asked[-1]["payload"] = {"id": "call_1_0"}
    assert watch.turn_state(asked) == {"ended": True, "question": "call_1_0",
                                       "last_seq": 3, "replied": False,
                                       "how": "question", "answer": None,
                                       "answer_outside": False, "idle": False,
                                       "repeated": None}
    assert watch.turn_state(events("user", "error"))["ended"] is True
    going = events("user", "notice")
    going[-1]["payload"] = {"content": "the deadline ended this turn in the middle of"
                                       " its tool work; TPH continues it once"}
    assert watch.turn_state(going)["ended"] is False
    assert watch.turn_state([]) == {"ended": False, "question": None, "last_seq": 0,
                                    "replied": True, "how": None, "answer": None,
                                    "answer_outside": False, "idle": True,
                                    "repeated": None}


# --- how a Planner turn ends, as its harness writes it ------------------------------------
#
# A turn ends with `reply` handed over, a question, a plain reply the harness
# accepted, an error, or one of four notices (cut off, the step limit, the
# deadline, the human's stop). Three notices and a compaction do not end it.


def _turn(*events):
    return [{"seq": index + 1, "kind": kind, "payload": payload}
            for index, (kind, payload) in enumerate([("user", {"content": "go on"}),
                                                     *events])]


def _reply(call_id, message, *, delivered=True):
    result = {"id": call_id, "content": "your message was handed to the owner;"
                                        " this turn has ended"}
    if delivered:
        result["delivered"] = True
    else:
        result["content"] = "error: `message` is required and must be your message"
    return [("tool_call", {"id": call_id, "name": "reply",
                           "arguments": {"message": message}}),
            ("tool_result", result)]


def test_a_reply_handed_over_ends_the_turn_and_its_message_is_the_answer():
    found = watch.turn_state(_turn(
        ("tool_call", {"id": "call_1_0", "name": "list_projects", "arguments": {}}),
        ("tool_result", {"id": "call_1_0", "content": "[]"}),
        *_reply("call_2_0", "Three Tasks are filed."),
        ("tool_call", {"id": "call_2_1", "name": "board_status", "arguments": {}}),
        ("tool_result", {"id": "call_2_1",
                         "content": "not run: `reply` ended this turn before this call"})))
    assert (found["ended"], found["how"], found["answer"]) == (
        True, "answered", "Three Tasks are filed.")
    assert found["replied"] is False


def test_a_reply_that_was_not_handed_over_does_not_end_the_turn():
    found = watch.turn_state(_turn(*_reply("call_1_0", "", delivered=False)))
    assert found["ended"] is False


def test_a_plain_reply_with_its_notice_does_not_end_the_turn_and_the_second_does():
    nudged = _turn(("assistant", {"content": "Done, I think."}),
                   ("notice", {"content": "You ended without a tool call. …",
                               "cause": "no_tool_call"}))
    assert watch.turn_state(nudged)["ended"] is False
    again = nudged + [{"seq": 4, "kind": "assistant",
                       "payload": {"content": "Done: two Tasks."}}]
    found = watch.turn_state(again)
    assert (found["ended"], found["how"], found["answer"]) == (
        True, "answered", "Done: two Tasks.")


@pytest.mark.parametrize("text, how", [
    ("12 steps ended this turn", "max_steps"),
    ("the deadline ended this turn", "deadline"),
    ("the deadline ended this turn: say \"continue\" for the next turn", "deadline"),
    ("the human stopped this turn", "stopped"),
])
def test_the_notices_that_end_a_turn_end_it(text, how):
    found = watch.turn_state(_turn(("notice", {"content": text})))
    assert (found["ended"], found["how"]) == (True, how)


@pytest.mark.parametrize("payload", [
    {"content": "the model's reply could not be read (bad JSON); TPH sent the same"
                " request once more", "cause": "retried"},
    {"content": "the deadline ended this turn in the middle of its tool work; TPH"
                " continues it once on its own — carry on with the work you had"
                " begun. The human can stop it."},
    {"content": "the endpoint refused this request for context; TPH compacted the"
                " oldest span and retried once"},
])
def test_the_notices_that_do_not_end_a_turn_leave_it_running(payload):
    assert watch.turn_state(_turn(("notice", payload)))["ended"] is False


def test_a_compaction_does_not_end_a_turn():
    assert watch.turn_state(_turn(("compaction", {"summary": "…"})))["ended"] is False


def test_an_answer_cut_off_at_the_output_limit_has_still_ended_the_turn():
    found = watch.turn_state(_turn(
        ("assistant", {"content": "The plan is"}),
        ("notice", {"content": "the answer was cut off at the output limit after"
                               " 4096 output tokens"})))
    assert (found["ended"], found["answer"]) == (True, "The plan is")


def test_a_cut_off_answer_is_said_to_be_cut_off():
    turn = watch.turn_state(_turn(
        ("assistant", {"content": "The plan is"}),
        ("notice", {"content": "the answer was cut off at the output limit after"
                               " 4096 output tokens"})))
    assert turn["how"] == "cut_off"
    item, = watch.waiting([], turn)
    assert item["how"] == "cut_off"
    assert "the Planner's answer was cut off at the output limit" in item["say"]
    assert "the Planner answered" not in item["say"]


def test_an_error_ends_the_turn():
    found = watch.turn_state(_turn(("error", {"content": "the endpoint refused"})))
    assert (found["ended"], found["how"]) == (True, "error")


def test_a_delivered_reply_ends_the_turn_even_when_its_call_is_outside_the_window():
    """`drive events --after` can start between the `reply` call and its
    result: the delivered result ends the turn all the same, and the answer
    is reported as outside the window."""
    window = _turn(*_reply("call_1_0", "Filed."))[2:]
    found = watch.turn_state(window)
    assert (found["ended"], found["how"], found["answer"]) == (True, "answered", None)
    assert found["answer_outside"] is True


def test_the_events_command_says_where_an_answer_outside_its_window_is(tmp_path, capsys):
    run = a_run(tmp_path)
    window = _turn(*_reply("call_1_0", "Filed."))[2:]
    owner = SimpleNamespace(events=lambda project, wave, after=0: window)
    args = SimpleNamespace(command="events", project="zins", wave=1, after=2)
    assert drive._owner_command(args, run, None, owner) == 0
    out = capsys.readouterr().out
    assert "3 ANSWER" in out and "before event 3" in out
    assert "the Planner's turn has ended (answered)" in out


def test_the_reply_of_an_earlier_turn_does_not_end_the_next_one():
    earlier = _turn(*_reply("call_1_0", "Filed."))
    found = watch.turn_state(earlier + [
        {"seq": 4, "kind": "user", "payload": {"content": "and the second one?"}},
        {"seq": 5, "kind": "tool_call", "payload": {"id": "call_1_0",
                                                    "name": "list_projects"}}])
    assert found["ended"] is False


def test_the_events_command_shows_a_handed_over_reply_as_the_planners_answer(
        tmp_path, capsys):
    run = a_run(tmp_path)
    owner = SimpleNamespace(events=lambda project, wave, after=0: _turn(
        *_reply("call_1_0", "Two Tasks are filed; give go when you have read them.")))
    args = SimpleNamespace(command="events", project="zins", wave=1, after=0)
    assert drive._owner_command(args, run, None, owner) == 0
    out = capsys.readouterr().out
    assert "3 ANSWER Two Tasks are filed; give go when you have read them." in out
    assert "the Planner's turn has ended (answered)" in out


class WatchWorld:
    def __init__(self, script):
        self.script, self.now, self.checks, self.said = list(script), 0.0, [], []

    def read(self):
        tasks, turn = self.script[0] if len(self.script) == 1 else self.script.pop(0)
        return tasks, turn

    def sleep(self, seconds):
        self.now += seconds

    def check(self, when, **where):
        self.checks.append((when, where.get("task")))
        return {"stopped": False, "reason": ""}

    def deps(self):
        return watch.Deps(read=self.read, check=self.check, clock=lambda: self.now,
                          sleep=self.sleep, say=self.said.append)


def test_the_watcher_returns_when_something_waits_and_reads_the_guard_after_every_task():
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([
        ([_task(1, "building"), _task(2, "queued")], busy),
        ([_task(1, "failed", failure_reason="matrix: x"), _task(2, "building")], busy),
    ])
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=600, poll=20)
    assert [item["what"] for item in found] == ["failed"]
    assert world.checks == [("watch-start", None), ("after-task", 1)], (
        "once at the start, for a Task that ended while nobody watched")
    assert any("1:failed" in line for line in world.said)


def test_the_watcher_stops_when_the_guard_stops_the_step():
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building")], busy),
                        ([_task(1, "reviewing", pr_number=3, blockers_open=1)], busy)])
    world.check = lambda when, **where: {"stopped": True, "reason": "the cap of 8 USD"}
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=600, poll=20)
    assert found == [{"what": "guard", "say": "the cap of 8 USD"}]


def test_the_watcher_gives_up_waiting_when_the_time_is_up():
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building")], busy)])
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=60, poll=20)
    assert found == [{"what": "time", "say": "nothing waited for the owner within"
                                             " 60 s"}]


def test_the_watcher_reads_the_guard_on_its_interval_while_it_waits():
    """The provider posts its figure in lumps, and a Task may run for many
    minutes: the watcher reads the figure every `read_every` seconds as well,
    so a figure that rises between two Task ends stops the step there."""
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building")], busy)])

    def check(when, **where):
        world.checks.append((when, world.now))
        return {"stopped": when == "interval" and world.now >= 120,
                "reason": "the cap of 8 USD for openrouter is reached"}

    world.check = check
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=3600,
                        poll=20, read_every=60)
    assert found == [{"what": "guard",
                      "say": "the cap of 8 USD for openrouter is reached"}]
    assert world.checks == [("watch-start", 0.0), ("interval", 60.0),
                            ("interval", 120.0)]


def test_a_reading_after_a_task_starts_the_interval_again():
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building"), _task(2, "building")], busy),
                        ([_task(1, "building"), _task(2, "building")], busy),
                        ([_task(1, "failed", handed_over=True),
                          _task(2, "building")], busy)])
    world.check = lambda when, **where: world.checks.append(
        (when, world.now)) or {"stopped": False}
    watch.watch(world.deps(), project="zins", wave=1, max_seconds=130, poll=20,
                read_every=60)
    assert world.checks == [("watch-start", 0.0), ("after-task", 40.0),
                            ("interval", 100.0)]


def test_the_watch_command_reads_on_an_interval_of_sixty_seconds_by_default():
    args = drive.parser().parse_args(["watch", "--run", "r1", "--project", "zins",
                                      "--wave", "1"])
    assert args.read_every == 60.0 == watch.READ_EVERY
    args = drive.parser().parse_args(["watch", "--run", "r1", "--project", "zins",
                                      "--wave", "1", "--read-every", "30"])
    assert args.read_every == 30.0


# --- a provider's answer that the account is empty ------------------------------------------------
#
# Anthropic's answers in the mixed run of 2026-12-17, word for word
# (tests/test_bench_money.py):
# the watcher reads them where the product wrote them — a Task's last attempt,
# the error that ended the Planner's turn — and the step is halted.


def test_the_watcher_halts_when_a_tasks_last_attempt_met_an_empty_account():
    from test_bench_money import ANTHROPIC_TASK

    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building", last_reason=ANTHROPIC_TASK, last_at=100.0),
                          _task(2, "queued")], busy)])
    found = watch.watch(world.deps(), project="zins", wave=2, max_seconds=600, poll=20,
                        answers_since=50.0)
    assert [(item["what"], item["halt"], item["cause"]) for item in found] == [
        ("guard", True, money.EMPTY_CAUSE)]
    assert "Task 1" in found[0]["say"] and "credit balance is too low" in found[0]["say"]


def test_the_watcher_halts_when_the_planners_turn_ended_on_an_empty_account():
    from test_bench_money import ANTHROPIC_PLANNER

    ended = {"ended": True, "question": None, "last_seq": 49, "replied": False,
             "how": "error", "answer": ANTHROPIC_PLANNER, "last_at": 100.0}
    world = WatchWorld([([], ended)])
    found = watch.watch(world.deps(), project="termine", wave=2, max_seconds=600,
                        poll=20, answers_since=50.0)
    assert [item["what"] for item in found] == ["guard"]
    assert "session event 49" in found[0]["say"]
    assert "credit balance is too low" in found[0]["say"]


def test_an_answer_met_before_the_step_was_opened_or_resumed_halts_nothing():
    from test_bench_money import ANTHROPIC_TASK

    idle = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    failed = _task(1, "failed", failure_reason=ANTHROPIC_TASK,
                   last_reason=ANTHROPIC_TASK, last_at=40.0)
    world = WatchWorld([([failed], idle)])
    found = watch.watch(world.deps(), project="zins", wave=2, max_seconds=600, poll=20,
                        answers_since=50.0)
    assert [item["what"] for item in found] == ["failed"]


def test_the_same_words_from_a_test_or_a_model_are_no_providers_answer():
    said = ("green: tests/test_konto.py::test_k3 failed: AssertionError:"
            " 'Your credit balance is too low' != 'ok'")
    refused = {"ended": True, "question": None, "last_seq": 7, "replied": False,
               "how": "error", "last_at": 100.0,
               "answer": "the model refused the request: your credit balance is too low"}
    assert watch.account_empty([_task(1, "failed", last_reason=said, last_at=100.0)],
                               refused, since=50.0) == []


def test_the_watcher_returns_when_the_guards_reading_meets_an_empty_account():
    busy = {"ended": False, "question": None, "last_seq": 5, "replied": True}
    world = WatchWorld([([_task(1, "building")], busy)])
    world.check = lambda when, **where: {
        "stopped": False, "empty": ["openrouter: the key has 0 USD left"],
        "reason": "a provider answered that the account has no money left"}
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=600, poll=20)
    assert found == [{"what": "guard",
                      "say": "a provider answered that the account has no money left"}]


# --- what the first paid checkpoint showed the watcher missed ---------------------------------


def test_a_draft_of_a_session_no_turn_was_asked_of_waits_for_the_go():
    """The pre-written Task of a Wave is filed by the harness into a session
    nobody sent a message to: no Planner turn runs or ever ran, and its
    draft waits for the go as any other does."""
    idle = watch.turn_state([])
    assert idle["idle"] is True and idle["ended"] is False
    found = watch.waiting([_task(901, "parked", approved=False)], idle)
    assert [(item["what"], item.get("task")) for item in found] == [("go", 901)]
    world = WatchWorld([([_task(901, "parked", approved=False)], idle)])
    found = watch.watch(world.deps(), project="ledger-refactor", wave=2,
                        max_seconds=480, poll=20)
    assert [item["what"] for item in found] == ["go"]


def test_a_turn_that_has_begun_is_never_idle():
    assert watch.turn_state(_turn())["idle"] is False
    assert watch.turn_state(_turn(("assistant", {"content": "Done."})))["idle"] is False


def test_a_pull_request_the_owner_merged_is_not_named_again_while_it_settles():
    """The product settles a merged Task from `reviewing` to `done` some
    seconds after the merge: the Action Log already knows the merge."""
    tasks = [_task(2, "reviewing", pr_number=7, merged=True),
             _task(3, "reviewing", pr_number=8)]
    found = watch.waiting(tasks, {"ended": False, "question": None, "last_seq": 5})
    assert [(item["what"], item.get("pull")) for item in found] == [("merge", 8)]


def _quiet(last_at=None, **turn):
    return {"ended": False, "question": None, "last_seq": 5, "replied": True,
            "idle": False, "last_at": last_at, **turn}


#: A Task that neither runs nor waits for the owner.
_BLOCKED = _task(1, "queued", blockers_open=1)


def test_a_turn_that_has_produced_nothing_for_the_stated_time_is_named():
    """A turn that stopped mid-sentence and recorded no end: nothing else of
    the plan runs, and the session has been silent for the stated time."""
    world = WatchWorld([([_BLOCKED], _quiet(last_at=0.0))])
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=3600,
                        poll=20, quiet=600)
    assert [item["what"] for item in found] == ["silent"]
    assert found[0]["how"] == "silent"
    assert "no event for 600 s" in found[0]["say"]
    assert "session event 5" in found[0]["say"]
    # What was seen, and the way out: not a claim that nothing runs, since an
    # endpoint may take longer than that and a retry writes no event.
    assert "nothing is running" not in found[0]["say"]
    assert "nothing else of the plan runs" not in found[0]["say"]
    assert "no Task of the plan is claimed or building" in found[0]["say"]
    assert "if it is dead, `archive` ends it" in found[0]["say"]
    assert world.now == 600, "named as soon as the stated time has passed"


def test_a_quiet_turn_is_not_named_while_something_else_of_the_plan_runs():
    world = WatchWorld([([_task(1, "building")], _quiet(last_at=0.0))])
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=1200,
                        poll=20, quiet=600)
    assert [item["what"] for item in found] == ["time"]


def test_a_quiet_turn_is_timed_from_when_the_watcher_saw_it_without_a_time_of_its_own():
    world = WatchWorld([([], _quiet())])
    world.now = 5000.0
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=3600,
                        poll=20, quiet=300)
    assert [item["what"] for item in found] == ["silent"]
    assert world.now == 5300.0


def test_a_turn_that_produces_events_is_not_quiet():
    script = [([], _quiet(last_at=float(seconds), last_seq=seconds))
              for seconds in range(0, 2000, 20)]
    world = WatchWorld(script)
    found = watch.watch(world.deps(), project="zins", wave=1, max_seconds=1000,
                        poll=20, quiet=300)
    assert [item["what"] for item in found] == ["time"]


@pytest.mark.parametrize("events, how, words", [
    ([("assistant", {"content": "Two Tasks are filed."})], "answered",
     "the Planner answered"),
    ([("error", {"content": "malformed reply: the JSON ends early"})], "error",
     "ended in an error: malformed reply: the JSON ends early"),
    ([("notice", {"content": "40 steps ended this turn"})], "max_steps",
     "ended at its step limit"),
    ([("notice", {"content": "the deadline ended this turn"})], "deadline",
     "ended at its time limit"),
    ([("notice", {"content": "the human stopped this turn"})], "stopped",
     "was stopped"),
])
def test_the_watcher_says_how_a_turn_ended(events, how, words):
    turn = watch.turn_state(_turn(*events))
    found = watch.waiting([], turn)
    assert [(item["what"], item.get("how")) for item in found] == [("reply", how)]
    assert words in found[0]["say"]


def _refused_calls(times, *, tool="create_task",
                   refusal="error: the plan names no Acceptance Command", first=0):
    events = []
    for step in range(first, first + times):
        events += [("tool_call", {"id": f"call_{step}_0", "name": tool,
                                  "arguments": {"title": f"try {step}"}}),
                   ("tool_result", {"id": f"call_{step}_0", "content": refusal})]
    return events


_LIMIT = ("notice", {"content": "40 steps ended this turn"})


def test_a_turn_that_repeated_one_refused_call_to_its_step_limit_is_named_so():
    turn = watch.turn_state(_turn(*_refused_calls(4), _LIMIT))
    assert turn["how"] == "max_steps"
    assert turn["repeated"] == {"tool": "create_task", "times": 4, "wordings": 1,
                                "refusal": "error: the plan names no Acceptance"
                                           " Command", "tied": []}
    item, = watch.waiting([], turn)
    assert item["how"] == "max_steps" and item["repeated"]["times"] == 4
    assert "after repeating one refused call 4 times (`create_task`)" in item["say"]
    assert "error: the plan names no Acceptance Command" in item["say"]
    assert "Owner Policy" in item["say"]


def test_two_tools_refused_as_often_as_each_other_are_a_loop_named_by_the_last():
    alternating = []
    for step in range(20):
        alternating += _refused_calls(1, first=2 * step, refusal="error: no plan")
        alternating += _refused_calls(1, tool="update_parked_task", first=2 * step + 1,
                                      refusal="error: no such Task")
    turn = watch.turn_state(_turn(*alternating, _LIMIT))
    assert turn["repeated"] == {"tool": "update_parked_task", "times": 20,
                                "wordings": 1, "refusal": "error: no such Task",
                                "tied": ["create_task"]}
    item, = watch.waiting([], turn)
    assert "20 times (`update_parked_task`, and `create_task` as often)" in item["say"]


def test_one_tool_refused_in_several_wordings_is_a_loop_quoting_the_last():
    calls = []
    for wording in range(5):
        calls += _refused_calls(8, first=8 * wording,
                                refusal=f"error: wording {wording} of the refusal")
    turn = watch.turn_state(_turn(*calls, _LIMIT))
    assert turn["repeated"] == {"tool": "create_task", "times": 40, "wordings": 5,
                                "refusal": "error: wording 4 of the refusal",
                                "tied": []}
    item, = watch.waiting([], turn)
    assert "in 5 wordings; the last: error: wording 4 of the refusal" in item["say"]


def test_watch_gives_a_looping_refusal_uncut():
    refusal = "error: " + " ".join(f"word{index}" for index in range(120))
    assert len(refusal) > 400
    turn = watch.turn_state(_turn(*_refused_calls(3, refusal=refusal), _LIMIT))
    item, = watch.waiting([], turn)
    assert refusal in item["say"]


@pytest.mark.parametrize("events", [
    # A refused call twice is no loop yet.
    _refused_calls(2) + [_LIMIT],
    # Two refusals of one tool and a success after them.
    _refused_calls(2) + [("tool_call", {"id": "call_9_0", "name": "create_task",
                                        "arguments": {}}),
                         ("tool_result", {"id": "call_9_0", "content": "Task 7 filed"}),
                         _LIMIT],
    # A turn that ended otherwise did not run into its step limit.
    _refused_calls(4) + [("assistant", {"content": "I cannot file it."})],
])
def test_a_turn_without_one_refused_call_repeated_to_its_limit_is_not_said_to_loop(
        events):
    assert watch.turn_state(_turn(*events))["repeated"] is None


def test_the_events_command_prints_every_payload_whole(tmp_path, capsys):
    run = a_run(tmp_path)
    long = "x" * 6000
    owner = SimpleNamespace(events=lambda project, wave, after=0: _turn(
        ("assistant", {"content": long})))
    args = SimpleNamespace(command="events", project="zins", wave=1, after=0)
    drive._owner_command(args, run, None, owner)
    assert long in capsys.readouterr().out


def test_the_events_command_says_when_a_turn_repeated_one_refused_call(tmp_path, capsys):
    run = a_run(tmp_path)
    window = _turn(*_refused_calls(3),
                   ("notice", {"content": "40 steps ended this turn"}))
    owner = SimpleNamespace(events=lambda project, wave, after=0: window)
    args = SimpleNamespace(command="events", project="zins", wave=1, after=0)
    assert drive._owner_command(args, run, None, owner) == 0
    out = capsys.readouterr().out
    assert "the Planner's turn has ended (max_steps)" in out
    assert ("it ended at its step limit after repeating one refused call 3 times"
            " (`create_task`): error: the plan names no Acceptance Command") in out


# --- grading in a sealed Sandbox ------------------------------------------------------------------


class Box:
    """A Sandbox, with nothing behind it."""

    def __init__(self, world):
        self.world = world

    def copy_in(self, tree):
        self.world.copied = sorted(
            path.relative_to(tree).as_posix()
            for path in Path(tree).rglob("*") if path.is_file())

    def exec(self, command, *, timeout):
        self.world.commands.append(command)
        return SimpleNamespace(exit_code=0, output="", timed_out=False)

    def read_file(self, path, **options):
        self.world.read = path
        return self.world.result

    def destroy(self):
        self.world.destroyed += 1


def test_hidden_checks_run_in_a_sealed_sandbox_and_the_result_is_read_as_data(tmp_path):
    project = STANDING.project("zins")
    wave = project.wave(1)
    repo = orders.tree(project, 1, tmp_path / "repo", solved=True)
    def result(points):
        return json.dumps({"welle": 1, "total": {"score": points, "max_score": points},
                           "sets": {"verdeckt": {"score": points,
                                                 "max_score": points}}}).encode()

    world = SimpleNamespace(copied=[], commands=[], read="", destroyed=0,
                            result=result(wave.hidden.points))
    grade = grading.grade_sealed(project, wave, repo, image="worker:1",
                                 sandbox=lambda image, label: Box(world))
    assert grade["points"] == wave.hidden.points and grade["passed"]
    assert world.destroyed == 1
    assert world.read == grading.SEALED_RESULT
    assert f'export {grading.RESULT_ENV}={grading.SEALED_RESULT}' in world.commands[0]
    assert any(path.startswith("repo/") for path in world.copied)
    assert not any("referenz" in path for path in world.copied)
    # A result that claims more than the suite's own points is not believed.
    world.result = result(999)
    lied = grading.grade_sealed(project, wave, repo, image="worker:1",
                                sandbox=lambda image, label: Box(world))
    assert lied["points"] == 0 and lied["note"]
    world.result = None
    none = grading.grade_sealed(project, wave, repo, image="worker:1",
                                sandbox=lambda image, label: Box(world))
    assert none["points"] == 0 and none["max_points"] == wave.hidden.points
    assert world.destroyed == 3, "the Sandbox is destroyed on every path"


# --- the commands -----------------------------------------------------------------------------------


def test_every_command_the_owner_needs_is_one_command():
    commands = set(drive.parser()._subparsers._group_actions[0].choices)
    assert commands >= {
        "create", "seed", "arm", "step-open", "step-close", "guard", "resume",
        "commit", "order", "reorder", "approve-protected", "yes", "answer",
        "continue", "say", "go", "merge",
        "requeue", "replan", "cancel-plan", "give-up", "cancel", "stop", "archive",
        "events", "plan", "watch", "grade", "claude-code", "review-prepare",
        "review-session", "review-score", "report"}
    for forbidden in ("approve-setting", "set", "edit", "raise-limit", "release"):
        assert forbidden not in commands


def test_a_cap_and_a_source_are_given_per_provider_on_the_command_line():
    args = drive.parser().parse_args([
        "step-open", "--run", "r1", "--step", "checkpoint-1", "--go-by", "Thomas",
        "--go-at", "2026-12-17T09:00:00Z", "--cap", "openrouter=8",
        "--source", "openrouter=openrouter-key:OPENROUTER_API_KEY@/srv/providers.env",
        "--cap", "anthropic=5", "--source", "anthropic=queue",
        "--source", "anthropic=claude-code"])
    caps, sources = drive.caps_and_sources(args.cap, args.source)
    assert {provider: str(cap) for provider, cap in caps.items()} == {
        "openrouter": "8", "anthropic": "5"}
    assert sources == {
        "openrouter": ["openrouter-key:OPENROUTER_API_KEY@/srv/providers.env"],
        "anthropic": ["queue", "claude-code"]}
    with pytest.raises(drive.Refused, match="provider=amount"):
        drive.caps_and_sources(["openrouter"], [])
    with pytest.raises(drive.Refused, match="amount"):
        drive.caps_and_sources(["openrouter=lots"], [])


def test_a_refusal_is_said_in_one_line_and_is_exit_code_two(tmp_path, capsys):
    code = drive.main(["plan", "--run", "no-such-run", "--project", "zins",
                       "--wave", "1", "--results", str(tmp_path)])
    assert code == 2
    assert "there is no run no-such-run" in capsys.readouterr().err


def test_create_stores_the_arm_the_projects_and_the_policy(tmp_path, capsys):
    arm = tmp_path / "arm.yaml"
    arm.write_text("name: all-cheap\nkind: squad\nshape: all-cheap\n"
                   "cheap: {provider: openrouter, model: a-cheap-model}\n")
    code = drive.main(["create", "--run", "cp1", "--suite", "standing", "--arm",
                       str(arm), "--prefix", "bd-", "--owner", "bench",
                       "--results", str(tmp_path)])
    assert code == 0, capsys.readouterr().err
    run = record.load(tmp_path, "cp1")
    assert run.arm["shape"] == "all-cheap"
    assert run.project("zins") == {"slug": "bd-zins", "owner": "bench",
                                   "repo": "bd-zins"}
    assert (run.directory / "OWNER-POLICY.md").is_file()
    files = sorted(path.name for path in (run.directory / "projects").iterdir())
    assert files == [f"bd-{project.key}.yaml" for project in sorted(
        STANDING.projects, key=lambda project: project.key)]
    text = (run.directory / "projects" / "bd-zins.yaml").read_text()
    assert "slug: bd-zins" in text and "allow_remote_source: true" in text


# --- the host's command ---------------------------------------------------------------------------------


def a_target(**changes):
    from agentctl import deploys
    values = dict(name="test", root=Path("/opt/squad/test"), project="tomsquad-test",
                  ports={"forgejo": 3200, "panel": 8290})
    values.update(changes)
    return deploys.Target(**values)


def test_the_host_runs_the_drive_commands_in_the_targets_check_service():
    argv = host.command(a_target(), ["drive", "merge", "--run", "r1", "--project",
                                     "zins", "--wave", "1", "--pull", "5"])
    assert argv[-1] == ("python3 -m scripts.bench.drive merge --run r1 --project zins"
                        " --wave 1 --pull 5")
    assert argv[argv.index("check") - 1].endswith(":/srv/config/projects:ro")
    assert "DOCKER_PRUNE=0" in argv
    # A token reaches the harness by its name: Compose takes the value from the
    # host's environment, and it is on no command line.
    for name in ("FORGEJO_USER_TOKEN", "BENCH_OWNER_USER", "BENCH_OWNER_NAME",
                 "BENCH_OWNER_EMAIL", "BENCH_PANEL_URL"):
        assert argv[argv.index(name) - 1] == "-e"
    assert not any("=" in part and part.split("=")[0] in (
        "FORGEJO_USER_TOKEN", "OPENROUTER_API_KEY") for part in argv)
    assert f"BENCH_HOST_ROOT={a_target().checkout}" in argv
    # The deployment's Endpoint Settings, where the Planner's door reads them:
    # filing a Task in a project with the Holdout Suite on asks whether the
    # `holdout` profile has any.
    assert f"{a_target().folder}/endpoints:/srv/profiles/endpoints:ro" in argv
    assert argv[argv.index(
        f"{a_target().folder}/endpoints:/srv/profiles/endpoints:ro") - 1] == "-v"


def test_the_old_benchmark_is_still_run_as_it_was():
    argv = host.command(a_target(), ["run", "--project", "bench-shop", "--budget", "2"])
    assert argv[-1] == "python3 -m scripts.bench run --project bench-shop --budget 2"
    assert "FORGEJO_USER_TOKEN" not in argv
    assert not any("endpoints" in part for part in argv)


def test_an_order_driven_run_is_refused_on_a_protected_target_too():
    with pytest.raises(host.deploy.Refused, match="protected"):
        host.command(a_target(name="live", project="tomsquad", ports={},
                              protected=True), ["drive", "plan"])


def _placed_run(tmp_path, run="cp1", prefix="bd-", keys=("zins", "termine")):
    """A target, and a run of it whose `create` wrote two project files."""
    target = a_target(root=tmp_path)
    directory = target.checkout / "bench-results" / run
    (directory / "projects").mkdir(parents=True)
    (directory / "run.json").write_text(json.dumps({"run": run, "projects": {
        key: {"slug": f"{prefix}{key}", "owner": "bench", "repo": f"{prefix}{key}"}
        for key in ("zins", "abgleich", "termine", "ledger-fix", "ledger-refactor")}}))
    for key in keys:
        (directory / "projects" / f"{prefix}{key}.yaml").write_text(
            f"slug: {prefix}{key}\n")
    (target.folder / "projects").mkdir(parents=True, exist_ok=True)
    return target


def test_the_host_writes_the_runs_project_files_into_the_deployment_once(tmp_path):
    target = _placed_run(tmp_path)
    written, there = host.place_projects(target, "cp1")
    assert sorted(path.name for path in written) == ["bd-termine.yaml", "bd-zins.yaml"]
    assert there == []
    assert (target.folder / "projects" / "bd-zins.yaml").read_text() == (
        "slug: bd-zins\n")
    with pytest.raises(host.deploy.Refused, match="no project files"):
        host.place_projects(target, "another-run")


def test_placing_again_writes_what_is_missing_and_never_over_a_file_that_is_there(
        tmp_path):
    """A second call — after one file was placed by hand, or to run the
    bootstrap once more — writes the files that are not there, leaves the
    ones that are there with the same bytes, and refuses before writing
    anything when one that is there differs."""
    target = _placed_run(tmp_path)
    folder = target.folder / "projects"
    (folder / "bd-zins.yaml").write_text("slug: bd-zins\n")     # placed by hand
    written, there = host.place_projects(target, "cp1")
    assert [path.name for path in written] == ["bd-termine.yaml"]
    assert [path.name for path in there] == ["bd-zins.yaml"]
    assert host.place_projects(target, "cp1") == ([], [folder / "bd-termine.yaml",
                                                       folder / "bd-zins.yaml"])
    (folder / "bd-termine.yaml").write_text("slug: bd-termine\nowner: someone\n")
    (folder / "bd-zins.yaml").unlink()
    with pytest.raises(host.deploy.Refused, match="bd-termine.yaml.*differs"):
        host.place_projects(target, "cp1")
    assert not (folder / "bd-zins.yaml").exists(), "nothing is written then"
    assert (folder / "bd-termine.yaml").read_text().endswith("owner: someone\n")


def test_a_deployment_that_holds_another_project_of_a_similar_name_is_refused(tmp_path):
    """The Planner's list of projects is cut short on such a deployment, and
    it worked in the old project of the similar name."""
    target = _placed_run(tmp_path, run="c1", prefix="c1-")
    folder = target.folder / "projects"
    (folder / "bd-zins.yaml").write_text("slug: bd-zins\n")
    (folder / "bd-ledger-fix.yaml").write_text("slug: bd-ledger-fix\n")
    (folder / "shop.yaml").write_text("slug: shop\n")
    with pytest.raises(host.deploy.Refused) as refused:
        host.place_projects(target, "c1")
    said = str(refused.value)
    assert "bd-ledger-fix, bd-zins" in said and "shop" not in said
    assert "slugs" in said, "the refusal says what the rule reads"
    assert "Move their files out of" in said and "bootstrap" in said
    assert not (folder / "c1-zins.yaml").exists(), "nothing is written then"
    # Moved away and retired by the bootstrap, they are in the way no more.
    (folder / "bd-zins.yaml").unlink()
    (folder / "bd-ledger-fix.yaml").unlink()
    written, _there = host.place_projects(target, "c1")
    assert sorted(path.name for path in written) == ["c1-termine.yaml", "c1-zins.yaml"]


def test_a_similar_name_is_a_suite_projects_name_or_one_that_ends_in_dash_and_it(
        tmp_path):
    """The rule reads each file's slug, as the product does, and skips the
    files whose names begin with `_`."""
    target = _placed_run(tmp_path, run="c3", prefix="c3-")
    folder = target.folder / "projects"
    (folder / "magazins.yaml").write_text("slug: magazins\n")
    (folder / "_template.yaml").write_text("slug: zins\n")
    (folder / "ledger-fixes.yaml").write_text("slug: ledger-fixes\n")
    written, _there = host.place_projects(target, "c3")
    assert sorted(path.name for path in written) == ["c3-termine.yaml", "c3-zins.yaml"]
    for name, slug in (("old.yaml", "c2-zins"), ("zins.yaml", "zins")):
        (folder / name).write_text(f"slug: {slug}\nowner: bench\n")
        with pytest.raises(host.deploy.Refused, match=slug):
            host.place_projects(target, "c3")
        (folder / name).unlink()
    assert host.similar_projects(folder, ["zins", "ledger-fix"], {"c3-zins"}) == []


def test_the_host_command_runs_the_bootstrap_alone_and_after_every_placing(
        tmp_path, monkeypatch, capsys):
    target = _placed_run(tmp_path)
    ran = []
    monkeypatch.setattr(host.deploy, "home", lambda: ({"test": target}, None, None))
    monkeypatch.setattr(host.subprocess, "run", lambda argv: ran.append(argv)
                        or SimpleNamespace(returncode=0))
    assert host.main(["test", "bootstrap"]) == 0
    assert ran == [host.bootstrap_command(target)]
    assert host.main(["test", "projects", "cp1"]) == 0
    assert "written:" in capsys.readouterr().out
    assert host.main(["test", "projects", "cp1"]) == 0, "a second call is no refusal"
    assert "there already, with the same bytes" in capsys.readouterr().out
    assert ran == [host.bootstrap_command(target)] * 3
    assert host.main(["test", "bootstrap", "more"]) == 2
    assert "takes nothing more" in capsys.readouterr().err
    assert len(ran) == 3


def test_the_targets_bootstrap_runs_alone(tmp_path):
    argv = host.bootstrap_command(a_target())
    assert argv[-3:] == ["run", "--rm", "bootstrap"]
    with pytest.raises(host.deploy.Refused, match="protected"):
        host.bootstrap_command(a_target(name="live", project="tomsquad", ports={},
                                        protected=True))


# --- the commands, end to end, with nothing real behind them ---------------------------------------


def _arm_file(tmp_path) -> Path:
    path = tmp_path / "arm.yaml"
    path.write_text("name: all-cheap\nkind: squad\nshape: all-cheap\n"
                    "cheap: {provider: openrouter, model: a-cheap-model}\n")
    return path


def test_a_step_must_cap_every_provider_the_arm_spends_at():
    mixed = arms.validate({"name": "mixed", "kind": "squad", "shape": "mixed",
                           "strong": STRONG, "cheap": CHEAP})
    assert drive.uncapped(mixed, {"openrouter": 8}, {"openrouter": ["x"]}) == [
        "anthropic-native"]
    assert drive.uncapped(mixed, {"openrouter": 8, "anthropic-native": 5}, {}) == []
    alone = arms.validate(dict(CC_ARM))
    assert drive.uncapped(alone, {"anthropic": 5}, {"anthropic": ["queue"]})
    assert drive.uncapped(alone, {"anthropic": 5},
                          {"anthropic": ["queue", "claude-code"]}) == []


def test_the_commands_drive_the_owner_and_the_guard_end_to_end(tmp_path, monkeypatch,
                                                              capsys):
    from scripts.bench import owner as owners
    from test_bench_owner import FakePanel

    panel = FakePanel()
    common = ["--run", "cp1", "--results", str(tmp_path)]
    plan = [*common, "--project", "zins", "--wave", "1"]
    assert drive.main(["create", *common, "--arm", str(_arm_file(tmp_path)),
                       "--prefix", "bd-", "--owner", "bench"]) == 0
    run = record.load(tmp_path, "cp1")
    monkeypatch.setattr(drive, "_owner_deps", lambda: owners.Deps(
        panel=panel, human=lambda: SimpleNamespace(close=lambda: None),
        forge=lambda token: None, token=lambda: "t", clone=None, file_task=None,
        pull_task=lambda slug, number: None))
    monkeypatch.setattr(drive.panels, "Panel", lambda: panel)
    monkeypatch.setattr(drive, "_open_tasks", lambda run: 0)

    def kinds():
        return [line["kind"] for line in actions.read(run.actions)]

    # Without a paid step nothing that can spend is done.
    assert drive.main(["order", *plan]) == 2
    assert "no paid step is open" in capsys.readouterr().err
    step = ["--go-by", "Thomas", "--go-at", "2026-12-17T09:00:00Z"]
    assert drive.main(["step-open", *common, "--step", "s1", *step, "--cap",
                       "anthropic-native=5", "--source",
                       "anthropic-native=claude-code"]) == 2
    assert "openrouter" in capsys.readouterr().err
    assert drive.main(["step-open", *common, "--step", "s1", *step, "--cap",
                       "openrouter=5", "--source", "openrouter=claude-code"]) == 0
    assert drive.main(["order", *plan]) == 0
    session = actions.read(run.actions)[-1]["session"]
    panel.task(11, session)
    assert drive.main(["go", *plan]) == 0
    assert drive.main(["plan", *plan]) == 0
    assert kinds() == ["order", "go"]
    # The product's refusal is exit code 1, and is logged.
    panel.task(12, session)
    panel.refuse_approve = "the Planner has an open question"
    assert drive.main(["go", *plan]) == 1
    panel.refuse_approve = ""
    # The provider's figure reaches the cap: the step is stopped and halted once.
    run.claude_code.mkdir()
    (run.claude_code / "spent.json").write_text(json.dumps({"reported_usd": 6}))
    capsys.readouterr()
    assert drive.main(["yes", *plan, "--text", "Ja."]) == 3
    assert "cap of 5 USD for openrouter" in capsys.readouterr().err
    assert drive.main(["continue", *plan, "--text", "Weiter."]) == 3
    assert kinds().count("halt") == 1 and "yes" not in kinds()
    assert set(panel.control.values()) == {"paused"} and len(panel.control) == 5
    # Ending work costs nothing.
    assert drive.main(["cancel-plan", *plan]) == 0
    assert drive.main(["step-close", *common]) == 0
    # A new go with a new cap resumes what the halt paused.
    assert drive.main(["step-open", *common, "--step", "s2", *step, "--cap",
                       "openrouter=50", "--source", "openrouter=claude-code"]) == 0
    assert set(panel.control.values()) == {"running"}
    assert kinds()[-1] == "resume"
    steps = json.loads(run.money.read_text())["steps"]
    assert [entry["name"] for entry in steps] == ["s1", "s2"]
    assert steps[0]["stopped"]["provider"] == "openrouter"
    assert [entry["kind"] for entry in steps[0]["refused"]] == ["yes", "continue"]


def test_a_step_takes_an_allowance_per_provider_on_the_command_line(tmp_path, capsys):
    common = ["--run", "cp1", "--results", str(tmp_path)]
    drive.main(["create", *common, "--arm", str(_arm_file(tmp_path)),
                "--prefix", "bd-", "--owner", "bench"])
    opening = ["step-open", *common, "--step", "s1", "--go-by", "Thomas", "--go-at",
               "2026-12-17T09:00:00Z", "--cap", "openrouter=8", "--source",
               "openrouter=claude-code"]
    assert drive.main([*opening, "--allowance", "openrouter=lots"]) == 2
    assert "allowance" in capsys.readouterr().err
    assert drive.main([*opening, "--allowance", "openrouter=0.75"]) == 0
    step = json.loads((tmp_path / "cp1" / "money.json").read_text())["steps"][0]
    assert step["allowances"] == {"openrouter": "0.75"}
    assert step["allowance_set"] == {"openrouter": "given at the go"}


def test_a_step_is_not_closed_while_tasks_of_the_run_can_still_spend(tmp_path,
                                                                    monkeypatch, capsys):
    common = ["--run", "cp1", "--results", str(tmp_path)]
    drive.main(["create", *common, "--arm", str(_arm_file(tmp_path)),
                "--prefix", "bd-", "--owner", "bench"])
    drive.main(["step-open", *common, "--step", "s1", "--go-by", "Thomas", "--go-at",
                "2026-12-17T09:00:00Z", "--cap", "openrouter=5", "--source",
                "openrouter=claude-code"])
    monkeypatch.setattr(drive, "_open_tasks", lambda run: 3)
    assert drive.main(["step-close", *common]) == 2
    assert "3 Tasks of the run are queued or running" in capsys.readouterr().err
    monkeypatch.setattr(drive, "_open_tasks", lambda run: 0)
    assert drive.main(["step-close", *common]) == 0


def test_a_failure_of_the_harness_is_one_line_and_its_own_exit_code(tmp_path,
                                                                   monkeypatch, capsys):
    common = ["--run", "cp1", "--results", str(tmp_path)]
    drive.main(["create", *common, "--arm", str(_arm_file(tmp_path)),
                "--prefix", "bd-", "--owner", "bench"])
    capsys.readouterr()

    def broken():
        raise KeyError("FORGEJO_ROOT_URL")

    monkeypatch.setattr(drive, "_owner_deps", broken)
    assert drive.main(["plan", *common, "--project", "zins", "--wave", "1"]) == 4
    said = capsys.readouterr().err
    assert "the harness failed" in said and "KeyError" in said
    assert len(said.strip().splitlines()) == 1


# --- the queue, as the watcher and the guard read it ------------------------------------------------


class _Kept:
    """The test's own connection, handed out as the deployment's would be."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        self._conn.commit()


def test_the_watcher_reads_a_plans_tasks_with_their_blockers_from_the_queue(conn):
    from test_bench_report import make_project, make_session, make_task

    project = make_project(conn, "bd-zins")
    session = make_session(conn, project)
    done = make_task(conn, project, session, "done", pr_number=1)
    dead = make_task(conn, project, session, "cancelled")
    waits = make_task(conn, project, session, "reviewing", pr_number=2)
    stalled = make_task(conn, project, session, "queued")
    draft = make_task(conn, project, session, "parked")
    for blocker, blocked in ((done, waits), (dead, stalled), (waits, stalled)):
        conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                     " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()
    tasks = {task["id"]: task for task in watch.tasks_of(conn, [session])}
    assert list(tasks) == [done, dead, waits, stalled, draft]
    assert (tasks[waits]["blockers_open"], tasks[waits]["pr_number"]) == (0, 2)
    assert (tasks[stalled]["blockers_open"], tasks[stalled]["blockers_dead"]) == (2, 1)
    assert tasks[draft]["approved"] is False
    found = watch.waiting(list(tasks.values()), {"ended": False})
    assert [(item["what"], item["task"]) for item in found] == [
        ("merge", waits), ("stalled", stalled)]
    assert watch.tasks_of(conn, []) == []


def test_the_watcher_reads_each_tasks_last_finished_attempt_and_when_it_ended(conn):
    from test_bench_report import (BASE, make_attempt, make_project, make_session,
                                   make_task, make_worker)

    project = make_project(conn, "bd-zins")
    session = make_session(conn, project)
    building = make_task(conn, project, session, "building")
    worker = make_worker(conn, building, "test", "testwriter")
    make_attempt(conn, building, worker, start=0, seconds=10, outcome="fail",
                 reason="matrix: x")
    make_attempt(conn, building, worker, start=20, seconds=5, attempt_no=2,
                 outcome="infra_error", reason="infra: EndpointError: HTTP 400: y")
    untried = make_task(conn, project, session, "queued")
    tasks = {task["id"]: task for task in watch.tasks_of(conn, [session])}
    assert tasks[building]["last_reason"] == "infra: EndpointError: HTTP 400: y"
    assert tasks[building]["last_at"] == BASE.timestamp() + 25
    assert (tasks[untried]["last_reason"], tasks[untried]["last_at"]) == ("", None)


def test_the_plan_is_read_with_what_the_planners_harness_and_the_log_say(
        conn, tmp_path, monkeypatch):
    from test_bench_report import (at, make_project, make_session, make_task,
                                   planner_event)

    monkeypatch.setattr(drive, "_human", lambda: _Kept(conn))
    run = a_run(tmp_path)
    project = make_project(conn, "bd-zins")
    session = make_session(conn, project)
    failed = make_task(conn, project, session, "failed", failure_reason="matrix: x")
    make_task(conn, project, session, "parked")
    planner_event(conn, session, 1, "user", {"content": "the order"}, at(0))
    planner_event(conn, session, 2, "assistant", {"content": "Let me read"}, at(30))
    actions.append(run.actions, kind="order", project="zins", wave=1,
                   session=session, at=at(0).timestamp())

    def said(tool_calls):
        conn.execute(
            "INSERT INTO events (component, kind, payload) VALUES ('tph.loop',"
            " 'turn.response', %s::jsonb)",
            (json.dumps({"session": session, "step": 1, "tool_calls": tool_calls}),))
        conn.commit()

    # A reply that called a tool is not the turn's last word.
    said(2)
    tasks, turn = drive._read_plan(run, "zins", 1)
    assert turn["ended"] is False
    assert [task["approved"] for task in tasks] == [False, False]
    # One that called none is, and nobody has answered it yet.
    said(0)
    tasks, turn = drive._read_plan(run, "zins", 1)
    assert turn["ended"] is True and turn["replied"] is False
    assert [item["what"] for item in watch.waiting(tasks, turn)] == [
        "reply", "failed", "go"]
    # What the owner did after it answers it, and a failure handed to the
    # Planner is not named again.
    actions.append(run.actions, kind="carry-failure", project="zins", wave=1,
                   session=session, task=failed, at=at(90).timestamp())
    tasks, turn = drive._read_plan(run, "zins", 1)
    assert turn["replied"] is True and tasks[0]["handed_over"] is True
    assert [item["what"] for item in watch.waiting(tasks, turn)] == ["go"]
    assert drive._read_plan(run, "termine", 1) == ([], watch.turn_state([]))


def test_the_plan_reads_a_turn_that_ended_with_reply_as_ended_with_its_message(
        conn, tmp_path, monkeypatch):
    """The turn's last events are the `reply` call, its delivered result and a
    call answered not run: the turn has ended, and its answer is the message —
    though the last event is a tool result, which never ended a turn before."""
    from test_bench_report import at, make_project, make_session, planner_event

    monkeypatch.setattr(drive, "_human", lambda: _Kept(conn))
    run = a_run(tmp_path)
    project = make_project(conn, "bd-zins")
    session = make_session(conn, project)
    planner_event(conn, session, 1, "user", {"content": "the order"}, at(0))
    planner_event(conn, session, 2, "tool_call",
                  {"id": "call_1_0", "name": "reply",
                   "arguments": {"message": "Two Tasks are filed."}}, at(30))
    planner_event(conn, session, 3, "tool_result",
                  {"id": "call_1_0", "content": "your message was handed to the"
                   " owner; this turn has ended", "delivered": True}, at(31))
    planner_event(conn, session, 4, "tool_call",
                  {"id": "call_1_1", "name": "board_status", "arguments": {}}, at(31))
    planner_event(conn, session, 5, "tool_result",
                  {"id": "call_1_1", "content": "not run: `reply` ended this turn"
                   " before this call"}, at(31))
    actions.append(run.actions, kind="order", project="zins", wave=1,
                   session=session, at=at(0).timestamp())

    _tasks, turn = drive._read_plan(run, "zins", 1)

    assert (turn["ended"], turn["replied"], turn["answer"]) == (
        True, False, "Two Tasks are filed.")
    assert turn["last_seq"] == 5


def test_the_plan_knows_the_merges_the_owner_made_and_when_the_planner_last_spoke(
        conn, tmp_path, monkeypatch):
    from test_bench_report import at, make_project, make_session, make_task, planner_event

    monkeypatch.setattr(drive, "_human", lambda: _Kept(conn))
    run = a_run(tmp_path)
    project = make_project(conn, "bd-zins")
    session = make_session(conn, project)
    merged = make_task(conn, project, session, "reviewing", pr_number=3)
    refused = make_task(conn, project, session, "reviewing", pr_number=4)
    planner_event(conn, session, 1, "user", {"content": "the order"}, at(0))
    planner_event(conn, session, 2, "tool_call",
                  {"id": "call_1_0", "name": "board_status", "arguments": {}}, at(30))
    actions.append(run.actions, kind="order", project="zins", wave=1,
                   session=session, at=at(0).timestamp())
    actions.append(run.actions, kind="merge", project="zins", wave=1, task=merged,
                   pull=3, session=session, at=at(60).timestamp())
    actions.append(run.actions, kind="merge", project="zins", wave=1, task=refused,
                   pull=4, ok=False, session=session, at=at(70).timestamp())
    tasks, turn = drive._read_plan(run, "zins", 1)
    assert [(task["id"], task["merged"]) for task in tasks] == [
        (merged, True), (refused, False)]
    assert [item.get("pull") for item in watch.waiting(tasks, turn)] == [4]
    assert turn["last_at"] == at(30).timestamp() and turn["idle"] is False


def test_the_plan_of_a_pre_written_task_names_its_draft_for_the_go(
        conn, tmp_path, monkeypatch):
    from test_bench_report import at, make_project, make_session, make_task

    monkeypatch.setattr(drive, "_human", lambda: _Kept(conn))
    run = a_run(tmp_path)
    project = make_project(conn, "bd-ledger-refactor")
    session = make_session(conn, project)
    draft = make_task(conn, project, session, "parked")
    actions.append(run.actions, kind="order", project="ledger-refactor", wave=2,
                   session=session, task=draft, at=at(0).timestamp())
    tasks, turn = drive._read_plan(run, "ledger-refactor", 2)
    assert turn["idle"] is True
    assert [(item["what"], item["task"]) for item in watch.waiting(tasks, turn)] == [
        ("go", draft)]


def test_the_queues_figure_for_the_guard_is_the_runs_projects_priced(
        conn, tmp_path, monkeypatch):
    from decimal import Decimal

    from agentctl import cost
    from test_bench_report import PRICES, Seeded

    Seeded(conn)
    monkeypatch.setattr(drive, "_human", lambda: _Kept(conn))
    monkeypatch.setattr(cost, "load_prices", lambda: PRICES)
    spent = drive._queue_spent(a_run(tmp_path))
    assert spent([]) == {"usd": Decimal("0.761"), "unpriced": []}
    assert spent(["strong"]) == {"usd": Decimal("0.56"), "unpriced": []}
    monkeypatch.setattr(cost, "load_prices", lambda: {"strong": PRICES["strong"]})
    assert spent([])["unpriced"] == ["cheap"]
    assert spent(["strong"])["unpriced"] == []


# --- a halt for a figure that cannot be read, and the way back ---------------------------------------


def _driven(tmp_path, monkeypatch):
    """A run with fakes behind the commands; ``(panel, run, common)``."""
    from scripts.bench import owner as owners
    from test_bench_owner import FakePanel

    panel = FakePanel()
    common = ["--run", "cp1", "--results", str(tmp_path)]
    assert drive.main(["create", *common, "--arm", str(_arm_file(tmp_path)),
                       "--prefix", "bd-", "--owner", "bench"]) == 0
    monkeypatch.setattr(drive, "_owner_deps", lambda: owners.Deps(
        panel=panel, human=lambda: SimpleNamespace(close=lambda: None),
        forge=lambda token: None, token=lambda: "t", clone=None, file_task=None,
        pull_task=lambda slug, number: None))
    monkeypatch.setattr(drive.panels, "Panel", lambda: panel)
    monkeypatch.setattr(drive, "_open_tasks", lambda run: 2)
    monkeypatch.setattr(drive, "_read_plan", lambda run, project, wave: (
        [_task(1, "building")],
        {"ended": False, "question": None, "last_seq": 1, "replied": True}))
    monkeypatch.setattr(drive.time, "sleep", lambda seconds: None)
    return panel, record.load(tmp_path, "cp1"), common


STEP = ["--go-by", "Thomas", "--go-at", "2026-12-17T09:00:00Z", "--cap",
        "openrouter=5", "--source", "openrouter=claude-code"]


def test_the_watcher_refuses_without_an_open_step_and_pauses_nothing(
        tmp_path, monkeypatch, capsys):
    panel, run, common = _driven(tmp_path, monkeypatch)
    watching = ["watch", *common, "--project", "zins", "--wave", "1",
                "--max-seconds", "0"]
    assert drive.main(watching) == 2
    assert "no paid step is open" in capsys.readouterr().err
    assert panel.control == {} and actions.read(run.actions) == []


def test_a_halt_for_an_unreadable_figure_has_a_way_back(tmp_path, monkeypatch, capsys):
    panel, run, common = _driven(tmp_path, monkeypatch)
    plan = [*common, "--project", "zins", "--wave", "1"]
    assert drive.main(["step-open", *common, "--step", "s1", *STEP]) == 0
    assert drive.main(["order", *plan]) == 0
    # A session's result that reports no cost makes the figure unreadable.
    run.claude_code.mkdir()
    unread = run.claude_code / "broken.json"
    unread.write_text(json.dumps({"reported_usd": None}))
    capsys.readouterr()
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 3
    assert "cannot read a usage figure" in capsys.readouterr().out
    assert set(panel.control.values()) == {"paused"}
    step = json.loads(run.money.read_text())["steps"][0]
    assert step["halted"]["reason"].startswith("the Money Guard cannot read")
    assert step["stopped"] is None
    # Nothing spends, and the step cannot be resumed, while the figure is unread.
    assert drive.main(["yes", *plan, "--text", "Ja."]) == 3
    assert "`resume`" in capsys.readouterr().err
    assert drive.main(["resume", *common]) == 2
    assert "broken.json" in capsys.readouterr().err
    assert set(panel.control.values()) == {"paused"}
    # The figure reads again: the named command sets the projects running.
    unread.write_text(json.dumps({"reported_usd": 0.5}))
    assert drive.main(["resume", *common]) == 0
    assert set(panel.control.values()) == {"running"}
    kinds = [line["kind"] for line in actions.read(run.actions)]
    assert kinds == ["order", "halt", "resume"]
    assert drive.main(["yes", *plan, "--text", "Ja."]) == 0


def test_an_empty_account_halts_the_step_pauses_the_run_and_resume_is_the_way_back(
        tmp_path, monkeypatch, capsys):
    from test_bench_money import ANTHROPIC_TASK

    panel, run, common = _driven(tmp_path, monkeypatch)
    plan = [*common, "--project", "zins", "--wave", "1"]
    assert drive.main(["step-open", *common, "--step", "s1", *STEP]) == 0
    assert drive.main(["order", *plan]) == 0

    def step():
        return json.loads(run.money.read_text())["steps"][0]

    met = {"at": money._epoch(step()["opened_at"]) + 0.5}
    monkeypatch.setattr(drive, "_read_plan", lambda run, project, wave: (
        [_task(7, "building", last_reason=ANTHROPIC_TASK, last_at=met["at"])],
        {"ended": False, "question": None, "last_seq": 1, "replied": True}))
    capsys.readouterr()
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 3
    said = capsys.readouterr().out
    assert "Task 7" in said and "credit balance is too low" in said
    assert set(panel.control.values()) == {"paused"}
    assert step()["halted"]["cause"] == money.EMPTY_CAUSE and step()["stopped"] is None
    # Nothing that can spend starts while it is halted.
    assert drive.main(["yes", *plan, "--text", "Ja."]) == 3
    assert "credit balance is too low" in capsys.readouterr().err
    # The way back is the one a halt always had: `resume`, once there is money.
    assert drive.main(["resume", *common]) == 0
    assert set(panel.control.values()) == {"running"}
    assert [line["kind"] for line in actions.read(run.actions)] == [
        "order", "halt", "resume"]
    # The answer met before the resume halts nothing again; a new one does.
    resumed = money._epoch(step()["halts"][0]["resumed_at"])
    met["at"] = resumed - 1
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 0
    met["at"] = resumed + 0.5
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 3
    assert step()["halted"]["cause"] == money.EMPTY_CAUSE


#: A step whose figure is the OpenRouter key's own answer.
KEY_STEP = ["--go-by", "Thomas", "--go-at", "2026-12-17T09:00:00Z", "--cap",
            "openrouter=5", "--source", "openrouter=openrouter-key:OPENROUTER_API_KEY"]
#: The key as read before the first step of 2026-12-20 (a weekly limit of 50 USD,
#: 24.56 left), and the same key 0.50 USD later with nothing left of its limit:
#: under the step's cap, so it is the empty account that halts and no cap.
KEY_READ = {"data": {"usage": 25.438944419, "usage_weekly": 25.4377, "limit": 50,
                     "limit_remaining": 24.56, "limit_reset": "weekly"}}
KEY_SPENT = {"data": {"usage": 25.938944419, "usage_weekly": 50.0, "limit": 50,
                      "limit_remaining": 0, "limit_reset": "weekly"}}


def _key_answers(monkeypatch) -> list:
    """The key's own answers, as a test sets them: the last one is read. The
    reading is the real one; only the address it fetches is a fake."""
    real = money.openrouter_key
    answers = [KEY_READ]
    monkeypatch.setattr(money, "openrouter_key", lambda env, path="": real(
        env, path, fetch=lambda url, headers: answers[-1], environ={env: "k-secret"},
        base="https://provider.example/api/v1"))
    return answers


def _pauses(panel) -> list:
    return [call for call in panel.calls
            if call[1].endswith("/control") and call[2] == {"desired": "paused"}]


def test_the_guard_command_halts_the_step_and_pauses_the_run_once_on_an_empty_account(
        tmp_path, monkeypatch, capsys):
    panel, run, common = _driven(tmp_path, monkeypatch)
    answers = _key_answers(monkeypatch)
    assert drive.main(["step-open", *common, "--step", "s1", *KEY_STEP]) == 0
    assert drive.main(["guard", *common]) == 0
    assert _pauses(panel) == []
    answers.append(KEY_SPENT)
    capsys.readouterr()
    assert drive.main(["guard", *common]) == 3
    said = capsys.readouterr().out
    assert "0 USD left of its limit" in said and "k-secret" not in said
    assert set(panel.control.values()) == {"paused"} and len(_pauses(panel)) == 5
    step = json.loads(run.money.read_text())["steps"][0]
    assert step["halted"]["cause"] == money.EMPTY_CAUSE and step["stopped"] is None
    # The next reading meets the same answer: exit code 3 again, and the run is
    # not paused a second time.
    assert drive.main(["guard", *common]) == 3
    assert len(_pauses(panel)) == 5
    assert [line["kind"] for line in actions.read(run.actions)] == ["halt"]


def test_the_watch_command_halts_the_step_when_its_reading_meets_an_empty_account(
        tmp_path, monkeypatch, capsys):
    panel, run, common = _driven(tmp_path, monkeypatch)
    plan = [*common, "--project", "zins", "--wave", "1"]
    answers = _key_answers(monkeypatch)
    assert drive.main(["step-open", *common, "--step", "s1", *KEY_STEP]) == 0
    assert drive.main(["order", *plan]) == 0
    answers.append(KEY_SPENT)
    capsys.readouterr()
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 3
    assert "0 USD left of its limit" in capsys.readouterr().out
    assert set(panel.control.values()) == {"paused"} and len(_pauses(panel)) == 5
    step = json.loads(run.money.read_text())["steps"][0]
    assert step["halted"]["cause"] == money.EMPTY_CAUSE and step["stopped"] is None
    assert [line["kind"] for line in actions.read(run.actions)] == ["order", "halt"]
    # Nothing that can spend starts while the key says so.
    assert drive.main(["yes", *plan, "--text", "Ja."]) == 3
    assert drive.main(["resume", *common]) == 2
    assert "0 USD left of its limit" in capsys.readouterr().err


def test_a_halted_step_can_be_closed_though_its_tasks_never_end(tmp_path, monkeypatch,
                                                              capsys):
    panel, run, common = _driven(tmp_path, monkeypatch)
    plan = [*common, "--project", "zins", "--wave", "1"]
    drive.main(["step-open", *common, "--step", "s1", *STEP])
    drive.main(["order", *plan])
    assert drive.main(["step-close", *common]) == 2, "two Tasks can still spend"
    run.claude_code.mkdir()
    (run.claude_code / "broken.json").write_text(json.dumps({"reported_usd": None}))
    assert drive.main(["watch", *plan, "--max-seconds", "0"]) == 3
    capsys.readouterr()
    assert drive.main(["step-close", *common]) == 0
    closed = json.loads(run.money.read_text())["steps"][0]
    assert closed["closed_at"] and "broken.json" in closed["unread"]
    # The projects stay paused until a new step opens on a figure that reads.
    assert set(panel.control.values()) == {"paused"}
    (run.claude_code / "broken.json").write_text(json.dumps({"reported_usd": 0.5}))
    assert drive.main(["step-open", *common, "--step", "s2", *STEP]) == 0
    assert set(panel.control.values()) == {"running"}


# --- a queue source counts the arm's own models ------------------------------------------------------


def _mixed_run(tmp_path, monkeypatch, prices=("a-strong-model", "a-cheap-model")):
    path = tmp_path / "mixed.yaml"
    path.write_text("name: mixed\nkind: squad\nshape: mixed\n"
                    "strong: {provider: anthropic-native, model: a-strong-model}\n"
                    "cheap: {provider: openrouter, model: a-cheap-model}\n")
    common = ["--run", "mx", "--results", str(tmp_path)]
    assert drive.main(["create", *common, "--arm", str(path), "--prefix", "bd-",
                       "--owner", "bench"]) == 0
    monkeypatch.setattr(drive, "_priced_models", lambda: set(prices))
    monkeypatch.setattr(drive, "_queue_spent", lambda run: lambda models: {
        "usd": 0, "unpriced": []})
    return common, ["step-open", *common, "--step", "s1", "--go-by", "Thomas",
                    "--go-at", "2026-12-20T08:00:00Z", "--cap", "openrouter=5",
                    "--source", "openrouter=claude-code", "--cap",
                    "anthropic-native=5"]


def test_a_queue_source_without_a_list_counts_the_arms_models_at_that_provider(
        tmp_path, monkeypatch):
    common, step = _mixed_run(tmp_path, monkeypatch)
    assert drive.main([*step, "--source", "anthropic-native=queue"]) == 0
    stored = json.loads((tmp_path / "mx" / "money.json").read_text())["steps"][0]
    assert stored["sources"]["anthropic-native"] == ["queue:a-strong-model"]


@pytest.mark.parametrize("source, prices, said", [
    ("queue:a-strong-modle", ("a-strong-model",), "a-strong-modle.*a-strong-model"),
    ("queue:a-strong-model,another", ("a-strong-model", "another"), "another"),
    ("queue", (), "config/prices.yaml names no price for a-strong-model"),
    ("queue:a-strong-model", ("a-cheap-model",), "names no price for a-strong-model"),
])
def test_a_queue_source_that_would_leave_the_guard_blind_is_refused(
        tmp_path, monkeypatch, capsys, source, prices, said):
    import re

    common, step = _mixed_run(tmp_path, monkeypatch, prices)
    assert drive.main([*step, "--source", f"anthropic-native={source}"]) == 2
    assert re.search(said, capsys.readouterr().err)
    assert not (tmp_path / "mx" / "money.json").exists()


def test_a_queue_source_under_a_provider_the_arm_has_no_model_at_is_refused(
        tmp_path, monkeypatch, capsys):
    common, step = _mixed_run(tmp_path, monkeypatch)
    assert drive.main([*step, "--source", "anthropic-native=queue", "--cap",
                       "elsewhere=3", "--source", "elsewhere=queue"]) == 2
    assert "the arm has no model at elsewhere" in capsys.readouterr().err


def test_the_owners_commits_carry_the_name_and_address_of_the_account_that_plays_it(
        monkeypatch):
    for name in ("BENCH_OWNER_NAME", "BENCH_OWNER_USER", "BENCH_OWNER_EMAIL",
                 "FORGEJO_ADMIN_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORGEJO_ADMIN_USER", "tommy")
    monkeypatch.setenv("FORGEJO_ROOT_URL", "http://forge.example")
    monkeypatch.setenv("FORGEJO_BOT_USER", "bot")
    with pytest.raises(drive.Refused, match="BENCH_OWNER_EMAIL is not set"):
        drive._identity()
    monkeypatch.setenv("FORGEJO_ADMIN_EMAIL", "tommy@forge.example")
    assert drive._identity() == ("tommy", "tommy@forge.example")
    monkeypatch.setenv("BENCH_OWNER_NAME", "Ada Owner")
    monkeypatch.setenv("BENCH_OWNER_EMAIL", "ada@owner.example")
    assert drive._identity() == ("Ada Owner", "ada@owner.example")
