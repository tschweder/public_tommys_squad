"""tests/test_public_source_import.py — importing a foreign repository once.

A foreign repository is imported
into the Manager Repo's Forgejo as a **plain, writable** repository at a case's
base commit — never as a pull mirror, which on the pinned Forgejo cannot carry a
pull request and refuses every write — and upstream is never written to. The
case's own branch is created once and never moves.

The stub is a ``ThreadingHTTPServer`` speaking the three Forgejo routes the new
client calls (``GET /repos/{owner}/{repo}``, ``POST /repos/migrate``,
``GET|POST /repos/{owner}/{repo}/branches``) and the organisation route the
operator command needs. It records every body and every request line, so a test
can assert the exact shape of the migrate body, that an existing branch is never
forced, and that nothing was written to the manifest's foreign host.

The route shapes are not invented here: they were read off the pinned instance
itself — ``http://127.0.0.1:3000/swagger.v1.json`` served by the running
``data.forgejo.org/forgejo/forgejo:16.0.3`` — where ``CreateBranchRepoOption``
carries ``new_branch_name`` (required) and the current ``old_ref_name``
(``old_branch_name`` is marked deprecated), ``MigrateRepoOptions`` requires only
``clone_addr`` and ``repo_name``, and the branch create answers 201 created,
404 when the old ref does not exist and 409 when the branch already exists.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from _support import start_server  # noqa: E402,F401
from agentctl import config, forgejo

import scripts.import_case as import_case

FORGE_HOST = "forge.test"
CLONE_ADDR = "https://example.invalid/acme/widget.git"
OTHER_ADDR = "https://github.com/other/widget.git"
BASE = "a" * 40
FIX = "b" * 40
ADMIN = ("tommy", "admin-pass")  # test-only values, never real ones
BOT = "tomsquad-bot"
TOKEN_NAME = "tomsquad"


def _basic_auth(handler) -> tuple[str, str] | None:
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return None
    try:
        user, _, password = base64.b64decode(header[6:].strip()).decode().partition(":")
    except Exception:
        return None
    return (user, password) if user else None


# --- the stub forge -------------------------------------------------------------


class _Fake:
    """Repositories, branches and commits, with a record of every request."""

    def __init__(self):
        self.repos: dict[tuple[str, str], dict] = {}
        self.branches: dict[tuple[str, str], dict[str, str]] = {}
        self.commits: dict[tuple[str, str], set[str]] = {}
        self.requests: list[tuple[str, str, int]] = []   # (method, path+query, status)
        self.migrate_bodies: list[dict] = []
        self.branch_bodies: list[dict] = []
        # The commits an import brings with it: the upstream's whole history.
        self.imported_commits: set[str] = {BASE, FIX}
        # The bot's account and its access tokens, as ``ensure_token`` meets them
        # on the pinned instance: ``GET /users/{username}/tokens`` answers each
        # token's own ``scopes`` (AccessToken.scopes, Forgejo 16.0.3).
        self.users: dict[str, str] = {}                     # username -> password
        self.tokens: dict[str, dict[str, dict]] = {}        # username -> name -> token
        self.token_bodies: list[dict] = []

    def seed_user(self, username: str, password: str = "bot-password") -> None:
        self.users[username] = password
        self.tokens.setdefault(username, {})

    def seed_token(self, username: str, name: str, sha1: str, scopes) -> None:
        self.tokens.setdefault(username, {})[name] = {"sha1": sha1,
                                                      "scopes": list(scopes)}

    def token_owner(self, sha1: str) -> str | None:
        for username, tokens in self.tokens.items():
            for record in tokens.values():
                if record["sha1"] == sha1:
                    return username
        return None

    def seed(self, owner: str, repo: str, *, remote: str, commits=()) -> None:
        self.repos[(owner, repo)] = {
            "full_name": f"{owner}/{repo}",
            "clone_url": f"http://{FORGE_HOST}/{owner}/{repo}.git",
            "original_url": remote,
            "mirror": False,
            "empty": False,
        }
        self.commits[(owner, repo)] = set(commits)
        self.branches.setdefault((owner, repo), {})

    def writes(self) -> list[tuple[str, str]]:
        """Every request that is not a read."""
        return [(m, p) for m, p, _ in self.requests if m != "GET"]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output readable
        pass

    def _send(self, status, payload=None):
        self.server.fake.requests.append((self.command, self.path, status))
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def do_GET(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if path == "/user":
            header = self.headers.get("Authorization", "")
            token = header[6:].strip() if header.startswith("token ") else ""
            owner = fake.token_owner(token) if token else None
            if owner is None:
                return self._send(401, {"message": "no valid token"})
            return self._send(200, {"login": owner})
        if len(parts) == 4 and parts[1] == "users" and parts[3] == "tokens":
            username = parts[2]
            if username not in fake.users:
                return self._send(404, {"message": "user does not exist"})
            return self._send(200, [
                {"name": name, "scopes": record["scopes"],
                 "sha1": record["sha1"],
                 "token_last_eight": record["sha1"][-8:]}
                for name, record in fake.tokens.get(username, {}).items()])
        if len(parts) == 4 and parts[1] == "repos":
            record = fake.repos.get((parts[2], parts[3]))
            if record is None:
                return self._send(404, {"message": "repository does not exist"})
            return self._send(200, record)
        if len(parts) == 6 and parts[1] == "repos" and parts[4] == "branches":
            key = (parts[2], parts[3])
            name = urllib.parse.unquote(parts[5])
            if name in fake.branches.get(key, {}):
                return self._send(200, {"name": name})
            return self._send(404, {"message": "branch does not exist"})
        if len(parts) == 3 and parts[1] == "orgs":
            return self._send(404, {"message": "organisation does not exist"})
        self._send(404, {"message": f"fake forge: no GET route {path}"})

    def do_POST(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if path == "/repos/migrate":
            body = self._read_body()
            fake.migrate_bodies.append(body)
            owner, name = body.get("repo_owner"), body.get("repo_name")
            record = {
                "full_name": f"{owner}/{name}",
                "clone_url": f"http://{FORGE_HOST}/{owner}/{name}.git",
                "original_url": body.get("clone_addr"),
                "mirror": bool(body.get("mirror")),
                "empty": False,
            }
            fake.repos[(owner, name)] = record
            fake.commits[(owner, name)] = set(fake.imported_commits)
            fake.branches.setdefault((owner, name), {})
            return self._send(201, record)
        if len(parts) == 5 and parts[1] == "repos" and parts[4] == "branches":
            key = (parts[2], parts[3])
            body = self._read_body()
            fake.branch_bodies.append(body)
            ref = body.get("old_ref_name")
            if ref not in fake.commits.get(key, set()):
                return self._send(404, {"message": "The old branch does not exist."})
            name = body.get("new_branch_name")
            if name in fake.branches.setdefault(key, {}):
                return self._send(409, {"message": "The branch with the same name already exists."})
            fake.branches[key][name] = ref
            return self._send(201, {"name": name})
        if path == "/orgs":
            return self._send(201, {"username": self._read_body().get("username")})
        if len(parts) == 4 and parts[1] == "users" and parts[3] == "tokens":
            username = parts[2]
            body = self._read_body()
            fake.token_bodies.append(body)
            who = _basic_auth(self)
            if who is None or who[0] != username or fake.users.get(username) != who[1]:
                return self._send(401, {"message": "the user's own basic auth required"})
            sha1 = f"minted-token-{len(fake.token_bodies):04d}"
            fake.seed_token(username, body["name"], sha1, body.get("scopes") or [])
            return self._send(201, {"name": body["name"], "sha1": sha1,
                                    "scopes": body.get("scopes") or []})
        self._send(404, {"message": f"fake forge: no POST route {path}"})

    def do_PATCH(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "admin" and parts[2] == "users":
            username = parts[3]
            if username not in fake.users:
                return self._send(404, {"message": "user does not exist"})
            body = self._read_body()
            if "password" in body:
                fake.users[username] = body["password"]
            return self._send(200, {"login": username})
        self._send(404, {"message": f"fake forge: no PATCH route {path}"})

    def do_DELETE(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "users" and parts[3] == "tokens":
            fake.tokens.get(parts[2], {}).pop(parts[4], None)
            return self._send(204)
        self._send(404, {"message": f"fake forge: no DELETE route {path}"})


@pytest.fixture()
def fake_forge():
    fake = _Fake()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.fake = fake
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    start_server(server)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def _client(fake) -> forgejo.ForgejoClient:
    return forgejo.ForgejoClient(fake.url, token="test-token")


# --- the client calls (PART 1) ---------------------------------------------------


def test_repo_is_the_record_or_none(fake_forge):
    """GET /repos/{owner}/{repo}; None on 404, never an exception."""
    client = _client(fake_forge)
    assert client.repo("acme", "widget") is None

    fake_forge.seed("acme", "widget", remote=CLONE_ADDR, commits=[BASE])
    record = client.repo("acme", "widget")
    assert record["full_name"] == "acme/widget"


def test_import_repo_is_plain_and_imports_nothing_but_the_code(fake_forge):
    """The body is the one measured shape: mirror false, no import flag true."""
    client = _client(fake_forge)

    created = client.import_repo("acme", "widget", CLONE_ADDR)

    assert created["full_name"] == "acme/widget"
    assert fake_forge.migrate_bodies == [{
        "clone_addr": CLONE_ADDR,
        "repo_name": "widget",
        "repo_owner": "acme",
        "service": "git",
        "mirror": False,
    }], "the migrate body is not the five measured fields"
    body = fake_forge.migrate_bodies[0]
    assert body["mirror"] is False, "a mirror cannot carry a pull request on the pinned Forgejo"
    assert [key for key, value in body.items() if value is True] == [], \
        "the import brings issues, labels, milestones, pull requests or releases with it"


def test_import_repo_never_puts_a_token_in_the_url(fake_forge):
    """A source token travels in Forgejo's own ``auth_token`` body field."""
    client = _client(fake_forge)

    client.import_repo("acme", "widget", CLONE_ADDR, token="source-read-token")

    body = fake_forge.migrate_bodies[0]
    assert body["auth_token"] == "source-read-token"
    assert "source-read-token" not in fake_forge.requests[-1][1], \
        "the token was put in the request line"


def test_create_branch_creates_once_and_never_forces(fake_forge):
    """The first call creates; the second is a no-op returning False."""
    fake_forge.seed("acme", "widget", remote=CLONE_ADDR, commits=[BASE, FIX])
    client = _client(fake_forge)

    assert client.create_branch("acme", "widget", "case/click-3487", BASE) is True
    assert client.create_branch("acme", "widget", "case/click-3487", BASE) is False

    assert fake_forge.branch_bodies == [{
        "new_branch_name": "case/click-3487",
        "old_ref_name": BASE,
    }], "the branch body is not the pinned instance's CreateBranchRepoOption"
    assert len(fake_forge.branch_bodies) == 1, "an existing branch was forced a second time"
    assert fake_forge.branches[("acme", "widget")]["case/click-3487"] == BASE


def test_create_branch_refuses_a_ref_the_repository_does_not_have(fake_forge):
    """A 404 from the create is the forge's own "the old branch does not exist"."""
    fake_forge.seed("acme", "widget", remote=CLONE_ADDR, commits=[])
    client = _client(fake_forge)

    with pytest.raises(forgejo.ApiError):
        client.create_branch("acme", "widget", "case/click-3487", BASE)


# --- the bot token's organisation scope -------------------------------------------
# The second defect: the operator commands authenticate
# with a bot token minted for write:repository, write:issue and read:user, and
# `scripts/import_case.py` resolving the case's organisation answers
# `HTTP 403 … required scope(s): [read:organization]`. The repair adds the scope to
# the created token and re-mints one already on disk that lacks it (measured on the
# pinned instance: `GET /users/{username}/tokens` returns each token's `scopes`).


def _admin_client(fake) -> forgejo.ForgejoClient:
    return forgejo.ForgejoClient(fake.url, basic=ADMIN)


def test_ensure_token_creates_the_token_with_read_organization(fake_forge, tmp_path):
    """The minted scope list carries the scope the organisation lookup needs."""
    fake_forge.seed_user(BOT)
    path = tmp_path / "forgejo-bot-token"

    token = _admin_client(fake_forge).ensure_token(BOT, path, name=TOKEN_NAME)

    body = fake_forge.token_bodies[-1]
    assert body["name"] == TOKEN_NAME
    assert "read:organization" in body["scopes"], body["scopes"]
    assert {"write:repository", "write:issue", "read:user"} <= set(body["scopes"])
    assert path.read_text(encoding="utf-8") == token


def test_ensure_token_replaces_a_token_that_lacks_the_scope(fake_forge, tmp_path):
    """A token already on disk without `read:organization` is re-minted, not kept."""
    fake_forge.seed_user(BOT)
    fake_forge.seed_token(BOT, TOKEN_NAME, "old-token-value",
                          ["write:repository", "write:issue", "read:user"])
    path = tmp_path / "forgejo-bot-token"
    path.write_text("old-token-value", encoding="utf-8")

    token = _admin_client(fake_forge).ensure_token(BOT, path, name=TOKEN_NAME)

    assert token != "old-token-value", "a token without the scope was kept"
    assert "read:organization" in fake_forge.token_bodies[-1]["scopes"]
    assert path.read_text(encoding="utf-8") == token
    assert any(method == "DELETE" and request.endswith(f"/tokens/{TOKEN_NAME}")
               for method, request, _ in fake_forge.requests), \
        "the old token was not replaced"


def test_ensure_token_keeps_a_token_that_already_carries_the_scope(fake_forge, tmp_path):
    """The repair is not a token churn: a token with the scope is kept as it is."""
    fake_forge.seed_user(BOT)
    fake_forge.seed_token(BOT, TOKEN_NAME, "good-token-value",
                          ["write:repository", "write:issue", "read:user",
                           "read:organization"])
    path = tmp_path / "forgejo-bot-token"
    path.write_text("good-token-value", encoding="utf-8")

    token = _admin_client(fake_forge).ensure_token(BOT, path, name=TOKEN_NAME)

    assert token == "good-token-value"
    assert fake_forge.token_bodies == [], "a token that already carried the scope was minted again"
    assert path.read_text(encoding="utf-8") == "good-token-value"


# --- the operator command (PART 2) ------------------------------------------------


def _manifest(cases: Path, *, slug: str, repo: str = "acme/widget",
              clone_addr: str = CLONE_ADDR, base_commit: str = BASE) -> None:
    (cases / f"{slug}.yaml").write_text(
        f"slug: {slug}\nrepo: {repo}\nclone_addr: {clone_addr}\n"
        f"base_commit: {base_commit}\n",
        encoding="utf-8")


def _prepare(monkeypatch, tmp_path, fake_forge) -> Path:
    """The stub as the deployment's own forge, and a case directory of our own."""
    cases = tmp_path / "cases"
    cases.mkdir(exist_ok=True)
    token_file = tmp_path / "forgejo-bot-token"
    token_file.write_text("test-token", encoding="utf-8")
    monkeypatch.setattr(config, "forgejo", lambda: SimpleNamespace(
        internal_url=fake_forge.url, bot_token_path=str(token_file)))
    monkeypatch.setattr(import_case, "CASES_DIR", cases)
    return cases


def _lines(capsys) -> list[str]:
    out = capsys.readouterr().out
    return [line for line in out.splitlines() if line.strip()]


def test_import_case_imports_the_branch_and_is_idempotent(monkeypatch, tmp_path,
                                                         fake_forge, capsys):
    """The second run changes nothing: no second import, no second branch."""
    cases = _prepare(monkeypatch, tmp_path, fake_forge)
    _manifest(cases, slug="click-3487")
    assert import_case.main(["--case", "click-3487"]) == 0
    first = _lines(capsys)

    assert any("acme/widget" in line and "imported" in line for line in first), first
    assert any("case/click-3487" in line and BASE in line and "created" in line
               for line in first), first
    assert len(fake_forge.migrate_bodies) == 1
    assert len(fake_forge.branch_bodies) == 1

    assert import_case.main(["--case", "click-3487"]) == 0
    second = _lines(capsys)

    assert any("acme/widget" in line and "already present" in line for line in second), second
    assert any("case/click-3487" in line and "already present" in line
               for line in second), second
    assert len(fake_forge.migrate_bodies) == 1, "the second run imported again"
    assert len(fake_forge.branch_bodies) == 1, "the second run forced the branch again"


def test_import_case_dry_run_writes_nothing(monkeypatch, tmp_path, fake_forge, capsys):
    cases = _prepare(monkeypatch, tmp_path, fake_forge)
    _manifest(cases, slug="click-3487")

    assert import_case.main(["--case", "click-3487", "--dry-run"]) == 0

    lines = _lines(capsys)
    assert any("would import" in line for line in lines), lines
    assert fake_forge.writes() == [], "a dry run wrote to the forge"


def test_import_case_refuses_a_clone_addr_that_is_not_https(monkeypatch, tmp_path,
                                                            fake_forge, capsys):
    cases = _prepare(monkeypatch, tmp_path, fake_forge)
    _manifest(cases, slug="click-3487",
              clone_addr="ftp://example.invalid/acme/widget.git")

    assert import_case.main(["--case", "click-3487"]) == 1

    lines = _lines(capsys)
    assert len(lines) == 1, f"a refusal is one sentence, not {len(lines)}: {lines}"
    assert "ftp://example.invalid/acme/widget.git" in lines[0], lines
    assert "Traceback" not in lines[0]
    assert fake_forge.writes() == []


def test_import_case_refuses_a_repository_it_did_not_create(monkeypatch, tmp_path,
                                                            fake_forge, capsys):
    """The existing copy's remote is not the manifest's clone_addr."""
    fake_forge.seed("acme", "widget", remote=OTHER_ADDR, commits=[BASE])
    cases = _prepare(monkeypatch, tmp_path, fake_forge)
    _manifest(cases, slug="click-3487")

    assert import_case.main(["--case", "click-3487"]) == 1

    lines = _lines(capsys)
    assert len(lines) == 1, f"a refusal is one sentence, not {len(lines)}: {lines}"
    assert OTHER_ADDR in lines[0] and CLONE_ADDR in lines[0], lines
    assert fake_forge.writes() == [], "it wrote to a repository it did not create"


def test_import_case_refuses_a_base_commit_that_is_not_reachable(monkeypatch, tmp_path,
                                                                 fake_forge, capsys):
    """The branch create's own 404 is reported as the unreachable commit."""
    fake_forge.seed("acme", "widget", remote=CLONE_ADDR, commits=[])
    cases = _prepare(monkeypatch, tmp_path, fake_forge)
    _manifest(cases, slug="click-3487", base_commit="c" * 40)

    assert import_case.main(["--case", "click-3487"]) == 1

    lines = _lines(capsys)
    assert len(lines) == 1, f"a refusal is one sentence, not {len(lines)}: {lines}"
    assert "c" * 40 in lines[0], lines


def test_import_case_reaches_only_the_internal_forge(fake_forge):
    """No code path in this deliverable pushes to anything but the internal URL.

    The command never runs git at all: the imported copy is made by the internal
    Forgejo fetching the foreign URL once, which is why the clone address appears
    only as a body field of the internal client's own ``POST /repos/migrate``.
    """
    source = Path(import_case.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(import_case.__file__))

    imported: set[str] = set()
    identifiers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not re.match(r"^https?://.+", node.value), \
                f"a foreign address is baked into the command: {node.value!r}"

    assert "subprocess" not in imported, "the command must not shell out (no git, no push)"
    assert not {name for name in imported if name in ("agentctl.workspace", "agentctl.carry")}
    assert [name for name in identifiers if "push" in name.lower()] == []
    assert any(module == "agentctl.forgejo" or module.startswith("agentctl.forgejo.")
               for module in imported), "every call goes through the one Forgejo client"
    assert "internal_url" in identifiers and "bot_token_path" in identifiers, \
        "the client is built from the deployment's own forge settings, never a manifest"
