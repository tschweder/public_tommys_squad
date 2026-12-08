"""forgejo.py — the Forgejo client.

One client and no second one: ``ForgejoClient`` is the whole Forgejo surface
this repository has, and it does four jobs for four different callers.

- **Pull requests** (the builder). It opens and edits
  the Task's one pull request and reads that pull request's own state — the only
  Forgejo read that decides anything, because Forgejo is a pull request's system
  of record. It has **no merge method, ever**: the one merge request
  in this code base is sent by the human's own tool in ``agentctl.merge``, with
  the human's own token.
- **Raw file reads** (the merge guard): one path at a ref.
- **Issues, write-only** (the projector): the projection's
  labels, and creating and editing an issue. Every issue method here *writes*;
  none reads an issue, so nothing downstream can decide anything from one.
- **Administration** (the bootstrap): reaching the forge,
  creating the bot and its scoped token, each project's organisation,
  repository, collaborator, projection labels and branch protection. These run
  with the admin's *basic* credentials, passed per request and never stored in a
  URL; a token value is written to a mode-600 file and never printed, logged or
  returned into a briefing.

It never reads an issue and never touches a label to decide anything: issues are
a write-only projection, so no method here reads one.
"""

from __future__ import annotations

import base64
import json
import pathlib
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from . import debuglog

COMPONENT = "forge"

# The forge's own page size for the pull-request file list: the guard walks the
# pages, so this is the size it asks for, not a limit on what it reads. The
# label listing walks them the same way.
_PAGE = 50

# The colour a projected label is created with: the same grey the bootstrap
# gives the projection labels, so a label the projector creates and one
# the bring-up created look alike.
_LABEL_COLOR = "#cccccc"

# The organisation scope the public-source operator commands need: the
# pinned Forgejo answers `GET /orgs/{org}` — the lookup scripts/import_case.py
# performs — with "token does not have at least one of required scope(s):
# [read:organization]" without it (measured on 16.0.3), so the bot token is
# minted with it.
ORG_SCOPE = "read:organization"

# The scopes the bot token is created with: the three original ones plus the
# organisation scope above. It is the token's only change — no credential moves
# and no new secret is written.
_TOKEN_SCOPES = ("write:repository", "write:issue", "read:user", ORG_SCOPE)


class ApiError(RuntimeError):
    """The forge answered with an error, or could not be reached."""


class ForgejoClient:
    """The one Forgejo client. Pull requests, raw reads, and administration."""

    def __init__(self, base_url: str, token: str | None = None,
                 basic: tuple[str, str] | None = None):
        self.base = base_url.rstrip("/")
        self.token = token
        self.basic = basic      # (username, password): the admin's own, per request

    # -- raw HTTP -------------------------------------------------------------

    def request(self, method: str, path: str, body: dict | None = None,
                *, basic: tuple[str, str] | None = None):
        url = f"{self.base}/api/v1/{path.lstrip('/')}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        who = self.basic if basic is None else basic
        if who is not None:
            # Basic auth per request, never stored in a URL or a git config.
            blob = base64.b64encode(f"{who[0]}:{who[1]}".encode()).decode()
            req.add_header("Authorization", f"Basic {blob}")
        elif self.token:
            req.add_header("Authorization", f"token {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                payload = res.read().decode()
                debuglog.emit(COMPONENT, "forge.request", method=method, path=path,
                              status=res.status)
                return json.loads(payload) if payload else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            debuglog.emit(COMPONENT, "forge.request", method=method, path=path,
                          status=e.code)
            raise ApiError(f"{method} {path} -> HTTP {e.code}: {detail[:400]}") from e
        except urllib.error.URLError as e:
            debuglog.emit(COMPONENT, "forge.request", method=method, path=path, status=0)
            raise ApiError(f"{method} {path} -> {e.reason}") from e

    def get(self, path: str, *, basic: tuple[str, str] | None = None):
        return self.request("GET", path, basic=basic)

    def post(self, path: str, body: dict, *, basic: tuple[str, str] | None = None):
        return self.request("POST", path, body, basic=basic)

    def patch(self, path: str, body: dict, *, basic: tuple[str, str] | None = None):
        return self.request("PATCH", path, body, basic=basic)

    def put(self, path: str, body: dict, *, basic: tuple[str, str] | None = None):
        return self.request("PUT", path, body, basic=basic)

    def delete(self, path: str, *, basic: tuple[str, str] | None = None):
        return self.request("DELETE", path, basic=basic)

    def _get_bytes(self, path: str) -> bytes | None:
        """A raw GET: the response body, or None when the forge answers 404."""
        url = f"{self.base}/api/v1/{path.lstrip('/')}"
        request = urllib.request.Request(url, method="GET")
        request.add_header("Accept", "application/octet-stream")
        if self.token:
            request.add_header("Authorization", f"token {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                debuglog.emit(COMPONENT, "forge.request", method="GET", path=path,
                              status=response.status)
                return response.read()
        except urllib.error.HTTPError as e:
            e.read()  # drain the error body, so the connection is not cut short
            debuglog.emit(COMPONENT, "forge.request", method="GET", path=path,
                          status=e.code)
            if e.code == 404:
                return None
            raise ApiError(f"GET {path} -> HTTP {e.code}") from e
        except urllib.error.URLError as e:
            debuglog.emit(COMPONENT, "forge.request", method="GET", path=path, status=0)
            raise ApiError(f"GET {path} -> {e.reason}") from e

    # -- pull requests ---------------------------------------------

    def find_open_pull(self, owner: str, repo: str, head: str) -> dict | None:
        """The open pull request whose head branch is ``head``, or None.

        Read first, before opening one: a builder that died after opening a pull
        request must reuse it rather than open a second. The
        open list is paginated, so the branch to find may sit on any page — the
        walk follows every page, like ``pull_files`` and ``ensure_labels`` beside
        it, and answers ``None`` only from the repository's last page.
        """
        page = 1
        while True:
            chunk = self.get(
                f"/repos/{owner}/{repo}/pulls?state=open&page={page}&limit={_PAGE}"
            ) or []
            for pull in chunk:
                if (pull.get("head") or {}).get("ref") == head:
                    return pull
            if len(chunk) < _PAGE:
                return None
            page += 1

    def create_pull(self, owner: str, repo: str, *, base: str, head: str,
                    title: str, body: str) -> dict:
        """Open the Task's pull request. A draft is a "WIP: " title, not a field."""
        return self.post(f"/repos/{owner}/{repo}/pulls",
                         {"title": title, "body": body, "head": head, "base": base})

    def edit_pull(self, owner: str, repo: str, number: int, **fields) -> dict:
        """Update a pull request's title and/or body, and nothing else."""
        return self.patch(f"/repos/{owner}/{repo}/pulls/{number}", dict(fields))

    def close_pull(self, owner: str, repo: str, number: int) -> dict:
        """Close one pull request: its ``state``, and nothing else.

        Closed is not deleted — the pull request, its branch and its history
        stay — and it is not merged: this client has no merge method.
        """
        return self.edit_pull(owner, repo, number, state="closed")

    def comment_pull(self, owner: str, repo: str, number: int, body: str) -> dict:
        """One comment on a pull request.

        The forge keeps a pull request's conversation under its issue index, so
        the path says ``issues``. It is a write like every issue method here,
        and no method reads a comment back.
        """
        return self.post(f"/repos/{owner}/{repo}/issues/{number}/comments",
                         {"body": body})

    def get_pull(self, owner: str, repo: str, number: int) -> dict:
        """The pull request itself (its own state: open, merged or closed)."""
        return self.get(f"/repos/{owner}/{repo}/pulls/{number}")

    def pull_files(self, owner: str, repo: str, number: int) -> list[dict]:
        """Every changed file of a pull request, across all of its pages.

        The merge guard asks this for the whole diff, so a changed file must not
        be able to hide behind a page boundary.
        """
        files: list[dict] = []
        page = 1
        while True:
            chunk = self.get(
                f"/repos/{owner}/{repo}/pulls/{number}/files"
                f"?page={page}&limit={_PAGE}",
            ) or []
            files.extend(chunk)
            if len(chunk) < _PAGE:
                return files
            page += 1

    def file_at(self, owner: str, repo: str, path: str, ref: str) -> bytes | None:
        """One file's raw bytes at ``ref``, or None when it is not there (404).

        Read by the merge guard to compare a frozen test file against the
        queue's recorded hash at the pull request's head.
        """
        quoted = urllib.parse.quote(path, safe="/")
        query = urllib.parse.urlencode({"ref": ref})
        return self._get_bytes(f"/repos/{owner}/{repo}/raw/{quoted}?{query}")

    # -- the public-source import ------------------------
    # A foreign repository is imported ONCE, as a plain writable copy of our own.
    # A pull mirror is not an option: on the pinned Forgejo (16.0.3) it cannot
    # carry a pull request at all — `CanEnablePulls()` is `!IsMirror && !IsEmpty`,
    # so the whole `/pulls` route group answers 404 — and every write path refuses
    # one. The copy is ours; upstream is read once and never pushed to.

    def repo(self, owner: str, repo: str) -> dict | None:
        """The repository record, or None when it does not exist (404)."""
        try:
            return self.get(f"/repos/{owner}/{repo}")
        except ApiError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def import_repo(self, owner: str, repo: str, clone_addr: str, *,
                    service: str = "git", token: str | None = None) -> dict:
        """Import ``clone_addr`` as a plain, writable ``owner/repo``.

        ``mirror`` is False: it is what makes the copy ours, and on the pinned
        Forgejo a mirror cannot carry a pull request at all. Only ``clone_addr``
        and ``repo_name`` are required by the forge; nothing else of the source
        comes across — not its issues, labels, milestones, pull requests or
        releases — so the body carries no true import flag. ``token``, when given,
        is the source repository's own read token and travels in the forge's
        ``auth_token`` body field: never in a URL, never in a log line.
        """
        body = {
            "clone_addr": clone_addr,
            "repo_name": repo,
            "repo_owner": owner,
            "service": service,
            "mirror": False,
        }
        if token is not None:
            body["auth_token"] = token
        return self.post("/repos/migrate", body)

    def create_branch(self, owner: str, repo: str, name: str, from_ref: str) -> bool:
        """Create ``name`` at ``from_ref``; False when it is already there.

        Idempotent and never a force: an existing branch is left exactly where it
        is, and the case's branch never moves. The field names are the
        pinned instance's own ``CreateBranchRepoOption`` — ``new_branch_name``,
        and the current ``old_ref_name``, which takes a branch, tag or commit
        where the deprecated ``old_branch_name`` does not — because a case branch
        is created at a commit's SHA. A 409 ("the branch with the same name
        already exists") is the same answer as the read that precedes the write.
        """
        quoted = urllib.parse.quote(name, safe="")
        try:
            self.get(f"/repos/{owner}/{repo}/branches/{quoted}")
            return False
        except ApiError as e:
            if "HTTP 404" not in str(e):
                raise
        try:
            self.post(f"/repos/{owner}/{repo}/branches",
                      {"new_branch_name": name, "old_ref_name": from_ref})
        except ApiError as e:
            if "HTTP 409" in str(e):
                return False
            raise
        return True

    # -- issues, the projection ---------------------------
    # Write-only, and permanently so: issues are a projection of the queue, so
    # nothing here reads an issue, a comment or an issue's labels. The projector
    # is their only writer.

    def ensure_labels(self, owner: str, repo: str, names) -> dict[str, int]:
        """``{name: id}`` for ``names``, creating the labels that are missing.

        It lists the repository's *labels* — label definitions, never issues —
        and creates what it does not find, so the projector can label an issue
        without knowing the forge's numbering.
        """
        existing: dict[str, int] = {}
        page = 1
        while True:
            chunk = self.get(
                f"/repos/{owner}/{repo}/labels?page={page}&limit={_PAGE}"
            ) or []
            for label in chunk:
                existing.setdefault(label["name"], label["id"])
            if len(chunk) < _PAGE:
                break
            page += 1
        found: dict[str, int] = {}
        for name in names:
            if name not in existing:
                created = self.post(f"/repos/{owner}/{repo}/labels",
                                    {"name": name, "color": _LABEL_COLOR})
                existing[name] = created["id"]
            found[name] = existing[name]
        return found

    def create_issue(self, owner: str, repo: str, title: str, body: str,
                     label_ids) -> int:
        """Open one projected issue; the number comes from the create response."""
        created = self.post(f"/repos/{owner}/{repo}/issues",
                            {"title": title, "body": body, "labels": list(label_ids)})
        return created["number"]

    def edit_issue(self, owner: str, repo: str, number: int, *, title: str,
                   body: str, label_ids, closed: bool) -> dict:
        """Rewrite one projected issue, closing it when its Task is terminal.

        ``state`` is the forge's own field: ``closed`` for a done or cancelled
        Task, ``open`` otherwise. The labels are a second request: the forge's
        issue edit has no ``labels`` field and drops one without an error, so
        they are *replaced* through the issue's own labels route — after which
        the issue carries exactly ``label_ids``.
        """
        edited = self.patch(f"/repos/{owner}/{repo}/issues/{number}",
                            {"title": title, "body": body,
                             "state": "closed" if closed else "open"})
        self.put(f"/repos/{owner}/{repo}/issues/{number}/labels",
                 {"labels": list(label_ids)})
        return edited

    # -- administration ----------------------------------
    # Everything a fresh device needs, idempotently. Basic auth per request (the
    # admin's or the bot's own); tokens are written to a mode-600 file and never
    # printed, logged or returned into a briefing.

    def wait_version(self, *, tries: int = 90, delay: float = 2.0, stop=None) -> dict:
        """GET /api/v1/version until the forge answers (90 tries, 2 s apart)."""
        last: ApiError | None = None
        for _ in range(tries):
            try:
                return self.get("/version")
            except ApiError as e:
                last = e
            if stop is not None:
                if stop.wait(delay):
                    raise ApiError("stopped while waiting for the forge") from last
            else:
                time.sleep(delay)
        raise ApiError(f"the forge did not answer /api/v1/version in {tries} tries: {last}")

    def user(self, username: str) -> dict | None:
        """The user record, or None when it does not exist (admin basic auth)."""
        try:
            return self.get(f"/users/{username}")
        except ApiError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def ensure_user(self, username: str, *, is_admin: bool = False) -> None:
        """The user exists and is (not) an admin — created, or edited back."""
        record = self.user(username)
        if record is None:
            # Forgejo's admin API requires an email; it is derived
            # from the username.
            self.post("/admin/users", {"username": username,
                                       "password": secrets.token_urlsafe(18),
                                       "email": f"{username}@localhost",
                                       "must_change_password": False})
            record = self.user(username)
        if bool(record.get("is_admin")) != is_admin:
            self.patch(f"/admin/users/{username}", {"is_admin": is_admin})

    def ensure_token(self, username: str, token_path, *, name: str = "tomsquad") -> str:
        """A working bot token in ``token_path`` (mode 600).

        The existing token is kept when ``GET /api/v1/user`` accepts it **and**
        the forge records it with the organisation scope the public-source
        operator commands need; a token whose scopes lack ``read:organization``
        is replaced rather than kept, so the repair reaches a deployment that
        already holds one. Otherwise the bot gets a fresh random password
        through the admin API and a new token is created with the scopes above
        and the bot's own basic auth. The token value is written, never printed.
        """
        path = pathlib.Path(token_path)
        if path.is_file():
            candidate = path.read_text(encoding="utf-8").strip()
            if candidate and self._token_carries_org_scope(candidate, username, name):
                return candidate
        password = secrets.token_urlsafe(18)
        self.patch(f"/admin/users/{username}", {"password": password})
        try:
            self.delete(f"/users/{username}/tokens/{name}")
        except ApiError:
            pass
        sha = self.post(f"/users/{username}/tokens",
                        {"name": name, "scopes": list(_TOKEN_SCOPES)},
                        basic=(username, password))["sha1"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(sha, encoding="utf-8")
        path.chmod(0o600)
        return sha

    def _token_carries_org_scope(self, candidate: str, username: str,
                                 name: str) -> bool:
        """Whether the on-disk token works and the forge records the org scope.

        A token the forge cannot list — one it does not know, or a listing this
        client may not read — is never kept: the repair has to reach a deployment
        that already holds a token minted before the scope existed, and the safe
        direction is to mint one that carries it.
        """
        probe = ForgejoClient(self.base, token=candidate)
        try:
            if probe.get("/user").get("login") != username:
                return False
            return ORG_SCOPE in self.token_scopes(username, name)
        except ApiError:
            return False

    def token_scopes(self, username: str, name: str) -> list[str]:
        """The scopes the named access token was created with.

        Read through ``GET /users/{username}/tokens``, whose ``AccessToken``
        carries ``scopes`` (measured on the pinned Forgejo 16.0.3). The listing
        is paginated like every other list here, so a token on a later page is
        still found; a token the forge does not list has no scopes this can rely
        on, which is the empty list.
        """
        page = 1
        while True:
            chunk = self.get(
                f"/users/{username}/tokens?page={page}&limit={_PAGE}") or []
            for token in chunk:
                if token.get("name") == name:
                    return [str(scope) for scope in token.get("scopes") or []]
            if len(chunk) < _PAGE:
                return []
            page += 1

    def ensure_org(self, name: str) -> None:
        """The organisation, unless it exists."""
        try:
            self.get(f"/orgs/{name}")
        except ApiError as e:
            if "HTTP 404" not in str(e):
                raise
            self.post("/orgs", {"username": name})

    def ensure_repo(self, owner: str, repo: str, *, default_branch: str = "main",
                    is_org: bool) -> None:
        """The repository with auto_init on the default branch, unless it exists."""
        try:
            self.get(f"/repos/{owner}/{repo}")
        except ApiError as e:
            if "HTTP 404" not in str(e):
                raise
            payload = {"name": repo, "auto_init": True, "default_branch": default_branch}
            if is_org:
                self.post(f"/orgs/{owner}/repos", payload)
            else:
                self.post(f"/admin/users/{owner}/repos", payload)

    def ensure_collaborator(self, owner: str, repo: str, username: str,
                            *, permission: str = "write") -> None:
        self.put(f"/repos/{owner}/{repo}/collaborators/{username}",
                 {"permission": permission})

    def ensure_label(self, owner: str, repo: str, name: str, *, color: str) -> None:
        """Create the label. A 422 (it exists) counts as done: labels are
        created, never read to decide anything."""
        try:
            self.post(f"/repos/{owner}/{repo}/labels", {"name": name, "color": color})
        except ApiError as e:
            if "HTTP 422" not in str(e):
                raise

    def ensure_branch_protection(self, owner: str, repo: str, branch: str,
                                 *, whitelist: list[str]) -> dict:
        """Protection on ``branch``: only ``whitelist`` pushes and merges;
        ``sorry/**`` is protected. Create it, or edit it back to exactly
        these values."""
        payload = {
            "branch_name": branch,
            "rule_name": branch,
            "enable_push": True,
            "enable_push_whitelist": True,
            "push_whitelist_usernames": list(whitelist),
            "enable_merge_whitelist": True,
            "merge_whitelist_usernames": list(whitelist),
            "protected_file_patterns": "sorry/**",
        }
        rules = self.get(f"/repos/{owner}/{repo}/branch_protections")
        for rule in rules:
            if rule.get("rule_name", rule.get("branch_name")) == branch:
                return self.patch(f"/repos/{owner}/{repo}/branch_protections/{branch}",
                                  payload)
        return self.post(f"/repos/{owner}/{repo}/branch_protections", payload)
