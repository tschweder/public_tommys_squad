"""tests/test_deploys.py — the deploy record's own rules.

``agentctl/deploys.py`` is the format two processes meet in: the panel files
requests and reads jobs, the runner on the host takes requests and writes jobs.
Neither calls the other, so the rules that keep a deploy safe are rules about
the files, and they are proved here on a temporary directory:

- **A targets file whose targets could reach into each other does not parse.**
  Two targets on one host never share a root, a Compose project or a port.
- **The protected target is protected in the format,** not in a view: no
  option skips a step of it, and a request has to repeat its name.
- **A ref cannot be read as an option** of the git command it is handed to.
- **The panel is told what it needs to choose a target and nothing else** —
  no path on the server and no SSH host.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import deploys  # noqa: E402
from agentctl.deploys import Refused  # noqa: E402


def a_file(**changes) -> dict:
    document = {
        "ci": {"kind": "forgejo", "url": "http://127.0.0.1:3300/",
               "repository": "ci-owner/public_tommys_squad"},
        "targets": {
            "live": {"root": "/opt/tommys_squad", "project": "tomsquad",
                     "protected": True},
            "dev": {"root": "/opt/tommys_squad/dev", "project": "tomsquad-dev",
                    "ports": {"forgejo": 3100, "panel": 8190, "board-mcp": 8191},
                    "domains": {"panel": "dev.tommy.example.org"},
                    "may_skip": ["ci", "e2e"]},
        },
    }
    for name, change in changes.items():
        if change is None:
            del document["targets"][name]
        else:
            document["targets"].setdefault(name, {}).update(change)
    return document


def public(document=None) -> dict:
    targets, _ci = deploys.parse_targets(document or a_file())
    return {name: target.public() for name, target in targets.items()}


# --- the targets ------------------------------------------------------------------------


def test_a_target_knows_where_everything_of_it_lives():
    targets, ci = deploys.parse_targets(a_file())
    dev, live = targets["dev"], targets["live"]

    assert dev.checkout == Path("/opt/tommys_squad/dev/public_tommys_squad")
    assert dev.folder == Path("/opt/tommys_squad/dev/tommys_squad.deploy")
    assert dev.backups == Path("/opt/tommys_squad/dev/backups")
    assert dev.isolated and dev.compose_file == Path("/opt/tommys_squad/dev/compose.json")
    assert dev.database == "tomsquad_dev"
    assert not live.isolated and live.protected and live.database == "tomsquad"
    assert ci == {"kind": "forgejo", "url": "http://127.0.0.1:3300",
                  "repository": "ci-owner/public_tommys_squad", "token_file": "",
                  "wait_s": 1800}


def test_the_ci_is_optional_and_github_needs_no_address():
    document = a_file()
    del document["ci"]
    assert deploys.parse_targets(document)[1] is None
    document["ci"] = {"kind": "github", "repository": "owner/name"}
    assert deploys.parse_targets(document)[1]["url"] == "https://api.github.com"


@pytest.mark.parametrize("change, said", [
    ({"test": {"root": "/opt/tommys_squad/dev", "project": "tomsquad-test",
               "ports": {"forgejo": 3200, "panel": 8290, "board-mcp": 8291}}},
     "share the root"),
    ({"test": {"root": "/opt/tommys_squad/test", "project": "tomsquad-dev",
               "ports": {"forgejo": 3200, "panel": 8290, "board-mcp": 8291}}},
     "share the project"),
    ({"test": {"root": "/opt/tommys_squad/test", "project": "tomsquad-test",
               "ports": {"forgejo": 3200, "panel": 8190, "board-mcp": 8291}}},
     "publish the same port 8190"),
    ({"dev": {"ports": {"forgejo": 3100, "panel": 3100, "board-mcp": 8191}}},
     "port 3100 twice"),
])
def test_two_targets_on_one_host_share_nothing(change, said):
    with pytest.raises(Refused) as refusal:
        deploys.parse_targets(a_file(**change))
    assert said in str(refusal.value)


def test_the_same_names_on_another_host_are_another_hosts():
    document = a_file(test={"root": "/opt/tommys_squad/dev",
                            "project": "tomsquad-dev", "ssh": "root@other.example.org",
                            "ports": {"forgejo": 3100, "panel": 8190,
                                      "board-mcp": 8191}})
    assert sorted(deploys.parse_targets(document)[0]) == ["dev", "live", "test"]


@pytest.mark.parametrize("change, said", [
    ({"live": {"may_skip": ["e2e"]}}, "a protected target skips no step"),
    ({"live": {"ports": {"panel": 8090}}}, "leave `ports` out"),
    ({"dev": {"ports": {"panel": 8190}}}, "one host port for each of"),
    ({"dev": {"ports": {"forgejo": 80, "panel": 8190, "board-mcp": 8191}}},
     "between 1024 and 65535"),
    ({"dev": {"root": "opt/dev"}}, "absolute path"),
    ({"dev": {"root": "/opt/../etc"}}, "absolute path"),
    ({"dev": {"project": "nudel"}}, "`project` is `tomsquad`"),
    ({"dev": {"project": "tomsquad-Dev"}}, "`project` is `tomsquad`"),
    ({"dev": {"ssh": "root@host; rm -rf /"}}, "`ssh` is `user@host`"),
    ({"dev": {"ssh": "-oProxyCommand=x@y"}}, "`ssh` is `user@host`"),
    ({"dev": {"may_skip": ["backup"]}}, "`may_skip` lists some of"),
    ({"dev": {"domains": {"panel": "dev example"}}}, "`domains` names a host name"),
    ({"dev": {"colour": "blue"}}, "unknown key 'colour'"),
    ({"Dev": {"root": "/x", "project": "tomsquad-x"}}, "a target's name"),
    ({"dev": {"overlays": ["../compose.evil.yml"]}}, "`overlays` names"),
    ({"dev": {"overlays": ["/etc/compose.yml"]}}, "`overlays` names"),
    ({"dev": {"overlays": ["docker-compose.yml"]}}, "`overlays` names"),
    ({"live": {"overlays": ["compose.local.yml"]}}, "is deployed with the Compose file"),
    ({"dev": {"profiles": ["model; rm"]}}, "`profiles` names"),
    ({"dev": {"profiles": ["tools"]}}, "`profiles` names"),
    ({"dev": {"slice": "system.slice"}}, "`slice` is"),
    ({"dev": {"slice": "tomsquad-dev"}}, "`slice` is"),
    ({"live": {"slice": "tomsquad-live.slice"}}, "is deployed with the Compose file"),
])
def test_a_target_that_is_not_one_is_refused_by_name(change, said):
    with pytest.raises(Refused) as refusal:
        deploys.parse_targets(a_file(**change))
    assert said in str(refusal.value)


def test_the_panel_is_told_no_path_and_no_host():
    document = a_file(dev={"ssh": "root@server.example.org"})
    shown = json.dumps(public(document))

    assert "/opt/" not in shown and "server.example.org" not in shown and "root@" not in shown
    assert public(document)["dev"] == {
        "name": "dev", "project": "tomsquad-dev", "protected": False,
        "may_skip": ["ci", "e2e"], "domains": {"panel": "dev.tommy.example.org"},
        "remote": True}


def test_the_targets_file_is_yaml_and_a_missing_one_is_said(tmp_path):
    path = tmp_path / "deploy-targets.yaml"
    with pytest.raises(Refused) as refusal:
        deploys.load_targets(path)
    assert "no targets file" in str(refusal.value)

    path.write_text("targets:\n  live:\n    root: /opt/x\n    project: tomsquad\n",
                    encoding="utf-8")
    targets, ci = deploys.load_targets(path)
    assert sorted(targets) == ["live"] and ci is None

    path.write_text("targets: [", encoding="utf-8")
    with pytest.raises(Refused):
        deploys.load_targets(path)


def test_the_shipped_example_parses():
    import yaml

    example = Path(__file__).resolve().parent.parent / "config" / \
        "deploy-targets.example.yaml"
    targets, ci = deploys.parse_targets(yaml.safe_load(example.read_text("utf-8")))

    assert sorted(targets) == ["dev", "live", "test"]
    assert targets["live"].protected and not targets["live"].may_skip
    assert ci is not None


# --- a request ---------------------------------------------------------------------------


def test_a_request_names_who_asks_for_what():
    asked = deploys.request(public(), target="dev", ref="feat/phase4-deploy",
                            options={"skip_e2e": True}, actor="panel", at=1_800_000_000)

    assert asked["kind"] == "deploy" and asked["target"] == "dev"
    assert asked["ref"] == "feat/phase4-deploy"
    assert asked["options"] == {"skip_ci": False, "skip_e2e": True}
    assert asked["requested_by"] == "panel"
    assert asked["requested_at"] == "2027-01-15T08:00:00Z"
    assert deploys.checked_id(asked["id"]).startswith("20270115-080000-dev-")


@pytest.mark.parametrize("ref", ["--upload-pack=touch /tmp/x", "-f", "main..dev",
                                 "a b", "", "main;id", "$(id)", "x" * 201, None, 7])
def test_a_ref_that_git_could_read_as_something_else_is_refused(ref):
    with pytest.raises(Refused):
        deploys.request(public(), target="dev", ref=ref, actor="panel")


@pytest.mark.parametrize("ref", ["main", "feat/phase4-deploy", "v1.2.3", "b" * 40,
                                 "release_2026.12"])
def test_a_branch_a_tag_and_a_commit_are_refs(ref):
    assert deploys.request(public(), target="dev", ref=ref, actor="panel")["ref"] == ref


def test_the_protected_target_skips_nothing_and_is_named_twice():
    with pytest.raises(Refused) as refusal:
        deploys.request(public(), target="live", ref="main", confirm="live",
                        options={"skip_e2e": True}, actor="panel")
    assert "no step" in str(refusal.value)

    for confirm in ("", "LIVE", "dev", True):
        with pytest.raises(Refused) as refusal:
            deploys.request(public(), target="live", ref="main", confirm=confirm,
                            actor="panel")
        assert "repeat its name" in str(refusal.value)

    asked = deploys.request(public(), target="live", ref="main", confirm="live",
                            actor="panel")
    assert asked["options"] == {"skip_ci": False, "skip_e2e": False}


def test_an_option_is_one_the_target_allows():
    targets = public(a_file(dev={"may_skip": ["e2e"]}))

    with pytest.raises(Refused) as refusal:
        deploys.request(targets, target="dev", ref="main",
                        options={"skip_ci": True}, actor="panel")
    assert "does not allow `skip_ci`" in str(refusal.value)
    for options in ({"force": True}, {"skip_e2e": "yes"}):
        with pytest.raises(Refused):
            deploys.request(targets, target="dev", ref="main", options=options,
                            actor="panel")


def test_an_unknown_target_and_a_nameless_caller_are_refused():
    for target in ("prod", None, ["dev"]):
        with pytest.raises(Refused):
            deploys.request(public(), target=target, ref="main", actor="panel")
    with pytest.raises(Refused):
        deploys.request(public(), target="dev", ref="main", actor=" ")


@pytest.mark.parametrize("value", ["../../etc/passwd", "20261208-120000-dev-zzzz",
                                   "20261208-120000-dev-abcd/..", "", None, 5])
def test_an_id_is_an_id_before_it_is_a_path(value):
    with pytest.raises(Refused):
        deploys.checked_id(value)


# --- the directory -----------------------------------------------------------------------


@pytest.fixture
def store(tmp_path) -> deploys.Store:
    return deploys.Store(tmp_path / "deploys")


def a_job(target="dev", at=None, **changes) -> dict:
    job = deploys.new_job({"id": deploys.new_id(target, at), "target": target,
                           "ref": "main", "requested_by": "tester",
                           "requested_at": deploys.stamp(at)})
    job.update(changes)
    return job


def test_a_request_waits_until_it_is_taken(store):
    first = deploys.request(public(), target="dev", ref="main", actor="panel", at=10)
    second = deploys.request(public(), target="dev", ref="main", actor="panel", at=20)
    store.file(second)
    store.file(first)

    assert [asked["id"] for asked in store.pending()] == [first["id"], second["id"]]
    assert store.requested(first["id"])["ref"] == "main"
    store.discard(first["id"])
    store.discard(first["id"])
    assert [asked["id"] for asked in store.pending()] == [second["id"]]


def test_a_file_that_is_no_request_is_not_one(store):
    store.requests.mkdir(parents=True)
    (store.requests / "notes.json").write_text("{}", encoding="utf-8")
    (store.requests / "20261208-120000-dev-abcd.json").write_text("{", encoding="utf-8")
    (store.requests / "20261208-120000-dev-abce.json").write_text(
        json.dumps({"id": "20261208-999999-dev-ffff"}), encoding="utf-8")

    assert store.pending() == []


def test_a_new_job_has_every_step_still_to_come():
    job = a_job()

    assert job["state"] == "queued"
    assert [step["key"] for step in job["steps"]] == [
        "prepare", "ci", "e2e", "drain", "backup", "checkout", "up", "health",
        "resume"]
    assert {step["state"] for step in job["steps"]} == {"pending"}
    assert deploys.step_of(job, "rollback")["title"].startswith("Rolled back")
    assert job["steps"][-1]["key"] == "rollback"


def test_the_history_is_the_jobs_newest_first(store):
    old, new = a_job(at=100, state="succeeded"), a_job(at=200, state="rolled_back")
    new["rollback"] = {"state": "done", "restored_database": True, "detail": ""}
    store.save(old)
    store.save(new)

    assert [job["id"] for job in store.jobs()] == [new["id"], old["id"]]
    assert [job["id"] for job in store.jobs(limit=1)] == [new["id"]]
    line = deploys.summary(store.load(new["id"]))
    assert line["state"] == "rolled_back" and line["rollback"] == "done"
    assert line["requested_by"] == "tester" and line["target"] == "dev"
    assert store.running() is None
    running = a_job(at=300, state="running")
    store.save(running)
    assert store.running()["id"] == running["id"]


def test_a_record_is_written_whole_and_is_private(store):
    job = a_job()
    store.save(job)

    directory = store.job_dir(job["id"])
    assert [path.name for path in directory.iterdir()] == ["state.json"]
    assert (directory / "state.json").stat().st_mode & 0o077 == 0
    assert store.load("20200101-000000-dev-0000") is None


def test_the_tail_of_a_log_is_its_last_lines(store):
    job = a_job()
    store.save(job)
    store.log_path(job["id"]).write_text(
        "".join(f"line {number}\n" for number in range(500)), encoding="utf-8")

    assert store.tail(job["id"], 3) == ["line 497", "line 498", "line 499"]
    assert len(store.tail(job["id"])) == deploys.TAIL_LINES
    assert store.tail("20200101-000000-dev-0000") == []


def test_a_cancel_is_a_file_beside_the_job(store):
    job = a_job()
    store.save(job)

    assert not store.cancelled(job["id"])
    store.cancel(job["id"], "panel")
    assert store.cancelled(job["id"])


def test_the_audit_log_is_appended(store):
    store.audit("requested", actor="panel", at=10, job="a", target="dev")
    store.audit("finished", actor="runner", at=20, job="a", state="succeeded")

    lines = (store.directory / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert [entry["action"] for entry in store.audited()] == ["requested", "finished"]
    assert store.audited()[0] == {"at": "1970-01-01T00:00:10Z", "actor": "panel",
                                  "action": "requested", "job": "a", "target": "dev"}


def test_what_the_runner_publishes_is_what_the_panel_reads(store):
    assert store.targets() is None and store.refs() is None

    targets, _ci = deploys.parse_targets(a_file())
    store.publish(targets, at=10)
    store.publish_refs({"branches": [{"name": "main", "commit": "b" * 40}]})

    shown = store.targets()
    assert shown["published_at"] == "1970-01-01T00:00:10Z"
    assert sorted(shown["targets"]) == ["dev", "live"]
    assert shown["targets"]["live"]["protected"] is True
    assert store.refs()["branches"][0]["name"] == "main"
    # And a request validates against exactly that.
    assert deploys.request(shown["targets"], target="dev", ref="main",
                           actor="panel")["target"] == "dev"


def test_a_target_of_its_own_may_add_an_overlay_a_profile_and_a_slice():
    """A night trial beside the live deployment: the stack, its own model
    server from `compose.local.yml`, and one cgroup slice that bounds every
    container of it, Sandboxes included."""
    targets, _ci = deploys.parse_targets(a_file(dev={
        "overlays": ["compose.local.yml"], "profiles": ["model"],
        "slice": "tomsquad-dev.slice"}))
    dev = targets["dev"]
    assert dev.overlays == ("compose.local.yml",)
    assert dev.profiles == ("model",)
    assert dev.slice == "tomsquad-dev.slice"
    assert targets["live"].overlays == () and targets["live"].slice == ""
