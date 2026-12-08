"""planner_panel/routes/evidence.py — a Task's Evidence Packages, read.

Every Task Execution leaves a package (``agentctl/evidence.py``), and the
panel is where a human finds it. Three read-only routes:

- ``GET /api/evidence/<task>`` — the Task's packages, oldest execution first:
  each one's epoch, whether it is sealed, how the execution ended, its root and
  whether it is signed, with the command that checks one.
- ``GET /api/evidence/<task>/<epoch>/manifest`` — one manifest, as sealed.
- ``GET /api/evidence/<task>/<epoch>/package.tar.gz`` — the whole package as
  one archive: what a human takes to another machine and runs ``verify`` on.

``?proof=<n>`` on the last two names the package of the merge queue's n-th
proof of that execution on a later default branch (``agentctl/reprove.py``).

A package is named by its Task and its epoch, never by a path, so nothing
outside the evidence root can be asked for; the Task's project is read from the
queue, which is the only thing the database is used for here. The panel
verifies nothing itself: a verdict that comes from the deployment that wrote
the package is not the one a package is for.
"""

from __future__ import annotations

from agentctl import debuglog, evidence, queue

from ..app import Response

COMPONENT = "panel"

#: The command a reader runs, as the panel names it.
VERIFY = "scripts/verify.sh <package> --repo <repository> --root <root>"

ARCHIVE_HEADERS = {"Content-Type": "application/gzip",
                   "X-Content-Type-Options": "nosniff"}


def for_task(connection, task_id) -> list | None:
    """The packages of one Task, or None when the queue holds no such Task."""
    row = queue.task(connection, task_id)
    if row is None:
        return None
    return evidence.packages(project=row["project_id"], task=task_id)


def _refusal(message: str, status: int) -> Response:
    return Response.json({"ok": False, "error": message}, status)


def _list_handler(deps):
    def handle(request) -> Response:
        task_id = request.params["task"]
        with deps.db() as connection:
            packages = for_task(connection, task_id)
        if packages is None:
            return _refusal(f"Task {task_id} not found", 404)
        debuglog.emit(COMPONENT, "panel.evidence_list", task=task_id,
                      packages=len(packages))
        return Response.json({"packages": packages, "verify": VERIFY})

    return handle


def _directory(deps, request):
    """The sealed package a request names, or None."""
    task_id, epoch = request.params["task"], request.params["epoch"]
    with deps.db() as connection:
        row = queue.task(connection, task_id)
    if row is None:
        return None
    # `?proof=<n>` names the merge queue's n-th proof of that execution.
    try:
        proof = int(request.query.get("proof") or 0)
    except ValueError:
        return None
    if not 0 <= proof <= 10_000:
        return None
    directory = evidence.package_dir(row["project_id"], task_id, epoch, proof)
    return directory if (directory / evidence.MANIFEST).is_file() else None


def _manifest_handler(deps):
    def handle(request) -> Response:
        directory = _directory(deps, request)
        if directory is None:
            return _refusal("no sealed package for that Task and execution", 404)
        try:
            return Response.json(evidence.read_manifest(directory))
        except evidence.EvidenceError:
            return _refusal("the manifest could not be read", 404)

    return handle


def _archive_handler(deps):
    def handle(request) -> Response:
        directory = _directory(deps, request)
        if directory is None:
            return _refusal("no sealed package for that Task and execution", 404)
        try:
            body = evidence.archive(directory)
        except OSError:
            return _refusal("the package could not be read", 404)
        debuglog.emit(COMPONENT, "panel.evidence_archive",
                      task=request.params["task"], epoch=request.params["epoch"],
                      bytes=len(body))
        return Response(200, {**ARCHIVE_HEADERS, "Content-Disposition":
                              f'attachment; filename="{directory.name}.tar.gz"'},
                        body)

    return handle


def register(router, deps) -> None:
    """The three reads. Nothing here registers a write."""
    router.add("GET", "/api/evidence/<int:task>", _list_handler(deps))
    router.add("GET", "/api/evidence/<int:task>/<int:epoch>/manifest",
               _manifest_handler(deps))
    router.add("GET", "/api/evidence/<int:task>/<int:epoch>/package.tar.gz",
               _archive_handler(deps))
