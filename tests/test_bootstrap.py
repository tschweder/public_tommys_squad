"""tests/test_bootstrap.py — the bootstrap, against a fake Forgejo.

The fake is a ThreadingHTTPServer recording every request and holding the
state an in-memory Forgejo would: users, orgs, repositories, collaborators,
labels, branch protections and tokens. The database side runs against a
fresh, migrated throwaway database (``fresh_db``).

``bootstrap.enable_roles`` runs ``ALTER ROLE ... PASSWORD``, and
that is cluster-wide, so this suite asserts the deployment's own role
passwords (``role_env``) and never invents one — a fixture would rewrite the
running stack's roles.
"""

import base64
import json
import os
import stat
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentctl import bootstrap, db, forgejo, projects
from _support import start_server  # noqa: E402,F401

#: ``bootstrap.enable_roles`` writes the cluster-wide ``pg_authid``, so two of
#: these tests on two xdist workers race it and lose with "tuple concurrently
#: updated". They share one worker; ``scripts/run_checks.py`` asks xdist for
#: ``--dist loadgroup`` so the group is honoured.
pytestmark = pytest.mark.xdist_group("role-passwords")

ADMIN = ("tsq-admin", "admin-pass-123")  # test-only values, never real ones
BOT = "tsq-bot"
TOKEN_NAME = "tomsquad"

PROJECT = """slug: tsq
owner: tsq-org
repo: tsq-target
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""

#: A Public-Source Case's own Target Project. Its repository is
#: created by that case's import -- `scripts/import_case.py` migrates an upstream
#: copy into it -- so `repo_origin: imported` tells the bootstrap to leave it
#: alone until the import has run.
IMPORTED_PROJECT = """slug: click-2447
owner: tomsquad-public
repo: click-2447
default_branch: main
concurrency_limit: 1
worker_image: docker/worker/overlays/click.Dockerfile
protected_paths: []
max_changed_files: 10
docs:
  enabled: false
  directory: docs
architecture:
  enabled: false
  path: docs/architecture/workspace.dsl
repo_origin: imported
"""


# --- the fake Forgejo ----------------------------------------------------------

class _Fake:
    """In-memory Forgejo state plus a record of every request."""

    def __init__(self):
        self.users = {}      # username -> {"password": str, "is_admin": bool}
        self.orgs = set()
        self.repos = {}      # (owner, repo) -> {"default_branch", "collaborators", "labels", "protections"}
        self.tokens = {}     # username -> {token_name: sha1}
        self.token_scopes = {}  # username -> {token_name: [scope, ...]}
        self.requests = []   # (method, path, status)
        self._seq = 0

    def next_sha(self):
        self._seq += 1
        return f"fake-token-{self._seq:04d}"

    def _token_owner(self, token):
        """The username a token sha1 belongs to, or None."""
        for username, names in self.tokens.items():
            for sha1 in names.values():
                if sha1 == token:
                    return username
        return None


def _basic_auth(handler):
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return None, None
    try:
        raw = base64.b64decode(header[6:].strip()).decode()
    except Exception:
        return None, None
    user, _, password = raw.partition(":")
    return "basic", (user, password)


def _token_auth(handler):
    header = handler.headers.get("Authorization", "")
    if header.startswith("token "):
        return "token", header[6:].strip()
    return None, None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output readable
        pass

    def _send(self, status, payload=None):
        self.server.fake.requests.append((self.command, self.path.split("?")[0], status))
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def _admin_ok(self):
        kind, value = _basic_auth(self)
        if kind != "basic":
            return False
        account = self.server.fake.users.get(value[0])
        return account is not None and account["password"] == value[1]

    def _user_by_password(self, username, password):
        account = self.server.fake.users.get(username)
        return account is not None and account["password"] == password

    def _token_owner(self, token):
        for username, names in self.server.fake.tokens.items():
            for sha in names.values():
                if sha == token:
                    return username
        return None

    # -- routing ------------------------------------------------------------

    def do_GET(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        if path == "/version":
            self._send(200, {"version": "16.0.3"})
        elif path == "/user":
            _, token = _token_auth(self)
            owner = fake._token_owner(token) if token else None
            if owner:
                self._send(200, {"login": owner})
            else:
                self._send(401, {"message": "no valid token"})
        elif path.startswith("/users/") and path.endswith("/tokens"):
            # GET /users/{username}/tokens: the pinned Forgejo's AccessToken list,
            # which carries each token's own `scopes`. ensure_token reads
            # it to decide whether the token already on disk may be kept.
            username = path.split("/")[2]
            if not self._admin_ok():
                self._send(401, {"message": "admin basic auth required"})
            else:
                self._send(200, [
                    {"name": name, "sha1": sha1,
                     "scopes": fake.token_scopes.get(username, {}).get(name, []),
                     "token_last_eight": sha1[-8:]}
                    for name, sha1 in fake.tokens.get(username, {}).items()])
        elif path.startswith("/users/") and path.count("/") == 2:
            username = path.split("/")[2]
            kind, value = _basic_auth(self)
            if kind == "basic" and self._admin_ok():
                account = fake.users.get(username)
                if account is None:
                    self._send(404, {"message": "user does not exist"})
                else:
                    self._send(200, {"login": username, "is_admin": account["is_admin"]})
            else:
                self._send(401, {"message": "admin basic auth required"})
        elif path == "/admin/users":
            if self._admin_ok():
                self._send(200, [{"login": name, "is_admin": a["is_admin"]}
                                 for name, a in fake.users.items()])
            else:
                self._send(401, {"message": "admin basic auth required"})
        elif path.startswith("/orgs/") and path.count("/") == 2:
            self._send(200, {"login": path.split("/")[2]}) \
                if path.split("/")[2] in fake.orgs else self._send(404, {"message": "no org"})
        elif path.startswith("/repos/") and path.count("/") == 3:
            owner, repo = path.split("/")[2:4]
            record = fake.repos.get((owner, repo))
            if record is None:
                self._send(404, {"message": "no repo"})
            else:
                self._send(200, {"full_name": f"{owner}/{repo}",
                                 "default_branch": record["default_branch"]})
        elif path.startswith("/repos/") and path.endswith("/branch_protections"):
            owner, repo = path.split("/")[2:4]
            record = fake.repos.get((owner, repo))
            if record is None:
                self._send(404, {"message": "no repo"})
            else:
                self._send(200, record["protections"])
        else:
            self._send(404, {"message": f"fake forge: no GET route {path}"})

    def do_POST(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        body = self._body()
        if path == "/admin/users":
            if not self._admin_ok():
                return self._send(401, {"message": "admin basic auth required"})
            username = body["username"]
            if username in fake.users:
                return self._send(422, {"message": "user already exists"})
            fake.users[username] = {"password": body["password"], "is_admin": bool(body.get("is_admin"))}
            self._send(201, {"login": username})
        elif path == "/orgs":
            org = body["username"]
            if org in fake.orgs:
                return self._send(422, {"message": "org already exists"})
            fake.orgs.add(org)
            self._send(201, {"login": org})
        elif path.startswith("/orgs/") and path.endswith("/repos"):
            owner = path.split("/")[2]
            if owner not in fake.orgs:
                return self._send(404, {"message": "no org"})
            self._create_repo(owner, body)
        elif path.startswith("/admin/users/") and path.endswith("/repos"):
            owner = path.split("/")[3]
            if owner not in fake.users:
                return self._send(404, {"message": "no user"})
            self._create_repo(owner, body)
        elif path.startswith("/repos/") and path.endswith("/labels"):
            owner, repo = path.split("/")[2:4]
            record = fake.repos.get((owner, repo))
            if record is None:
                return self._send(404, {"message": "no repo"})
            name = body["name"]
            if name in record["labels"]:
                return self._send(422, {"message": "label already exists"})
            record["labels"][name] = body.get("color", "#cccccc")
            self._send(201, {"name": name})
        elif path.startswith("/repos/") and path.endswith("/branch_protections"):
            owner, repo = path.split("/")[2:4]
            record = fake.repos.get((owner, repo))
            if record is None:
                return self._send(404, {"message": "no repo"})
            record["protections"].append(body)
            self._send(201, body)
        elif path.startswith("/users/") and path.endswith("/tokens"):
            username = path.split("/")[2]
            kind, value = _basic_auth(self)
            if kind != "basic" or not self._user_by_password(username, value[1]):
                return self._send(401, {"message": "the user's own basic auth required"})
            sha = fake.next_sha()
            fake.tokens.setdefault(username, {})[body["name"]] = sha
            fake.token_scopes.setdefault(username, {})[body["name"]] = \
                list(body.get("scopes") or [])
            self._send(201, {"name": body["name"], "sha1": sha,
                             "scopes": list(body.get("scopes") or [])})
        else:
            self._send(404, {"message": f"fake forge: no POST route {path}"})

    def _create_repo(self, owner, body):
        fake = self.server.fake
        key = (owner, body["name"])
        if key in fake.repos:
            return self._send(422, {"message": "repo already exists"})
        fake.repos[key] = {"default_branch": body.get("default_branch", "main"),
                           "collaborators": {}, "labels": {}, "protections": []}
        self._send(201, {"full_name": f"{owner}/{body['name']}"})

    def do_PUT(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        body = self._body()
        parts = path.split("/")
        if len(parts) == 6 and parts[1] == "repos" and parts[4] == "collaborators":
            record = fake.repos.get((parts[2], parts[3]))
            if record is None:
                return self._send(404, {"message": "no repo"})
            record["collaborators"][parts[5]] = body.get("permission", "write")
            self._send(204)
        else:
            self._send(404, {"message": f"fake forge: no PUT route {path}"})

    def do_PATCH(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        body = self._body()
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "admin" and parts[2] == "users":
            username = parts[3]
            account = fake.users.get(username)
            if account is None:
                return self._send(404, {"message": "no user"})
            if "is_admin" in body:
                account["is_admin"] = bool(body["is_admin"])
            if "password" in body:
                account["password"] = body["password"]
            self._send(200, {"login": username})
        elif len(parts) == 6 and parts[1] == "repos" and parts[4] == "branch_protections":
            # PATCH /repos/{owner}/{repo}/branch_protections/{name}
            owner, repo, name = parts[2], parts[3], parts[5]
            record = fake.repos.get((owner, repo))
            if record is None:
                return self._send(404, {"message": "no repo"})
            kept = [rule for rule in record["protections"]
                    if rule.get("rule_name", rule.get("branch_name")) != name]
            if len(kept) == len(record["protections"]):
                return self._send(404, {"message": "no such protection"})
            body = dict(body, rule_name=name)
            kept.append(body)
            record["protections"] = kept
            self._send(200, body)
        else:
            self._send(404, {"message": f"fake forge: no PATCH route {path}"})

    def do_DELETE(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "users" and parts[3] == "tokens":
            fake.tokens.get(parts[2], {}).pop(parts[4], None)
            fake.token_scopes.get(parts[2], {}).pop(parts[4], None)
            self._send(204)
        else:
            self._send(404, {"message": f"fake forge: no DELETE route {path}"})


# --- fixtures -------------------------------------------------------------------

@pytest.fixture()
def fake_forgejo():
    fake = _Fake()
    fake.users[ADMIN[0]] = {"password": ADMIN[1], "is_admin": True}  # as forgejo-admin leaves it
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.fake = fake
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = start_server(server)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


ROLE_VARIABLES = ("BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD")


@pytest.fixture()
def role_env():
    """The deployment's own role passwords — never fixtures.

    ``bootstrap.enable_roles`` runs ``ALTER ROLE ... PASSWORD``, which is
    cluster-wide: there is no per-database scope, so a test that invented a
    password would rewrite the *running stack's* role and leave the deployment's
    own credential behind. This fixture therefore reads the real values, and the
    suite skips when they are unset (the check service provides them).
    """
    missing = [name for name in ROLE_VARIABLES if not os.environ.get(name)]
    if missing:
        pytest.skip(f"needs {', '.join(missing)} set (the check service provides them)")
    return {name: os.environ[name] for name in ROLE_VARIABLES}


@pytest.fixture()
def projects_dir(tmp_path):
    directory = tmp_path / "projects"
    directory.mkdir()
    (directory / "tsq.yaml").write_text(PROJECT, encoding="utf-8")
    return directory


@pytest.fixture()
def events(monkeypatch):
    """Recorded emit() calls alongside the real sink's no-op path."""
    records = []
    original = forgejo.debuglog.emit

    def sink(component, kind, **fields):
        records.append((component, kind, fields))
        return original(component, kind, **fields)

    monkeypatch.setattr(forgejo.debuglog, "emit", sink)
    yield records


def _run(conn, fake, projects_dir, tmp_path):
    secrets = tmp_path / "secrets"
    bootstrap.run(conn, forgejo.ForgejoClient(fake.url, basic=ADMIN),
                  bot_user=BOT, secrets_dir=secrets, projects_dir=projects_dir)
    return secrets


def _snapshot(fake):
    """Everything the bootstrap could have created, in comparable form."""
    return {
        "users": {name: data["is_admin"] for name, data in fake.users.items()},
        "orgs": sorted(fake.orgs),
        "repos": {f"{owner}/{repo}": {"collaborators": dict(record["collaborators"]),
                                      "labels": sorted(record["labels"]),
                                      "protections": [dict(rule) for rule in record["protections"]]}
                  for (owner, repo), record in fake.repos.items()},
        "tokens": {name: sorted(names) for name, names in fake.tokens.items()},
    }


# --- bootstrap's own tests ------------------------------------------------------

def test_a_second_run_creates_nothing_new(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    secrets = _run(conn, fake_forgejo, projects_dir, tmp_path)
    before = _snapshot(fake_forgejo)
    token_before = (secrets / "forgejo-bot-token").read_text(encoding="utf-8")
    run2_start = len(fake_forgejo.requests)

    bootstrap.run(conn, forgejo.ForgejoClient(fake_forgejo.url, basic=ADMIN),
                  bot_user=BOT, secrets_dir=secrets, projects_dir=projects_dir)

    assert _snapshot(fake_forgejo) == before
    assert (secrets / "forgejo-bot-token").read_text(encoding="utf-8") == token_before
    second_run = fake_forgejo.requests[run2_start:]
    assert all(status < 500 for _, _, status in second_run)  # discovery 422s are idempotency


def test_the_protection_payload_pins_the_allowlists(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    record = fake_forgejo.repos[("tsq-org", "tsq-target")]
    assert len(record["protections"]) == 1
    rule = record["protections"][0]
    assert rule["enable_push"] is True
    assert rule["enable_push_whitelist"] is True
    assert rule["push_whitelist_usernames"] == [ADMIN[0]]
    assert rule["enable_merge_whitelist"] is True
    assert rule["merge_whitelist_usernames"] == [ADMIN[0]]
    assert rule["protected_file_patterns"] == "sorry/**"


def test_the_bot_is_a_writer_and_never_an_admin(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    record = fake_forgejo.repos[("tsq-org", "tsq-target")]
    assert record["collaborators"] == {BOT: "write"}
    assert fake_forgejo.users[BOT]["is_admin"] is False


def test_the_token_file_is_written_with_mode_600(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    secrets = _run(conn, fake_forgejo, projects_dir, tmp_path)
    path = secrets / "forgejo-bot-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8") == fake_forgejo.tokens[BOT][TOKEN_NAME]


def test_no_request_path_contains_issues(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    assert not any("/issues" in path for _, path, _ in fake_forgejo.requests)


def test_no_task_is_created_but_the_project_is_cached(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    row = conn.execute(
        "SELECT owner, repo, default_branch, concurrency_limit FROM projects WHERE slug = 'tsq'"
    ).fetchone()
    assert row == ("tsq-org", "tsq-target", "main", 1)
    assert conn.execute("SELECT count(*) FROM builder_control").fetchone()[0] == 1


def test_the_three_roles_can_log_in_with_their_passwords(conn, fake_forgejo, role_env, projects_dir, tmp_path):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    import psycopg
    from agentctl import config
    for role in ("builder", "panel", "planner"):
        with psycopg.connect(config.db_dsn(role), connect_timeout=10) as client:
            assert client.execute("SELECT 1").fetchone()[0] == 1


def test_each_step_is_announced(conn, fake_forgejo, role_env, projects_dir, tmp_path, events):
    _run(conn, fake_forgejo, projects_dir, tmp_path)
    steps = {fields.get("step") for component, kind, fields in events
             if component == "bootstrap" and kind == "bootstrap.step"}
    assert {"migrate", "roles", "forge", "bot", "projects"} <= steps
    forge_kinds = {kind for component, kind, _ in events if component == "forge"}
    assert "forge.request" in forge_kinds


# --- the repository an import creates -----------------------------------
#
# A project whose ``repo_origin`` is ``imported`` is a Public-Source Case's own
# Target Project. `scripts/import_case.py` creates its
# repository by migrating an upstream copy, and `forgejo.import_repo` is
# `POST /repos/migrate`, which fails on a repository that already exists. So a
# bootstrap-created empty repository would make the import impossible forever:
# the import refuses a repository whose remote is not the manifest's clone_addr,
# and a repository bootstrap made has no remote at all.


def test_an_imported_projects_repository_is_left_to_the_import(
        conn, fake_forgejo, role_env, projects_dir, tmp_path, events, capsys):
    """No repository, no labels, no protection -- and it says why it waits."""
    (projects_dir / "click-2447.yaml").write_text(IMPORTED_PROJECT, encoding="utf-8")

    _run(conn, fake_forgejo, projects_dir, tmp_path)

    # The organisation is still ensured: the import needs it to exist.
    assert "tomsquad-public" in fake_forgejo.orgs
    # The repository is not created, so nothing exists to label or protect.
    assert ("tomsquad-public", "click-2447") not in fake_forgejo.repos
    touched = [path for _, path, _ in fake_forgejo.requests if "click-2447" in path]
    assert not [path for path in touched if path.endswith("/labels")
                or path.endswith("/branch_protections")
                or "/collaborators/" in path], touched
    # It announces the wait, as a step and on the line a person reads.
    steps = {fields.get("step") for component, kind, fields in events
             if component == "bootstrap" and kind == "bootstrap.step"}
    assert "project" in steps, steps
    assert "leaves it alone" in capsys.readouterr().out
    # The project file is still copied into the queue's cache, like any other.
    row = conn.execute(
        "SELECT owner, repo FROM projects WHERE slug = 'click-2447'").fetchone()
    assert row == ("tomsquad-public", "click-2447")


def test_an_imported_project_whose_import_has_run_gets_the_labels_and_protection(
        conn, fake_forgejo, role_env, projects_dir, tmp_path):
    """The import already ran: the repository is the import's, the rest is ours."""
    (projects_dir / "click-2447.yaml").write_text(IMPORTED_PROJECT, encoding="utf-8")
    fake_forgejo.repos[("tomsquad-public", "click-2447")] = {
        "default_branch": "main", "collaborators": {}, "labels": {},
        "protections": []}

    _run(conn, fake_forgejo, projects_dir, tmp_path)

    record = fake_forgejo.repos[("tomsquad-public", "click-2447")]
    assert record["collaborators"] == {BOT: "write"}
    assert sorted(record["labels"]) == sorted(bootstrap.PROJECTION_LABELS)
    assert len(record["protections"]) == 1
    assert record["protections"][0]["push_whitelist_usernames"] == [ADMIN[0]]


def test_a_project_without_the_key_is_still_created_with_its_labels_and_protection(
        conn, fake_forgejo, role_env, projects_dir, tmp_path):
    """The default is unchanged: `bootstrap` creates the repository."""
    _run(conn, fake_forgejo, projects_dir, tmp_path)

    record = fake_forgejo.repos[("tsq-org", "tsq-target")]
    assert record["collaborators"] == {BOT: "write"}
    assert sorted(record["labels"]) == sorted(bootstrap.PROJECTION_LABELS)
    assert len(record["protections"]) == 1
