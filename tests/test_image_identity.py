"""tests/test_image_identity.py — content-addressed image identities.

`docker compose build` tags whatever the previous build left behind, and this
deployment's images carry fixed tags (`tomsquad-worker-base:1`, the application
image, each project's overlay). A manifest of digests is only meaningful if
two builds of the same source produce the same identity and two builds of different
sources cannot share one.

So each image gets a **content address**: the sha256 of its build inputs — the
Dockerfile, everything in its context, and the extra inputs a Dockerfile copies in
from outside it (the application image's `requirements.txt`) — shortened to a hex
prefix and appended to the tag.

Four properties hold this file together:

- **The address is a pure function of bytes.** No timestamp, no build counter, no
  model: two calls over the same inputs agree, and a one-byte change anywhere in
  them changes the answer.
- **A file outside the context does not count.** The daemon never sees it, so it
  cannot change the image; an address that moved for it would rebuild for nothing.
- **An overlay cannot keep its identity when its base moves.** A project's overlay
  extends the base, so its address includes the base's own address.
- **The fixed tags still resolve.** `tomsquad-worker-base:1` and every service's
  current image keep working, so no `docker compose build` changes meaning.
"""

from __future__ import annotations

import re
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import images, sandbox  # noqa: E402

COMPOSE = REPO / "docker-compose.yml"


# --- a small tree the addresses can be computed over -------------------------------


@pytest.fixture
def tree(tmp_path):
    """A build context: a Dockerfile and two files beside it."""
    root = tmp_path / "ctx"
    root.mkdir()
    (root / "Dockerfile").write_text("FROM scratch\nCOPY a.txt /a\n", encoding="utf-8")
    (root / "a.txt").write_text("alpha\n", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "nested" / "b.txt").write_text("beta\n", encoding="utf-8")
    return root


# --- 1. the address is a pure function of the inputs -------------------------------


def test_the_same_inputs_give_the_same_address(tree):
    assert images.address(tree / "Dockerfile", tree) == \
        images.address(tree / "Dockerfile", tree)


def test_one_byte_of_the_dockerfile_changes_the_address(tree):
    before = images.address(tree / "Dockerfile", tree)
    (tree / "Dockerfile").write_text("FROM scratch\nCOPY a.txt /a\n# x\n",
                                     encoding="utf-8")

    assert images.address(tree / "Dockerfile", tree) != before


def test_one_byte_of_a_context_file_changes_the_address(tree):
    before = images.address(tree / "Dockerfile", tree)
    (tree / "nested" / "b.txt").write_text("beta\n", encoding="utf-8")

    assert images.address(tree / "Dockerfile", tree) == before, \
        "rewriting a file with the same bytes is not a change"
    (tree / "nested" / "b.txt").write_text("gamma\n", encoding="utf-8")
    assert images.address(tree / "Dockerfile", tree) != before


def test_a_file_added_to_the_context_changes_the_address(tree):
    before = images.address(tree / "Dockerfile", tree)
    (tree / "c.txt").write_text("delta\n", encoding="utf-8")

    assert images.address(tree / "Dockerfile", tree) != before


def test_a_file_outside_the_context_does_not_change_the_address(tree, tmp_path):
    """The daemon never sees it, so it cannot change the image; an address that
    moved for it would rebuild for nothing."""
    before = images.address(tree / "Dockerfile", tree)
    (tmp_path / "outside.txt").write_text("not in the context\n", encoding="utf-8")

    assert images.address(tree / "Dockerfile", tree) == before


def test_an_extra_input_changes_the_address(tree, tmp_path):
    """The application image COPYs ``requirements.txt`` from outside its context;
    `extra` is how that file counts."""
    extra = tmp_path / "requirements.txt"
    extra.write_text("psycopg==3\n", encoding="utf-8")
    before = images.address(tree / "Dockerfile", tree, extra=(extra,))

    extra.write_text("psycopg==4\n", encoding="utf-8")

    assert images.address(tree / "Dockerfile", tree, extra=(extra,)) != before


def test_the_address_is_a_short_hex_prefix_and_the_tag_keeps_the_fixed_one():
    """A tag is `<fixed>:<address>`: the fixed tag is still the name a person types,
    and the address is what tells two builds apart."""
    address = images.address(REPO / "docker" / "worker" / "Dockerfile.base",
                             REPO / "docker" / "worker")

    assert re.fullmatch(r"[0-9a-f]{16}", address), address
    tag = images.tagged("tomsquad-worker-base:1", address)
    assert tag == f"tomsquad-worker-base:1-{address}", tag


# --- 2. the base image and the overlays --------------------------------------------


def test_the_base_image_is_addressed_and_its_fixed_tag_is_still_its_name():
    every = images.addresses()

    assert "base" in every
    assert re.fullmatch(r"[0-9a-f]{16}", every["base"])
    # The name every Worker's image and every overlay's FROM still uses.
    assert sandbox.BASE_IMAGE == "tomsquad-worker-base:1"


def test_the_base_address_is_the_base_entry_and_nothing_else():
    """A project overlay extends the base, so resolving one needs the base's
    address alone — not the application's and not the check tier's."""
    assert images.base_address() == images.addresses()["base"]


def test_an_overlay_resolves_without_the_application_images_inputs(monkeypatch):
    """The builder runs *inside* the application image, which carries no
    ``docker/app/``. Resolving an overlay must read the base's inputs only; a
    lookup that reads ``addresses()`` dies there, and every overlay project's
    loop dies with it before it can claim a Task."""

    def missing():
        raise images.ImageError(
            "cannot read the build inputs: [Errno 2] No such file or directory:"
            " '/srv/docker/app/Dockerfile'")

    monkeypatch.setattr(images, "addresses", missing)

    overlay = "docker/worker/overlays/example.Dockerfile"
    tag = sandbox.image_for({"slug": "pluggy-733", "worker_image": overlay})

    expected = images.overlay_address(
        "pluggy-733", REPO / overlay, base_address=images.base_address())
    assert tag == f"tomsquad-worker-pluggy-733:{expected}", tag


def test_an_overlay_cannot_keep_its_identity_when_the_base_moves(tmp_path):
    """A project's overlay extends the base, so the base's address is one of its
    inputs. Two overlays over different bases are different images even when their
    own bytes are identical."""
    overlay = tmp_path / "overlay.Dockerfile"
    overlay.write_text("FROM tomsquad-worker-base:1\nRUN true\n", encoding="utf-8")

    one = images.overlay_address("a-case", overlay, base_address="0" * 16)
    two = images.overlay_address("a-case", overlay, base_address="1" * 16)

    assert one != two
    # The project's own name is an input too, so two projects with identical
    # overlays over one base are still two images.
    assert images.overlay_address("other-case", overlay, base_address="0" * 16) != one


def test_two_overlays_over_one_base_differ_by_their_own_bytes(tmp_path):
    one, two = tmp_path / "one.Dockerfile", tmp_path / "two.Dockerfile"
    one.write_text("FROM tomsquad-worker-base:1\nRUN true\n", encoding="utf-8")
    two.write_text("FROM tomsquad-worker-base:1\nRUN false\n", encoding="utf-8")

    assert images.overlay_address("case", one, base_address="0" * 16) != \
        images.overlay_address("case", two, base_address="0" * 16)


# --- 3. every image the deployment builds has an address ---------------------------


def test_addresses_names_the_base_the_application_and_the_check_tier():
    every = images.addresses()

    assert {"base", "app", "check"} <= set(every), every


def test_every_dockerfile_the_compose_file_builds_has_an_address():
    """A new Dockerfile added to the compose file without an address fails here: the
    manifest a release writes could not name its bytes.

    Asked of the **Dockerfiles** rather than the service names, because several
    services build the same image — `panel`, `builder`, `tph` and the rest all build
    `docker/app/Dockerfile` — and one address covers them all.
    """
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    built = {service["build"].get("dockerfile", "Dockerfile")
             for name, service in data["services"].items()
             if isinstance(service.get("build"), dict) and name not in images.NOT_ADDRESSED}
    addressed = {str(dockerfile.relative_to(REPO)).replace("\\", "/")
                 for dockerfile, _context, _extra in images._inputs().values()}

    assert built, "the compose file builds something"
    for dockerfile in built:
        assert dockerfile in addressed, \
            f"{dockerfile} builds from this tree and has no address"


# --- 4. ensure_image builds only when the addressed image is absent -----------------


def test_ensure_image_runs_no_build_when_the_addressed_image_is_present(monkeypatch):
    """The argv is what is asserted, never a real daemon: a second call with
    nothing changed must run no build at all."""
    seen = []

    class Present:
        returncode = 0

    def run(argv, **kwargs):
        seen.append(argv)
        return Present()

    monkeypatch.setattr(images.subprocess, "run", run)

    images.ensure(sandbox.BASE_IMAGE, REPO / "docker" / "worker" / "Dockerfile.base",
                  REPO / "docker" / "worker")

    assert not [argv for argv in seen if argv[:2] == ["docker", "build"]], seen


def test_ensure_image_builds_the_addressed_tag_when_it_is_absent(monkeypatch):
    seen = []

    class Result:
        def __init__(self, returncode=0):
            self.returncode = returncode
            self.stderr = b""
            self.stdout = b""

    def run(argv, **kwargs):
        seen.append(argv)
        return Result(1 if argv[:2] == ["docker", "image"] else 0)

    monkeypatch.setattr(images.subprocess, "run", run)

    address = images.address(REPO / "docker" / "worker" / "Dockerfile.base",
                             REPO / "docker" / "worker")
    images.ensure(sandbox.BASE_IMAGE, REPO / "docker" / "worker" / "Dockerfile.base",
                  REPO / "docker" / "worker")

    builds = [argv for argv in seen if argv[:2] == ["docker", "build"]]
    assert len(builds) == 1, seen
    assert f"tomsquad-worker-base:1-{address}" in builds[0], builds[0]


# --- 5. one serialised build per content address ----------------------------------


class _Completed:
    """The slice of ``subprocess.CompletedProcess`` a fake runner answers with."""

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Daemon:
    """A thread-safe stand-in for the Docker daemon: it tracks tags, not images.

    ``docker image inspect TAG`` answers present only for a tag this daemon has
    built or tagged, ``docker build -f … -t TAG …`` records a build and marks TAG
    present, and ``docker tag A B`` marks B. The inspect delay is spent *outside*
    the state lock, so two callers with no lock between them both read their
    (absent) answer before either build can land — the interleaving the race needs,
    made deterministic. Every recorded argv is copied, so a caller cannot mutate
    what the test asserts.
    """

    def __init__(self, inspect_delay=0.0):
        self._lock = threading.Lock()
        self._present = set()
        self._calls = []
        self._inspect_delay = inspect_delay

    def mark_present(self, *tags):
        with self._lock:
            self._present.update(tags)

    def has(self, tag):
        with self._lock:
            return tag in self._present

    def calls(self, verb):
        with self._lock:
            return [argv for argv in self._calls if argv[:len(verb)] == list(verb)]

    def run(self, argv, **kwargs):
        argv = list(argv)
        with self._lock:
            self._calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            with self._lock:
                present = argv[3] in self._present
            # Outside the lock: both contenders may inspect before either builds.
            time.sleep(self._inspect_delay)
            return _Completed(0 if present else 1)
        if argv[:2] == ["docker", "build"]:
            target = argv[argv.index("-t") + 1]
            with self._lock:
                self._present.add(target)
            return _Completed(0)
        if argv[:2] == ["docker", "tag"]:
            with self._lock:
                self._present.add(argv[3])
            return _Completed(0)
        raise AssertionError(f"the fake daemon was handed an argv it does not model: {argv}")


def _under_repo(path):
    """A path a caller passed, absolute or repository-relative, as an absolute one."""
    path = Path(path)
    return path if path.is_absolute() else REPO / path


def test_two_contending_ensures_build_once(monkeypatch, tree):
    """Two callers for one content address build it exactly once.

    The daemon refuses a second build of a tag that already exists
    (``AlreadyExists``), and a caller told a tag is present before it exists
    creates a container from an image the daemon does not have — the two symptoms
    the parallel gate measured on 2026-11-08. Whoever arrives second must find the
    tag its neighbour just built, so the build is serialised per content address.
    """
    daemon = _Daemon(inspect_delay=0.25)
    monkeypatch.setattr(images.subprocess, "run", daemon.run)

    tag = f"tomsquad-test-contended:{uuid.uuid4().hex[:8]}"

    start = threading.Barrier(2)
    results, errors = [], []

    def ensure():
        start.wait(timeout=30)
        try:
            results.append(images.ensure(tag, tree / "Dockerfile", tree))
        except BaseException as error:  # reported below, never swallowed
            errors.append(error)

    threads = [threading.Thread(target=ensure, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads), "a contending ensure hung"
    assert errors == [], errors
    builds = daemon.calls(["docker", "build"])
    assert len(builds) == 1, f"two contending ensures ran {len(builds)} builds: {builds}"
    assert len(results) == 2, results
    assert results[0] == results[1], results


def test_a_hit_still_tags_the_fixed_name(monkeypatch, tree):
    """An image the daemon already has must still restore the fixed tag.

    The prune can remove ``tomsquad-worker-base:1`` while its addressed tag
    survives; a caller that resolves the fixed name — ``docker create`` does —
    then names an image the daemon does not have (measured 2026-11-08). So a hit
    is not "nothing to do": it is ``docker tag <addressed> <fixed>`` and no build.
    """
    daemon = _Daemon()
    tag = f"tomsquad-test-hit:{uuid.uuid4().hex[:8]}"
    addressed = images.tagged(tag, images.address(tree / "Dockerfile", tree))
    daemon.mark_present(addressed)
    monkeypatch.setattr(images.subprocess, "run", daemon.run)

    result = images.ensure(tag, tree / "Dockerfile", tree)

    assert result == addressed, result
    assert not daemon.calls(["docker", "build"]), "a present image needs no build"
    assert ["docker", "tag", addressed, tag] in daemon.calls(["docker", "tag"]), \
        "a hit left the fixed tag absent, so a caller resolving it fails"
    assert daemon.has(tag), f"{tag} does not name the image the caller was given"


def test_ensure_base_image_uses_the_worker_context(monkeypatch):
    """The base image has one seam, and its context is ``docker/worker``.

    Production builds the base from ``docker/worker``; a fixture that passes the
    whole live checkout instead makes the content address move with ``.git``,
    ``.venv`` and logs, so two workers on one checkout compute the *same* address
    and both build it. One helper, one context — never ``REPO``.
    """
    calls = []

    def record(tag, dockerfile, context, *, extra=()):
        calls.append((tag, dockerfile, context, tuple(extra)))
        return f"{tag}-recorded"

    monkeypatch.setattr(sandbox, "ensure_image", record)

    sandbox.ensure_base_image()

    assert len(calls) == 1, calls
    tag, dockerfile, context, extra = calls[0]
    worker = REPO / "docker" / "worker"
    assert tag == sandbox.BASE_IMAGE, tag
    assert _under_repo(dockerfile) == worker / "Dockerfile.base", dockerfile
    assert _under_repo(context) == worker, context
    assert _under_repo(context) != REPO, "the base is built over the whole checkout"
    assert extra == (), extra
