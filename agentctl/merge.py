"""agentctl/merge.py — the human's merge tool and its guard.

No agent merges. `agentctl merge <project> <number>` is the human's
own tool, run with the human's own Forgejo token, and this module holds the
**only merge request in this code base**. The Forgejo client the builder uses
has no merge method, and never gains one.

The guard is the second layer behind Forgejo's branch protection. Before
this module sends anything it refuses:

- a pull request that is not open, or that is a draft — by Forgejo's ``draft``
  field or by the ``WIP:``/``[WIP]`` title prefix a Failure Report's draft pull
  request carries;
- a pull request that is not a Task's of this project — the queue is the
  authority, and this tool merges Task pull requests only;
- a diff that touches ``sorry/`` — a Failure Report cannot leak into a target
  project's main line;
- a frozen test file whose bytes at the pull request's head are missing or whose
  sha256 differs from the hash the queue recorded for the Task's latest
  execution.

The frozen set comes from the queue's insert-only record, never from the pull
request's body: the body is text anyone with push access can edit, so a
``Frozen:`` line in it decides nothing.

This module emits ``merge.refused`` (number, reason) and ``merge.merged``
(number, head sha). The token is never an event field, a log line or an
argument.

Every merge is the human's own action for one pull request, after reading it.
Nothing here walks a plan, a list or a queue of pull requests and merges them:
the one function that merges takes one number.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import urllib.error
import urllib.request

from . import debuglog, forgejo, queue

COMPONENT = "merge"

# The one merge request of this code base. It is built and sent from
# this module, with the human's token, and nowhere else.
_MERGE_ROUTE = "/api/v1/repos/{owner}/{repo}/pulls/{number}/merge"
_MERGE_TIMEOUT = 30


class MergeRefused(Exception):
    """A refusal is a verdict, not a crash: the message names the pull request
    and the reason, and nothing was merged."""


class ForgeBusy(MergeRefused):
    """A refusal that may pass by itself: the forge answered HTTP 405 — what
    Forgejo says while it re-checks a pull request's mergeability, right after
    another merge — or could not be reached. :func:`merge` still sent nothing
    more than one request; whoever named the pull request may ask again, after
    reading whether it is merged."""


def _field(project, name):
    """One attribute of a project, whether it is a mapping or an object."""
    if isinstance(project, dict):
        return project.get(name)
    return getattr(project, name, None)


def _task_of_pull(conn, slug, number):
    """``(task id, claim epoch)`` of the Task whose pull request is ``number``.

    The Task's latest execution is the one its current claim epoch names, and
    that is the execution whose frozen record the guard compares against.
    None when no Task of this project owns the pull request.
    """
    row = conn.execute(
        """
        SELECT t.id, t.claim_epoch
        FROM tasks t JOIN projects p ON p.id = t.project_id
        WHERE p.slug = %s AND t.pr_number = %s
        ORDER BY t.id DESC
        LIMIT 1
        """,
        (slug, number),
    ).fetchone()
    conn.commit()
    return None if row is None else (row[0], row[1])


def _is_draft(pull: dict) -> bool:
    """A draft is Forgejo's field or the prefix a Failure Report's title carries:
    `agentctl merge` refuses drafts, so a failure pull request
    cannot be merged by any route."""
    if pull.get("draft"):
        return True
    title = (pull.get("title") or "").lstrip()
    return title.startswith("WIP:") or title.startswith("[WIP]")


def _head_sha(pull: dict, number: int) -> str:
    """The commit the frozen files are compared at — the pull request's head."""
    head = ((pull.get("head") or {}).get("sha") or "").strip()
    if not head:
        raise MergeRefused(
            f"pull #{number} names no head commit — the frozen test files "
            f"cannot be compared with the queue's record"
        )
    return head


def guard(conn, forge, project, number) -> dict:
    """Run every refusal, then return the pull request. Raises MergeRefused.

    It reads the pull request, its diff and the frozen files' bytes at its head,
    and compares the frozen set with the queue's record. Nothing is merged here:
    the caller merges only after this returned.
    """
    slug = _field(project, "slug")
    owner = _field(project, "owner")
    repo = _field(project, "repo")

    pull = forge.get_pull(owner, repo, number)

    state = (pull or {}).get("state")
    if state != "open":
        raise MergeRefused(
            f"pull #{number} is {state or 'unknown'}, not open — there is "
            f"nothing to merge"
        )
    if _is_draft(pull):
        raise MergeRefused(
            f"pull #{number} is a draft — a failure pull request cannot be "
            f"merged by any route; close it instead"
        )

    owned = _task_of_pull(conn, slug, number)
    if owned is None:
        raise MergeRefused(
            f"pull #{number} is not a Task pull request of {slug} — this tool "
            f"merges Task pull requests only"
        )
    task_id, epoch = owned

    files = forge.pull_files(owner, repo, number) or []
    changed = [entry.get("filename") or "" for entry in files]
    sorry = [path for path in changed if path == "sorry" or path.startswith("sorry/")]
    if sorry:
        raise MergeRefused(
            f"pull #{number} touches sorry/: {', '.join(sorted(sorry))} — a "
            f"Failure Report cannot leak into the main line"
        )

    frozen = queue.frozen(conn, task_id, epoch)
    if frozen:
        head = _head_sha(pull, number)
        for path, recorded in sorted(frozen.items()):
            content = forge.file_at(owner, repo, path, head)
            if content is None:
                raise MergeRefused(
                    f"pull #{number} is missing the frozen test file {path} at "
                    f"{head} — the frozen set is immutable"
                )
            if hashlib.sha256(content).hexdigest() != recorded:
                raise MergeRefused(
                    f"pull #{number} changes the frozen test file {path} — its "
                    f"content at {head} differs from the queue's record"
                )

    return pull


def merge(conn, forge, project, number, *, token) -> dict:
    """Guard, then send the human's one merge request. Raises MergeRefused.

    ``token`` is the human's own Forgejo token, supplied by the person running
    the tool. This tool never reads the bot's token: the bot cannot merge, and
    the human's tool is not a way around that.
    """
    try:
        try:
            pull = guard(conn, forge, project, number)
        except forgejo.ApiError as error:
            raise _unread(number, error) from None
    except MergeRefused as refused:
        _refused(number, str(refused))
        raise

    owner = _field(project, "owner")
    repo = _field(project, "repo")
    try:
        _merge_request(forge, owner, repo, number, token)
    except MergeRefused as refused:
        _refused(number, str(refused))
        raise

    head = (pull.get("head") or {}).get("sha")
    debuglog.emit(COMPONENT, "merge.merged", number=number, head_sha=head)
    return pull


def _refused(number, reason) -> None:
    debuglog.emit(COMPONENT, "merge.refused", number=number, reason=reason)


def _merge_request(forge, owner, repo, number, token) -> dict:
    """**The only merge request in this code base**.

    Sent with ``urllib`` from this module, with ``Authorization: token
    <token>``. A non-2xx answer is a refusal carrying the forge's status; the
    token is never logged.
    """
    url = str(getattr(forge, "base", "")).rstrip("/") + _MERGE_ROUTE.format(
        owner=owner, repo=repo, number=number
    )
    request = urllib.request.Request(
        url, data=json.dumps({"Do": "merge"}).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"token {token}")
    try:
        with urllib.request.urlopen(request, timeout=_MERGE_TIMEOUT) as response:
            payload = response.read().decode()
    except urllib.error.HTTPError as error:
        refusal = ForgeBusy if error.code in _BUSY_STATUS else MergeRefused
        raise refusal(
            f"the forge refused the merge of pull #{number}: HTTP {error.code}"
        ) from None
    except urllib.error.URLError as error:
        raise ForgeBusy(
            f"the forge could not be reached to merge pull #{number}: "
            f"{error.reason}"
        ) from None
    except (OSError, http.client.HTTPException) as error:
        # The connection was cut before an answer came: the merge may or may
        # not have happened, so whoever goes on looks at the pull request first.
        raise ForgeBusy(
            f"the forge gave no answer to the merge of pull #{number}: "
            f"{type(error).__name__}"
        ) from None
    return json.loads(payload) if payload else {}


#: The forge answers a merge of a pull request it is still re-checking with
#: 405; a few seconds later the same merge goes through.
_BUSY_STATUS = (405,)


def _unread(number, error) -> MergeRefused:
    """A forge read of the guard that failed: busy when no connection was made,
    a refusal when the forge answered with an error. Never the token: the
    client's message names the method, the path and the status or reason."""
    cause = error.__cause__
    lost = (isinstance(cause, (OSError, http.client.HTTPException))
            and not isinstance(cause, urllib.error.HTTPError))
    refusal = ForgeBusy if lost else MergeRefused
    return refusal(f"the forge could not be read for pull #{number}: {error}")

