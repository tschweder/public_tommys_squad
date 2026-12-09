"""agentctl/images.py — content-addressed image identities.

`docker compose build` tags whatever the previous build left behind, and this
deployment's images carry fixed tags: ``tomsquad-worker-base:1``, the application
image, each project's overlay. A fixed tag says nothing about *which source* it was
built from, so two builds of different sources can share one name — and the release's
manifest of digests is only worth keeping if the name a release records is the
identity of the inputs it was built from.

So each image also gets a **content address**: the sha256 of its build inputs,
shortened, appended to the fixed tag. ``tomsquad-worker-base:1-<address>`` and
``tomsquad-worker-base:1`` name the same build, and the address is what tells two
builds apart.

Three rules this module keeps:

- **The address is a pure function of bytes.** The Dockerfile's bytes, every file
  in the context (its relative path and its bytes, in a fixed order), and whatever
  ``extra`` inputs the caller names. No timestamp, no build counter, no model.
- **The context is what the daemon sees**, so a file outside it cannot change the
  image and must not change the address. ``extra`` exists for the one case where a
  Dockerfile reaches out — the application image COPYs ``docker/app/requirements.txt``
  from beside its context — and naming the file is how a caller makes it count.
- **The fixed tags stay the names people type.** This module adds an address; it
  renames nothing and removes nothing.

Nothing here builds an image except :func:`ensure`, and that builds only when the
addressed tag is absent — so a rebuild with nothing changed is one ``docker image
inspect``, one re-tag of the fixed name and no build. A per-target file lock makes
two processes contend rather than build the same address at once.
"""

from __future__ import annotations

import fcntl
import hashlib
import subprocess
import tempfile
from pathlib import Path

from . import debuglog

COMPONENT = "images"

REPO_ROOT = Path(__file__).resolve().parent.parent

#: How much of the sha256 an address keeps. 16 hex characters is 64 bits: the
#: chance of two builds of this repository colliding is not a risk worth a longer
#: name to read, and the fixed tag carries the meaning either way.
ADDRESS_LENGTH = 16

#: The images the gate's own services build, which a release never answers for
#: (the release's ``NOT_RELEASED`` covers the same services from the manifest's side).
NOT_ADDRESSED = frozenset({"app-deps", "browser", "searxng"})

#: The images this deployment builds, as ``(name, Dockerfile, context, extra)``.
#: ``extra`` names a file a Dockerfile reaches outside its own context, which is
#: part of the inputs all the same.
def _inputs() -> dict[str, tuple[Path, Path, tuple[Path, ...]]]:
    return {
        "base": (REPO_ROOT / "docker" / "worker" / "Dockerfile.base",
                 REPO_ROOT / "docker" / "worker", ()),
        "app": (REPO_ROOT / "docker" / "app" / "Dockerfile",
                REPO_ROOT / "docker" / "app",
                (REPO_ROOT / "docker" / "app" / "requirements.txt",)),
        "check": (REPO_ROOT / "docker" / "app" / "Dockerfile",
                  REPO_ROOT / "docker" / "app",
                  (REPO_ROOT / "docker" / "app" / "requirements.txt",)),
    }


class ImageError(RuntimeError):
    """A build whose inputs cannot be read, or a build that failed."""


def address(dockerfile, context, *, extra=()) -> str:
    """The content address of one Dockerfile and its context.

    The digest covers, in a fixed order: the Dockerfile's bytes, every regular file
    in the context under its path relative to the context, and each ``extra`` file
    under its own name. A directory entry contributes nothing by itself — only its
    files do — and a path is written with ``/`` so the same tree hashes the same
    wherever it is checked out.
    """
    dockerfile, context = Path(dockerfile), Path(context)
    try:
        parts = [f"D:{dockerfile.name}\0".encode(), dockerfile.read_bytes()]
        for path in _context_files(context):
            parts.append(f"F:{path.relative_to(context).as_posix()}\0".encode())
            parts.append(path.read_bytes())
        for path in extra:
            path = Path(path)
            parts.append(f"E:{path.name}\0".encode())
            parts.append(path.read_bytes())
    except OSError as error:
        raise ImageError(f"cannot read the build inputs: {error}") from error
    return hashlib.sha256(b"".join(parts)).hexdigest()[:ADDRESS_LENGTH]


def _context_files(context: Path) -> list[Path]:
    """Every regular file in the context, sorted by its path.

    Sorted so the digest does not depend on the order a filesystem happens to
    return; symlinks and device files are skipped because the daemon is refused
    them too (the rule for a Sandbox's contents, applied to a build context).
    """
    found = [path for path in context.rglob("*") if path.is_file()
             and not path.is_symlink()]
    return sorted(found, key=lambda path: path.relative_to(context).as_posix())


def tagged(tag: str, address: str) -> str:
    """The address tag a build produces: ``<fixed tag>-<address>``.

    The fixed tag is kept whole at its front, so ``tomsquad-worker-base:1`` and
    ``tomsquad-worker-base:1-<address>`` read as one family and a person who knows
    the first can find the second.
    """
    return f"{tag}-{address}"


def overlay_address(slug: str, overlay, *, base_address: str) -> str:
    """The content address of one project's Worker overlay.

    An overlay extends the base image, so the **base's address is one of its
    inputs**: an overlay over a new base is a new image even when its own bytes did
    not move, which is the fact a fixed overlay tag cannot state.
    """
    overlay = Path(overlay)
    try:
        body = overlay.read_bytes()
    except OSError as error:
        raise ImageError(f"cannot read the project overlay {overlay}: {error}") from error
    digest = hashlib.sha256()
    digest.update(f"O:{slug}\0".encode())
    digest.update(f"B:{base_address}\0".encode())
    digest.update(body)
    return digest.hexdigest()[:ADDRESS_LENGTH]


def addresses() -> dict[str, str]:
    """Which identity each image this deployment builds has.

    The one function that answers it: the release manifest, the builder's
    base image and the compose file's tags all read their answers here rather than
    computing an address of their own.
    """
    return {name: address(dockerfile, context, extra=extra)
            for name, (dockerfile, context, extra) in _inputs().items()}


def base_address() -> str:
    """The base image's own address — the one a project overlay extends.

    Resolving an overlay happens **inside the application image**, which carries
    ``docker/worker/`` and not ``docker/app/``; asking :func:`addresses` there
    would read an input the running image does not hold, and every overlay
    project's loop would die before it could claim. The answer is still
    :func:`address`'s, over the base's own entry.
    """
    dockerfile, context, extra = _inputs()["base"]
    return address(dockerfile, context, extra=extra)


def _lock_path(target: str) -> Path:
    """The one lock file a content-addressed tag is serialised by.

    The name is derived from the target so two callers for different addresses do
    not queue behind each other; every character that is not safe in a file name is
    replaced, which keeps one target one file.
    """
    safe = "".join(char if char.isalnum() or char in "-._" else "_" for char in target)
    return Path(tempfile.gettempdir()) / f"tomsquad-image-{safe}.lock"


def ensure(tag: str, dockerfile, context, *, extra=(), build=None,
           network=None) -> str:
    """Build the addressed image unless the daemon already has it; return its tag.

    ``tag`` is the fixed tag a person knows; the build produces
    :func:`tagged` from it and the address computed over the same inputs. So a
    rebuild with nothing changed finds the image and runs no build at all, and a
    change anywhere in the inputs produces a new tag and one build.

    A hit is not "nothing to do": the fixed tag may have been pruned while the
    addressed tag survived, and ``docker create`` resolves the fixed name. So the
    fixed tag is re-applied on a hit as well as after a build.

    Inspect, build and tag all run under one cross-process ``flock`` on the
    target's own lock file: a second caller — in this process or another — waits
    and then finds the image its neighbour just built, instead of the daemon
    refusing a second build of the same tag (``AlreadyExists``). A fresh file
    descriptor per call is what makes two threads contend; a cached one would not.

    ``build`` is the runner, so a test hands in its own and no daemon is touched.
    ``network`` is the build's own (``none`` for a project that runs offline):
    a build that would fetch a package then fails, naming it.
    """
    run = subprocess.run if build is None else build
    name = address(dockerfile, context, extra=extra)
    target = tagged(tag, name)
    with open(_lock_path(target), "a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            if run(["docker", "image", "inspect", target],
                   capture_output=True).returncode == 0:
                # The fixed tag keeps naming the same build, so nothing that
                # resolves it breaks — and a pruned fixed tag is restored here.
                run(["docker", "tag", target, tag], capture_output=True)
                return target
            proc = run(["docker", "build",
                        *(["--network", network] if network else []),
                        "-f", str(dockerfile), "-t", target,
                        str(context)], capture_output=True)
            if getattr(proc, "returncode", 1) != 0:
                stderr = getattr(proc, "stderr", b"") or b""
                tail = stderr.decode(errors="replace").strip().splitlines()[-5:]
                raise ImageError(f"docker build {target} failed: {' | '.join(tail)}")
            # The fixed tag keeps naming the same build, so nothing that resolves
            # it breaks.
            run(["docker", "tag", target, tag], capture_output=True)
            debuglog.emit(COMPONENT, "image.built", tag=target, address=name)
            return target
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
