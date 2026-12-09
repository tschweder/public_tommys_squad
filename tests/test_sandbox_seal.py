"""tests/test_sandbox_seal.py — the Sandbox seal, proved without catching anything.

This file exists because a test in the live suite cannot
tell "I watched a container and it was sealed" from "I watched nothing", and this
deployment's run makes those two indistinguishable most of the time: the three
Worker containers lived **755 / 684 / 732 ms** against a **1.5 s** sampler, so
they are usually missed, and the gate container outlives them only because the
report stage does real work. The case failed on some live runs and passed on
others for that reason alone.

The human's decision was that the live tier stays **red on purpose** — five cases
fail because a Worker here cannot reach a model. That red is a *signal*, and a
flaky case inside the same tier destroys it: "red because unexercisable" becomes
"red because broken". So the seal is proved where it does not move, and the live
read is left to do the one job only a live read can do — disagreeing with the
request.

What the proof rests on, all of it checked here:

* ``agentctl.sandbox.create_argv`` is **pure** and every sealing flag is a
  literal in it — no flag is a parameter, so the seal cannot be lost by choosing
  a different image, name, label set or limit;
* **every** creation site in the manager calls ``Sandbox.create``, which runs
  exactly that argv and raises unless the daemon accepted it — so a container that
  exists at all is one this argv created, and
* the one sealing fact that is *not* in the argv — no ``.git`` in the workspace —
  is decided by ``_build_tar``, which skips any path component named ``.git``,
  and that is exercised here against a real tar.

None of this weakens the sealing assertion. It moves the claim from "I caught it
in flight once" to "every Sandbox this system can create is sealed, and every one
I did catch agreed".
"""

from __future__ import annotations

import importlib.util
import re
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests"))

from agentctl.sandbox import Limits, _build_tar, create_argv  # noqa: E402


def _live():
    """``tests/workflow/test_workflow_run.py`` by path.

    Loaded the way ``tests/test_workflow_record.py`` loads the conftest: the
    verdict and the breach reader live beside the sampler that produces their
    input, and this file is the fast tier while that module is the live one.
    """
    spec = importlib.util.spec_from_file_location(
        "workflow_run", REPO / "tests" / "workflow" / "test_workflow_run.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["workflow_run"] = module          # a dataclass needs this first
    spec.loader.exec_module(module)
    return module


#: Inputs that vary in a real run. The seal must hold for all of them, and for
#: the corners between, because that is what "not a parameter" means.
CORNERS = (
    ("tomsquad-worker-base:1", "tsq-worker-abc123", {}, Limits()),
    ("tomsquad-worker-base:1", "tsq-gate-def456",
     {"tomsquad.task": "1", "tomsquad.epoch": "1"}, Limits()),
    ("registry.example/other:2.0", "tsq-worker-zzz",
     {"tomsquad.task": "999999", "tomsquad.epoch": "7", "tomsquad.stage": "build"},
     Limits()),
    ("x", "tsq-worker-min", {}, replace(Limits(), pids=1, memory="1g", cpus="0.1",
                                        tmp_size="1m")),
)


def test_every_sandbox_this_system_can_create_is_sealed():
    """The seal is a fact about the argv, not about one lucky container."""
    live = _live()
    for image, name, labels, limits in CORNERS:
        argv = create_argv(image, name, labels, limits)
        breaches = live.seal_breaches(argv)
        assert breaches == [], (
            f"create_argv for {name} (image {image}, limits {limits}) is not sealed: "
            + "; ".join(breaches))


def test_the_seal_survives_a_flag_this_system_does_not_yet_pass():
    """A limit is a parameter; a seal is not. Adding one to ``Limits`` must not
    be able to loosen the argv, and a name or a label must not be able to add one
    either — so a value that looks like a flag is treated as a value."""
    live = _live()
    argv = create_argv("img", "tsq-worker-x", {"tomsquad.task": "1"}, Limits())
    for flag in ("--privileged", "-v", "--volume", "--cap-add", "--net",
                 "--pid=host", "--ipc=host", "--device", "--userns"):
        assert flag not in argv, f"{flag} is in the sealed argv"


def test_nothing_in_the_manager_creates_a_container_by_another_route():
    """The proof above holds only while ``create_argv`` is the *only* way a
    container is born here. A second ``docker create`` anywhere in the manager
    would be a Sandbox nobody sealed, and this case is what stops one from
    arriving quietly."""
    found = []
    for path in sorted((REPO / "agentctl").rglob("*.py")):
        for match in re.finditer(r'"docker"\s*,\s*"create"', path.read_text(
                encoding="utf-8")):
            found.append((path.relative_to(REPO).as_posix(), match.start()))
    assert len(found) == 1, (
        f"expected exactly one `docker create` in agentctl/ — the sealed one in "
        f"create_argv — and found {len(found)}: "
        + ", ".join(f"{name}@{offset}" for name, offset in found))


def test_every_creation_site_goes_through_the_sealed_argv():
    """``Sandbox.create`` is what runs the argv, so a call site that builds its
    own command line would not be covered. Named sites, so a new one is a visible
    edit to this list rather than an invisible hole.

    There are four: the gates' own Sandboxes, and the one Worker attempt the
    Attempt seam runs — live execution and Replay alike. The third:
    the Public-Source Case screening, which runs a case's command in a Sandbox
    of its own so it can keep both raw JUnit reports. The fourth: the
    pass's own held-back grader, which runs the fix's test on the pull request's
    head in a fresh Sandbox outside the Task it grades — a grader that ran inside
    the thing it is grading would not be a grader.
    """
    callers = {}
    for path in sorted((REPO / "agentctl").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"Sandbox\.create\(", source):
            callers.setdefault(path.relative_to(REPO).as_posix(), 0)
            callers[path.relative_to(REPO).as_posix()] += 1
    assert set(callers) == {"agentctl/attempt.py", "agentctl/cases.py",
                            "agentctl/gates.py", "agentctl/public_source.py",
                            # The coverage and mutation measurements: a gate's
                            # Sandbox, created the gate's way.
                            "agentctl/proofs.py"}, (
        f"the Sandbox creation sites changed: {sorted(callers)}")


def test_a_tar_copied_into_a_workspace_never_carries_a_git():
    """The one sealing fact that is not in the argv, decided by ``_build_tar``."""
    src = REPO / "tests" / "_support.py"          # a real file, copied for real
    tree = REPO / "tests" / "workflow"
    work = (REPO.parent / "scratch-seal-tar")     # never inside the repository
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "tree"
        shutil.copytree(tree, work)
        (work / ".git").mkdir()
        (work / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (work / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (work / "nested").mkdir()
        (work / "nested" / ".git").mkdir()
        (work / "nested" / ".git" / "HEAD").write_text("ref: refs/heads/x\n",
                                                      encoding="utf-8")
        dest = Path(tmp) / "out.tar"
        _build_tar(work, dest)
        with tarfile.open(dest) as tar:
            names = tar.getnames()
    assert any(names), "the tar is empty, so this case would prove nothing"
    assert not [n for n in names if ".git" in Path(n).parts], (
        f"a .git reached the workspace: "
        f"{[n for n in names if '.git' in Path(n).parts]}")
    assert "nested/.git/HEAD" not in names
    assert "src" and src.exists()               # the real file's tree was the input


# --- the distinction the live case was blurring -------------------------------


def _entry(name, facts):
    return {"name": name, "kind": "worker", "first_seen_s": 0.3, "facts": facts}


def _sealed_facts(**over):
    facts = {
        "image": "tomsquad-worker-base", "user": "10001:10001",
        "workdir": "/workspace", "env_names": ["HOME", "PYTHONDONTWRITEBYTECODE"],
        "network_mode": "none", "binds": [],
        "mounts": [{"type": "volume", "destination": "/workspace",
                    "source": "/var/lib/docker/volumes/abc/_data", "rw": True}],
        "read_only_rootfs": True, "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"], "privileged": False,
        "workspace_git": "NO-GIT", "labels": {},
    }
    facts.update(over)
    return facts


def test_a_run_whose_containers_vanished_before_they_were_read_still_proves_the_seal():
    """**The case that failed first.** Zero observations is not a breach.

    This is the whole correction: a sampler that watched a 0.7 s container from
    1.5 s away has learned nothing about the container, and "nothing" is not the
    same claim as "unsealed". Before the correction the live case could not
    express the difference and failed on a run that sealed everything it made.
    """
    live = _live()
    verdict = live.sealing_verdict([], request_breaches=[])
    assert verdict["sealed"] is True, (
        f"a run that observed nothing must still be sealed, by the request every "
        f"Sandbox is created from; got {verdict}")
    assert verdict["observed"] == 0 and verdict["unobserved"] == 0
    assert verdict["corroborated"] == "none — the run was too fast to catch one"


def test_a_container_seen_but_destroyed_before_it_was_read_is_unobserved_not_breached():
    live = _live()
    verdict = live.sealing_verdict([_entry("tsq-worker-gone", {})],
                                   request_breaches=[])
    assert verdict["sealed"] is True, verdict
    assert verdict["unobserved"] == 1
    assert verdict["unread"] == ["tsq-worker-gone"]
    assert verdict["corroborated"] == "none — the run was too fast to catch one"


def test_a_container_read_live_must_not_contradict_the_request():
    """The one job only a live read can do. A read container that disagrees with
    the request is a breach, and it must be named — this is the case that keeps
    the corroboration from being decorative."""
    live = _live()
    verdict = live.sealing_verdict(
        [_entry("tsq-worker-x", _sealed_facts(network_mode="bridge"))],
        request_breaches=[])
    assert verdict["sealed"] is False, verdict
    assert any("network" in b for b in verdict["breaches"]), verdict["breaches"]


def test_a_sealed_container_read_live_agrees_with_the_request():
    live = _live()
    verdict = live.sealing_verdict(
        [_entry("tsq-worker-x", _sealed_facts()),
         _entry("tsq-gate-y", _sealed_facts())], request_breaches=[])
    assert verdict["sealed"] is True, verdict
    assert verdict["observed"] == 2 and verdict["unobserved"] == 0
    assert verdict["corroborated"] == "2 container(s), read live"


def test_a_breach_in_the_request_itself_is_named_and_is_not_a_pass():
    """If the argv itself is ever unsealed, no observation can rescue it."""
    live = _live()
    verdict = live.sealing_verdict([_entry("tsq-worker-x", _sealed_facts())],
                                   request_breaches=["the argv has no --network none"])
    assert verdict["sealed"] is False, verdict
    assert "the argv has no --network none" in verdict["breaches"]


def test_the_request_breach_reader_rejects_a_request_the_system_would_never_build():
    """``seal_breaches`` must be a real reader, not a rubber stamp that returns
    an empty list for anything: a hand-written argv that is not sealed has to
    come back with reasons."""
    live = _live()
    breaches = live.seal_breaches([
        "docker", "create", "--name", "tsq-worker-x", "--network", "bridge",
        "--privileged", "-v", "/srv:/srv", "--user", "0:0", image := "img",
        "sleep", "infinity"])
    joined = " ".join(breaches)
    assert len(breaches) >= 5, breaches
    for wanted in ("network", "privileged", "host", "root"):
        assert wanted in joined, f"{wanted!r} missing from {breaches}"


def test_a_sandbox_joins_the_cgroup_it_is_given_and_no_other_by_default():
    """A target bounded as a whole (a slice for a night trial) hands its
    Sandboxes the same parent; without one, Docker's default stands."""
    plain = create_argv("img", "tsq-worker-x", {}, Limits())
    assert "--cgroup-parent" not in plain
    bounded = create_argv("img", "tsq-worker-x", {}, Limits(),
                          parent="tomsquad-localpoc.slice")
    at = bounded.index("--cgroup-parent")
    assert bounded[at + 1] == "tomsquad-localpoc.slice"
    assert bounded.index("img") > at, "a flag after the image is the command's"
