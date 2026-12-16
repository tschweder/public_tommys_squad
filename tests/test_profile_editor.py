"""tests/test_profile_editor.py — the profile editor.

An Agent Profile is a file and the panel edits it. Two
properties hold the editor together, and both are proved here against tmp copies
of ``profiles/`` and ``prompts/``, never against the repository's own:

- **One validation, shared.** ``agentctl.profiles.validate`` is what the
  builder's loaders call and what the editor calls, so the panel cannot accept
  a profile the builder would refuse, nor refuse one it would accept. A profile
  names **no model and no harness**: ``model``, ``harness`` or any unknown key
  is refused *by name*, and so is an unknown tool, a missing prompt file, a
  turn count or timeout outside its bound, and a name that could escape
  ``profiles/``.
- **One atomic write, inside ``profiles/``.** A save lands as
  ``profiles/<name>.yaml`` through a temp file in the same directory and
  ``os.replace``, so a crash leaves the old file or the new one and never a
  half-written profile for the next Worker to read. There is no DELETE, and no
  path outside ``profiles/`` is ever written (HARD RULES).

The route cases dispatch through the panel's own router (``app.Router``), so
the structural rules of the panel are exercised rather than restated: 401
without a session and 403 without ``X-Requested-With`` are the router's
answers, exactly as ``planner_panel/public/api.js`` sends them.

A profile and its prompt are a pair:
``GET /api/profiles/<name>`` serves the ``default_changed`` report and
the human's two choices, and a ``PUT`` whose body carries ``prompt_base`` is the
human's call — ``keep`` re-records the bytes the prompt holds now, ``restore``
rewrites the prompt from the approved text the queue stores (``worker_proposals``
0039). Only that call writes a prompt, and restore is refused by name where no
approved text exists or where the approved text is not the text the profile
recorded.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, profiles  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402

# The six fields a profile carries — and every one the editor may write.
FIELDS = ("name", "stage", "system_prompt", "allowed_tools", "max_turns", "timeout")

# The top-level keys ``GET /api/profiles/<name>`` answers:
# the profile's six fields under "profile", the
# prompt file's text, the retirement the view draws its one control from,
# the default-changed report and choices, and the version — the sha256 of the file the
# form was read at, so a save can name its base back.
VIEW_KEYS = {"profile", "prompt_text", "retired", "retirement",
             "default_changed", "default_choices", "version"}


# --- the fixture: tmp copies of profiles/ and prompts/ --------------------------


@pytest.fixture
def root(tmp_path):
    """A throwaway ``profiles/`` and ``prompts/`` tree, plus one existing profile.

    Nothing in this file ever writes to the repository's own ``profiles/`` or
    ``prompts/``: a test that wrote there would be editing the manager repo it
    is proving (AGENTS.md section 6).
    """
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "implementer.md").write_text(
        "You are the implementer.\n", encoding="utf-8")
    # A custom profile names its project (no global scope exists for one),
    # so the editor's fixture is a project-scoped profile, as the panel writes.
    (tmp_path / "profiles" / "implementer.yaml").write_text(
        "name: implementer\n"
        "stage: implementation\n"
        "scope: project:acme\n"
        "system_prompt: prompts/implementer.md\n"
        "allowed_tools: [read_file, write_file, list_dir, run]\n"
        "max_turns: 40\n"
        "timeout: 900\n",
        encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    """A pristine debug sink per test: the editor emits, and nothing else runs."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


def valid(name="newprofile"):
    """A profile body every rule of the editor accepts."""
    return {
        "name": name,
        "stage": "test",
        "scope": "project:acme",  # A custom profile names its project
        "system_prompt": "prompts/implementer.md",
        "allowed_tools": ["read_file", "write_file", "run"],
        "max_turns": 25,
        "timeout": 600,
    }


def router_for(root, db=None):
    """The panel's router, one module per feature, as ``server.build`` wires it."""
    router = app.Router()
    routes.register_all(router, routes.Deps(db=db))
    return router


def call(root, method, path, *, body=None, session=None, csrf=True, monkeypatch=None,
         db=None):
    """One request through the router, with the editor rooted at ``root``."""
    if monkeypatch is not None:
        monkeypatch.setattr(profile_routes, "ROOT", root)
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    request = app.Request(method=method, path=path,
                          headers=headers, body=body, session=session)
    return router_for(root, db).dispatch(request)


#: A custom profile names its project. The editor's fixture profile is
#: `scope: project:acme` — the panel writes the validated `scope` back beside the
#: six fields — so a request this file means the route to accept says which
#: project it is for. A body that does not is a refusal, and is tested as one.
SCOPE = "project:acme"

def put(root, name, profile, *, session="test-session", csrf=True, monkeypatch=None,
        db=None):
    return call(root, "PUT", f"/api/profiles/{name}",
                body=json.dumps(profile).encode("utf-8"),
                session=session, csrf=csrf, monkeypatch=monkeypatch, db=db)


def written(root, name):
    """What the editor left on disk, or None when it wrote nothing."""
    path = root / "profiles" / f"{name}.yaml"
    return path.read_text(encoding="utf-8") if path.exists() else None


# --- 1. validate: the shape, and the words it refuses by name -------------------


def test_a_valid_profile_is_returned_with_its_six_fields(root):
    result = profiles.validate(valid(), root=root)

    # The six fields, plus the one additive key the panel writes back —
    # `stages` is derived by the loader and is never carried by validate.
    assert set(result) == set(FIELDS) | {"scope"}
    assert result["scope"] == "project:acme"
    assert result["name"] == "newprofile"
    assert result["allowed_tools"] == ["read_file", "write_file", "run"]


def test_a_model_key_is_refused_by_name(root):
    data = dict(valid(), model="qwen2.5-coder:7b")

    with pytest.raises(profiles.ProfileError) as error:
        profiles.validate(data, root=root)

    assert "model" in str(error.value)


def test_a_harness_key_is_refused_by_name(root):
    data = dict(valid(), harness="retired")

    with pytest.raises(profiles.ProfileError) as error:
        profiles.validate(data, root=root)

    assert "harness" in str(error.value)


def test_any_unknown_key_is_refused_by_name(root):
    data = dict(valid(), temperature=0.2)

    with pytest.raises(profiles.ProfileError) as error:
        profiles.validate(data, root=root)

    assert "temperature" in str(error.value)


def test_an_unknown_tool_is_refused_by_name(root):
    data = dict(valid(), allowed_tools=["read_file", "fetch_url"])

    with pytest.raises(profiles.ProfileError) as error:
        profiles.validate(data, root=root)

    assert "fetch_url" in str(error.value)


def test_an_empty_tool_list_is_refused(root):
    data = dict(valid(), allowed_tools=[])

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


def test_a_system_prompt_outside_prompts_is_refused(root):
    data = dict(valid(), system_prompt="config/projects/x.yaml")

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


def test_a_system_prompt_file_that_does_not_exist_is_refused(root):
    data = dict(valid(), system_prompt="prompts/absent.md")

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


def test_a_system_prompt_that_escapes_the_root_is_refused(root):
    data = dict(valid(), system_prompt="../../etc/passwd")

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


def test_a_worker_may_run_as_long_as_a_night_on_a_slow_model(root):
    """A model served on a CPU takes minutes a turn: twelve hours is the ceiling."""
    assert profiles.validate(dict(valid(), timeout=43200), root=root)["timeout"] == 43200


@pytest.mark.parametrize("turns", [0, 201, -1, 1000])
def test_max_turns_outside_1_to_200_is_refused(root, turns):
    data = dict(valid(), max_turns=turns)

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


@pytest.mark.parametrize("timeout", [9, 43201, 0])
def test_timeout_outside_10_to_43200_is_refused(root, timeout):
    data = dict(valid(), timeout=timeout)

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


@pytest.mark.parametrize("stage", ["build", "", None, "TEST"])
def test_a_stage_that_is_not_a_stage_type_is_refused(root, stage):
    data = dict(valid(), stage=stage)

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


@pytest.mark.parametrize("name", ["a/b", "..", "../escape", "Upper", "-lead", "a b", ""])
def test_a_name_that_is_not_a_safe_file_name_is_refused(root, name):
    data = dict(valid(), name=name)

    with pytest.raises(profiles.ProfileError):
        profiles.validate(data, root=root)


def test_the_three_plan_stages_are_accepted(root):
    """The Stage types a Task plan uses."""
    for stage in ("test", "implementation", "report"):
        assert profiles.validate(dict(valid(), stage=stage), root=root)["stage"] == stage


# --- 2. the shared validation: the loaders call it ------------------------------


def test_load_profile_refuses_a_model_key(root):
    """The builder's own route into a profile refuses what the editor refuses."""
    path = root / "profiles" / "with-model.yaml"
    path.write_text(
        "name: with-model\n"
        "stage: implementation\n"
        "system_prompt: prompts/implementer.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 40\n"
        "timeout: 900\n"
        "model: qwen2.5-coder:7b\n",
        encoding="utf-8")

    with pytest.raises(profiles.ProfileError) as error:
        profiles.load_profile(path)

    assert "model" in str(error.value)


def test_load_profile_refuses_a_missing_prompt_file(root):
    path = root / "profiles" / "no-prompt.yaml"
    path.write_text(
        "name: no-prompt\n"
        "stage: implementation\n"
        "system_prompt: prompts/absent.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 40\n"
        "timeout: 900\n",
        encoding="utf-8")

    with pytest.raises(profiles.ProfileError):
        profiles.load_profile(path, root=root)


def test_load_profile_still_fills_the_path_and_the_six_fields(root):
    """The loader's contract is unchanged where the profile is valid."""
    profile = profiles.load_profile(root / "profiles" / "implementer.yaml", root=root)

    assert profile["name"] == "implementer"
    assert profile["path"].endswith("profiles/implementer.yaml")
    assert profile["allowed_tools"] == ["read_file", "write_file", "list_dir", "run"]


def test_select_by_name_refuses_a_profile_the_validation_refuses(root):
    (root / "profiles" / "wild.yaml").write_text(
        "name: wild\n"
        "stage: implementation\n"
        "system_prompt: prompts/implementer.md\n"
        "allowed_tools: [read_file, exec]\n"
        "max_turns: 40\n"
        "timeout: 900\n",
        encoding="utf-8")

    with pytest.raises(profiles.ProfileError):
        profiles.select_by_name("wild", root / "profiles", root=root)


# --- 3. every committed profile passes the one validation -----------------------

# profiles/planner.yaml is the Planner's own profile: it names no Stage and
# passes profiles.validate_planner, not the Worker-shaped profiles.validate
# this section proves.
COMMITTED = sorted(path for path in (REPO / "profiles").glob("*.yaml")
                   if path.name != "planner.yaml")


def test_the_repository_has_profiles():
    assert COMMITTED


@pytest.mark.parametrize("path", COMMITTED, ids=lambda p: p.name)
def test_every_committed_profile_passes_validate(path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    result = profiles.validate(data, root=REPO)

    assert result["name"] == path.stem, "the file's stem is the profile's name"
    assert result["system_prompt"].startswith("prompts/")


@pytest.mark.parametrize("path", COMMITTED, ids=lambda p: p.name)
def test_every_committed_profile_names_no_model_and_no_harness(path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert "model" not in data
    assert "harness" not in data


# --- 4. the editor's routes ----------------------------------------------------


def test_the_routes_need_a_session(root, monkeypatch):
    response = call(root, "GET", "/api/profiles", monkeypatch=monkeypatch)

    assert response.status == 401
    assert json.loads(response.body) == {"error": "authentication required"}


def test_a_put_needs_the_custom_header(root, monkeypatch):
    response = put(root, "newprofile", valid(), csrf=False, monkeypatch=monkeypatch)

    assert response.status == 403
    assert written(root, "newprofile") is None


def test_the_list_answers_names_and_stages(root, monkeypatch):
    response = call(root, "GET", "/api/profiles", session="s", monkeypatch=monkeypatch)

    assert response.status == 200
    assert json.loads(response.body) == {
        "profiles": [{"name": "implementer", "stage": "implementation"}]}


def test_one_profile_answers_the_contract_and_its_prompt_text(root, monkeypatch):
    response = call(root, "GET", "/api/profiles/implementer", session="s",
                    monkeypatch=monkeypatch)

    assert response.status == 200
    data = json.loads(response.body)
    assert set(data) == VIEW_KEYS
    assert set(data["profile"]) == set(FIELDS)
    assert data["profile"]["name"] == "implementer"
    assert data["profile"]["allowed_tools"] == ["read_file", "write_file",
                                                "list_dir", "run"]
    assert data["prompt_text"] == "You are the implementer.\n"
    # The fixture records no base, so the view names that state — never a
    # change — and offers no restore.
    assert data["default_changed"] == {"prompt": "prompts/implementer.md",
                                       "baseline": "no baseline recorded"}
    assert data["default_choices"]["restore"] is False


def test_getting_a_profile_that_does_not_exist_is_404(root, monkeypatch):
    response = call(root, "GET", "/api/profiles/absent", session="s",
                    monkeypatch=monkeypatch)

    assert response.status == 404
    assert json.loads(response.body)["ok"] is False


def test_there_is_no_delete(root, monkeypatch):
    response = call(root, "DELETE", "/api/profiles/implementer", session="s",
                    monkeypatch=monkeypatch)

    assert response.status == 405
    assert written(root, "implementer") is not None


def test_a_valid_put_writes_a_profile_the_loader_reads_back_equal(root, monkeypatch):
    response = put(root, "newprofile", dict(valid(), scope=SCOPE),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert json.loads(response.body) == {"ok": True}
    saved = profiles.load_profile(root / "profiles" / "newprofile.yaml", root=root)
    assert saved["name"] == "newprofile"
    assert saved["allowed_tools"] == ["read_file", "write_file", "run"]
    assert saved["max_turns"] == 25
    assert saved["timeout"] == 600


def test_a_saved_profile_is_written_as_yaml_naming_no_model(root, monkeypatch):
    put(root, "newprofile", dict(valid(), scope=SCOPE), monkeypatch=monkeypatch)

    text = written(root, "newprofile")
    assert text is not None
    data = yaml.safe_load(text)
    # The six fields plus `scope` — the additive key a custom profile
    # must carry and the one the validator returns. Nothing derived, no model.
    assert set(data) == set(FIELDS) | {"scope"}
    assert data["scope"] == SCOPE
    assert "model" not in text
    assert "harness" not in text


def test_the_write_is_atomic_through_os_replace(root, monkeypatch):
    """The save path is a temp file in ``profiles/`` and ``os.replace`` (HARD RULES)."""
    seen = {}
    real_replace = profile_routes.os.replace

    def spy(source, target):
        seen["source"] = Path(source)
        seen["target"] = Path(target)
        return real_replace(source, target)

    monkeypatch.setattr(profile_routes.os, "replace", spy)
    put(root, "newprofile", dict(valid(), scope=SCOPE), monkeypatch=monkeypatch)

    assert seen["target"] == root / "profiles" / "newprofile.yaml"
    assert seen["source"].parent == root / "profiles"
    assert seen["source"] != seen["target"]
    assert not seen["source"].exists(), "the temp file is gone after the replace"


def test_an_os_replace_that_raises_leaves_the_old_file_intact(root, monkeypatch):
    before = written(root, "implementer")

    def refuse(source, target):
        raise OSError("the disk is full")

    monkeypatch.setattr(profile_routes.os, "replace", refuse)
    response = put(root, "implementer",
                   dict(valid("implementer"), stage="implementation", scope=SCOPE),
                   monkeypatch=monkeypatch)

    assert response.status == 500
    assert written(root, "implementer") == before
    assert sorted(p.name for p in (root / "profiles").iterdir()) == ["implementer.yaml"]


def test_a_failed_replace_creates_no_half_written_profile(root, monkeypatch):
    def refuse(source, target):
        raise OSError("the disk is full")

    monkeypatch.setattr(profile_routes.os, "replace", refuse)
    response = put(root, "brandnew", dict(valid("brandnew"), scope=SCOPE),
                   monkeypatch=monkeypatch)

    assert response.status == 500
    assert written(root, "brandnew") is None
    assert sorted(p.name for p in (root / "profiles").iterdir()) == ["implementer.yaml"]


def test_a_model_key_is_400_and_writes_nothing(root, monkeypatch):
    response = put(root, "newprofile", dict(valid(), model="qwen2.5-coder:7b"),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert "model" in json.loads(response.body)["error"]
    assert written(root, "newprofile") is None


def test_an_unknown_tool_is_400_and_writes_nothing(root, monkeypatch):
    response = put(root, "newprofile",
                   dict(valid(), allowed_tools=["read_file", "fetch_url"]),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert "fetch_url" in json.loads(response.body)["error"]
    assert written(root, "newprofile") is None


def test_a_missing_prompt_file_is_400_and_writes_nothing(root, monkeypatch):
    response = put(root, "newprofile",
                   dict(valid(), system_prompt="prompts/absent.md"),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert written(root, "newprofile") is None


def test_max_turns_zero_is_400_and_writes_nothing(root, monkeypatch):
    response = put(root, "newprofile", dict(valid(), max_turns=0),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert written(root, "newprofile") is None


def test_a_timeout_above_the_bound_is_400_and_writes_nothing(root, monkeypatch):
    response = put(root, "newprofile", dict(valid(), timeout=99999),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert written(root, "newprofile") is None


@pytest.mark.parametrize("name", ["..", "..%2Fescape"])
def test_a_name_with_a_slash_or_dotdot_is_400_and_writes_nothing(root, name, monkeypatch):
    """A name that could escape ``profiles/`` is refused; nothing is written.

    ``..`` and ``..%2Fescape`` are the router's own param — one path segment a
    browser sends — and the route refuses both by the name rule before any
    path is built. A name with a literal ``/`` cannot be a path segment at all,
    so ``test_a_name_that_is_a_directory_traversal_never_reaches_the_path``
    covers it as the router sees it.
    """
    response = put(root, name, dict(valid(name)), monkeypatch=monkeypatch)

    assert response.status == 400
    assert json.loads(response.body)["ok"] is False
    assert sorted(p.name for p in (root / "profiles").iterdir()) == ["implementer.yaml"]
    assert not (root / "a").exists()
    assert not (root.parent / "escape.yaml").exists()
    assert list(root.parent.glob("*.yaml")) == []


def test_a_name_that_is_a_directory_traversal_never_reaches_the_path(root, monkeypatch):
    """The refused name is the router's param, so no route writes outside profiles/."""
    response = call(root, "PUT", "/api/profiles/%2E%2E%2F%2E%2E%2Fescape",
                    body=json.dumps(valid("../../escape")).encode("utf-8"),
                    session="s", monkeypatch=monkeypatch)

    assert response.status == 400
    assert sorted(p.name for p in (root / "profiles").iterdir()) == ["implementer.yaml"]
    assert list(root.parent.glob("*.yaml")) == []


def test_a_body_whose_name_disagrees_with_the_path_is_400(root, monkeypatch):
    response = put(root, "newprofile", dict(valid("other"), name="other"),
                   monkeypatch=monkeypatch)

    assert response.status == 400
    assert written(root, "newprofile") is None
    assert written(root, "other") is None


def test_a_body_that_is_not_json_is_400(root, monkeypatch):
    response = call(root, "PUT", "/api/profiles/newprofile", body=b"not json",
                    session="s", monkeypatch=monkeypatch)

    assert response.status == 400
    assert json.loads(response.body)["ok"] is False


def test_a_body_that_is_not_an_object_is_400(root, monkeypatch):
    response = call(root, "PUT", "/api/profiles/newprofile", body=b"[1, 2, 3]",
                    session="s", monkeypatch=monkeypatch)

    assert response.status == 400


def test_the_editor_writes_no_path_outside_profiles(root, monkeypatch):
    """Even a refused body leaves prompts/, config/ and the root untouched."""
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    put(root, "newprofile", dict(valid(), system_prompt="../prompts/implementer.md"),
        monkeypatch=monkeypatch)

    after = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert after == before


def test_a_save_emits_panel_profile_saved(root, monkeypatch):
    """AGENTS.md section 9: the component's own events.

    The event is ``panel.profile_saved``; the module emits it with
    the ``panel.`` prefix its siblings use (``panel.task_view``,
    ``panel.profile_saved``).
    """
    events = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda *args, **kwargs: events.append((args, kwargs)))

    put(root, "newprofile", dict(valid(), scope=SCOPE), monkeypatch=monkeypatch)

    assert any(args[0] == "panel" and args[1] == "panel.profile_saved"
               and kwargs.get("name") == "newprofile"
               for args, kwargs in events), events


def test_saving_an_existing_profile_replaces_it_in_place(root, monkeypatch):
    response = put(root, "implementer",
                   dict(valid("implementer"), stage="implementation", max_turns=7,
                        scope=SCOPE),
                   monkeypatch=monkeypatch)

    assert response.status == 200
    assert sorted(p.name for p in (root / "profiles").iterdir()) == ["implementer.yaml"]
    assert profiles.load_profile(root / "profiles" / "implementer.yaml",
                                 root=root)["max_turns"] == 7


# ---------------------------------------------------------------------------
# The prompt's base, the report, and the human's two choices
#
# A profile and its prompt are one decision. The view serves the report that
# says what moved and the two choices; a PUT that carries the choice is the
# human's call. Only that call rewrites a prompt, and restore is refused by
# name where no approved text exists — a shipped profile has no second copy in
# the tree, and none is invented.

#: The prompt bytes the fixture's profile file holds.
FIXTURE_PROMPT = b"You are the implementer.\n"

#: The text an approved Worker bundle carries — the one second copy of a prompt
#: (``worker_proposals.prompt_text``, 0039).
APPROVED_TEXT = "Read the test before you write the code.\n"

#: The prompt bytes that replaced it, which is why the report says "changed".
MOVED_PROMPT = b"Do the smallest change that works.\n"


def digest(data) -> str:
    """The sha256 of exactly these bytes; a text's bytes are its UTF-8 encoding."""
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str)
                          else bytes(data)).hexdigest()


def profile_body(base=None, **over) -> dict:
    """The fixture profile's fields, with a recorded base when asked."""
    data = {
        "name": "implementer",
        "stage": "implementation",
        "scope": SCOPE,
        "system_prompt": "prompts/implementer.md",
        "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
        "max_turns": 40,
        "timeout": 900,
    }
    if base is not None:
        data["prompt_base_sha256"] = base
    data.update(over)
    return data


def record(root, base=None, **over) -> None:
    """Write the fixture profile's file with (or without) a recorded base."""
    data = profile_body(base, **over)
    (root / "profiles" / "implementer.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def prompt_bytes(root) -> bytes:
    return (root / "prompts" / "implementer.md").read_bytes()


def saved(root) -> dict:
    return yaml.safe_load(written(root, "implementer"))


def approved(connect, text=APPROVED_TEXT, *, name="implementer", state="approved"):
    """The row an approval leaves: the text it wrote, in the queue (0039).

    ``connect`` is a connection *factory*, as the panel's own ``Deps.db`` is:
    psycopg's ``with connection`` commits and closes, so a route is handed a
    fresh connection per request and never the test's own.
    """
    with connect() as connection:
        connection.execute(
            "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
            " allowed_tools, max_turns, timeout, state, created_by)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'planner')",
            (name, SCOPE, "implementation", ["implementation"], text,
             ["read_file", "write_file", "list_dir", "run"], 40, 900, state))
        connection.commit()


def decide(root, name, *, choice, monkeypatch, db=None, **over):
    """The human's press: the profile's own fields plus the choice key."""
    body = dict(profile_body(**over))
    body[profile_routes.CHOICE] = choice
    return put(root, name, body, monkeypatch=monkeypatch, db=db)


# --- 1. the view serves the report and the two choices -------------------------


def test_the_view_serves_the_report_for_the_bytes_the_prompt_holds_now(root,
                                                                      monkeypatch):
    """A recorded base that the file no longer holds is a change, named with both."""
    stale = digest(b"the text the profile was written against\n")
    record(root, stale)

    response = call(root, "GET", "/api/profiles/implementer", session="s",
                    monkeypatch=monkeypatch)

    assert response.status == 200
    report = json.loads(response.body)["default_changed"]
    assert report == {"prompt": "prompts/implementer.md", "base": stale,
                      "current": digest(FIXTURE_PROMPT)}


def test_the_view_serves_no_change_when_the_prompt_holds_its_base(root, monkeypatch):
    record(root, digest(FIXTURE_PROMPT))

    response = call(root, "GET", "/api/profiles/implementer", session="s",
                    monkeypatch=monkeypatch)

    assert json.loads(response.body)["default_changed"] == {}


def test_the_view_offers_restore_only_where_an_approved_text_is_the_baseline(
        root, db_connect, monkeypatch):
    """The choices are served as facts: keep always, restore where a text exists."""
    record(root, digest(APPROVED_TEXT))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)

    # No approved row yet: restore is not offered, and the reason says why.
    answer = json.loads(call(root, "GET", "/api/profiles/implementer", session="s",
                             monkeypatch=monkeypatch, db=db_connect).body)
    assert answer["default_choices"]["keep"] is True
    assert answer["default_choices"]["restore"] is False
    assert "no approved Worker proposal" in answer["default_choices"]["reason"]

    # …and the row whose bytes are the recorded baseline makes it offered.
    approved(db_connect)
    answer = json.loads(call(root, "GET", "/api/profiles/implementer", session="s",
                             monkeypatch=monkeypatch, db=db_connect).body)
    assert answer["default_choices"]["restore"] is True
    assert answer["default_choices"]["reason"] is None


# --- 2. keep mine: re-record the base, and write no prompt ---------------------


def test_keep_mine_records_the_bytes_the_prompt_holds_now(root, monkeypatch):
    stale = digest(b"older bytes\n")
    record(root, stale)
    before = prompt_bytes(root)

    response = decide(root, "implementer", choice=profile_routes.KEEP,
                      monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    answer = json.loads(response.body)
    assert answer["choice"] == profile_routes.KEEP
    assert answer["prompt_base_sha256"] == digest(before)
    assert answer["default_changed"] == {}
    assert answer["prompt"] is None, "keep rewrites no prompt"
    assert saved(root)["prompt_base_sha256"] == digest(before)
    assert prompt_bytes(root) == before
    # …and the file it wrote is still the profile the loader accepts.
    assert profiles.load_profile(root / "profiles" / "implementer.yaml",
                                 root=root)["max_turns"] == 40


def test_a_choice_outside_the_two_is_refused_and_writes_nothing(root, monkeypatch):
    before = written(root, "implementer")

    response = decide(root, "implementer", choice="maybe", monkeypatch=monkeypatch)

    assert response.status == 400
    assert profile_routes.KEEP in json.loads(response.body)["error"]
    assert written(root, "implementer") == before


# --- 3. restore: the approved text, and only where it is the baseline ---------


def test_restore_rewrites_the_prompt_from_the_approved_text(root, db_connect,
                                                             monkeypatch):
    record(root, digest(APPROVED_TEXT))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)
    approved(db_connect)

    response = decide(root, "implementer", choice=profile_routes.RESTORE,
                      monkeypatch=monkeypatch, db=db_connect)

    assert response.status == 200, response.body
    answer = json.loads(response.body)
    assert answer["choice"] == profile_routes.RESTORE
    assert answer["prompt"] == "prompts/implementer.md"
    assert answer["prompt_base_sha256"] == digest(APPROVED_TEXT.encode("utf-8"))
    assert answer["default_changed"] == {}
    # The exact bytes the approval wrote: no line ending invented, no newline.
    assert prompt_bytes(root) == APPROVED_TEXT.encode("utf-8")
    assert saved(root)["prompt_base_sha256"] == digest(APPROVED_TEXT.encode("utf-8"))


def test_restore_is_refused_by_name_where_no_approved_text_exists(
        root, db_connect, monkeypatch):
    record(root, digest(APPROVED_TEXT))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)
    before, prompt = written(root, "implementer"), prompt_bytes(root)

    response = decide(root, "implementer", choice=profile_routes.RESTORE,
                      monkeypatch=monkeypatch, db=db_connect)

    assert response.status == 409
    error = json.loads(response.body)["error"]
    assert "restore" in error and "no approved Worker proposal" in error, error
    assert written(root, "implementer") == before
    assert prompt_bytes(root) == prompt


def test_restore_is_refused_where_the_approved_text_is_not_the_baseline(
        root, db_connect, monkeypatch):
    """A text the profile was not written against is never written: no invention."""
    record(root, digest(b"the text the profile recorded\n"))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)
    approved(db_connect)  # the row's bytes are APPROVED_TEXT, not the recorded base
    prompt = prompt_bytes(root)

    response = decide(root, "implementer", choice=profile_routes.RESTORE,
                      monkeypatch=monkeypatch, db=db_connect)

    assert response.status == 409
    error = json.loads(response.body)["error"]
    assert "restore" in error and "not the text this profile was written against" in error
    assert prompt_bytes(root) == prompt, "the unapproved text was not written"


def test_restore_is_refused_without_the_queue(root, monkeypatch):
    record(root, digest(APPROVED_TEXT))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)
    prompt = prompt_bytes(root)

    response = decide(root, "implementer", choice=profile_routes.RESTORE,
                      monkeypatch=monkeypatch)

    assert response.status == 409
    assert "restore" in json.loads(response.body)["error"]
    assert prompt_bytes(root) == prompt


def test_a_failed_profile_write_puts_the_restored_prompt_back(root, db_connect,
                                                              monkeypatch):
    """The prompt and the profile are one pair: a failed save restores the text."""
    record(root, digest(APPROVED_TEXT))
    (root / "prompts" / "implementer.md").write_bytes(MOVED_PROMPT)
    approved(db_connect)
    before = written(root, "implementer")
    real_replace = profile_routes.os.replace

    def refuse_the_profile(source, target):
        if Path(target).name == "implementer.yaml":
            raise OSError("the disk is full")
        return real_replace(source, target)

    monkeypatch.setattr(profile_routes.os, "replace", refuse_the_profile)
    response = decide(root, "implementer", choice=profile_routes.RESTORE,
                      monkeypatch=monkeypatch, db=db_connect)

    assert response.status == 500
    assert prompt_bytes(root) == MOVED_PROMPT, "the prompt is the prompt it was"
    assert written(root, "implementer") == before


# --- 4. an ordinary save writes no prompt, and keeps the record it can keep ----


def test_an_ordinary_save_keeps_the_recorded_base_and_touches_no_prompt(
        root, monkeypatch):
    base = digest(FIXTURE_PROMPT)
    record(root, base)
    prompt = prompt_bytes(root)

    response = put(root, "implementer", profile_body(base), monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert json.loads(response.body) == {"ok": True}
    assert saved(root)["prompt_base_sha256"] == base
    assert prompt_bytes(root) == prompt


def test_an_ordinary_save_that_names_another_prompt_drops_the_old_base(root,
                                                                      monkeypatch):
    """A base is of the bytes it was recorded for; a new prompt never inherits it."""
    (root / "prompts" / "other.md").write_text("Another prompt.\n", encoding="utf-8")
    record(root, digest(FIXTURE_PROMPT))

    response = put(root, "implementer",
                   profile_body(system_prompt="prompts/other.md"),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert "prompt_base_sha256" not in saved(root)


def test_a_choice_emits_the_decision_it_took(root, monkeypatch):
    """AGENTS.md section 9: the human's press is a decision, and it is reported."""
    events = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda *args, **kwargs: events.append((args, kwargs)))

    decide(root, "implementer", choice=profile_routes.KEEP, monkeypatch=monkeypatch)

    assert any(args[0] == "panel" and args[1] == "panel.profile_default_kept"
               and kwargs.get("name") == "implementer"
               for args, kwargs in events), events


# ---------------------------------------------------------------------------
# A custom profile saves with the scope and Stage types its file names
#
# The defect measured on 2026-11-11: ``GET /api/profiles/<name>`` serves the six
# required fields and neither ``scope`` nor ``stages``, the editor returns
# exactly what it was given, and ``validate`` refuses a profile that is not a
# shipped built-in and declares no scope. So the panel could not save any of the
# custom profiles a project's roster names. The fix is the save's own carry: what
# the file already names is read *before* ``validate``, so the validator sees the
# scope the file has — and a body that names either key still wins.

def custom(root, *, scope=SCOPE, stages=("implementation", "test")) -> dict:
    """Write a custom profile's file in the shape an approval writes one.

    A project scope, and the Stage types the profile serves — the second way
    to say ``stage``, which the editor neither shows nor draws. The same rules
    hold one stage further down: a custom profile names one project, or it is not
    a custom profile this deployment may run.
    """
    data = {
        "name": "expert",
        "stage": "implementation",
        "system_prompt": "prompts/implementer.md",
        "allowed_tools": ["read_file", "write_file"],
        "max_turns": 30,
        "timeout": 1200,
    }
    if scope is not None:
        data["scope"] = scope
    if stages is not None:
        data["stages"] = list(stages)
    (root / "profiles" / "expert.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return data


def editor_body(root, monkeypatch, name="expert", **over) -> dict:
    """Exactly what the editor PUTs: the six fields ``GET`` served it, and nothing.

    The round trip is the defect's own shape — the view names no ``scope`` and no
    ``stages`` (``view-profiles.js``), so the body is what the route answered and
    the human's one edit.
    """
    served = json.loads(call(root, "GET", f"/api/profiles/{name}", session="s",
                             monkeypatch=monkeypatch).body)["profile"]
    return dict(served, **over)


def test_a_custom_profile_saves_with_the_scope_and_stages_its_file_names(
        root, monkeypatch):
    """The served six fields go back, and the file keeps what it states.

    This is the panel's own round trip: GET answers the six required fields, the
    editor returns those six, and the save must not lose ``scope``
    or ``stages`` — a custom profile's ``scope`` is the key ``validate`` refuses a
    file for, and the Stage list is the second Stage type the editor never draws.
    """
    custom(root)
    body = editor_body(root, monkeypatch)
    assert set(body) == set(FIELDS), "the route serves the six required fields"

    response = put(root, "expert", dict(body, max_turns=31), monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    saved_file = yaml.safe_load(written(root, "expert"))
    assert saved_file["scope"] == SCOPE
    assert saved_file["stages"] == ["implementation", "test"]
    assert saved_file["stage"] == "implementation"
    assert saved_file["max_turns"] == 31
    # The file is still one the loader — the builder's own reader — accepts, with
    # the scope a custom profile must name.
    read_back = profiles.load_profile(root / "profiles" / "expert.yaml", root=root)
    assert read_back["scope"] == SCOPE
    assert read_back["max_turns"] == 31


def test_a_body_that_names_a_scope_still_writes_that_scope(root, monkeypatch):
    """The human's body wins: the carry fills in only the keys it does not name."""
    custom(root)  # the file says project:acme

    response = put(root, "expert",
                   dict(editor_body(root, monkeypatch), scope="project:other"),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    saved_file = yaml.safe_load(written(root, "expert"))
    assert saved_file["scope"] == "project:other"
    assert saved_file["stages"] == ["implementation", "test"]


def test_a_body_that_names_stages_still_writes_those_stages(root, monkeypatch):
    """The carry is for both keys: a body that names ``stages`` is the file's."""
    custom(root)  # the file serves implementation and test

    response = put(root, "expert",
                   dict(editor_body(root, monkeypatch), stage="test",
                        stages=["test"]),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    saved_file = yaml.safe_load(written(root, "expert"))
    assert saved_file["stage"] == "test"
    assert saved_file["stages"] == ["test"]
    assert saved_file["scope"] == SCOPE


def test_a_new_custom_profile_that_names_no_scope_is_still_refused(root, monkeypatch):
    """The carry is the file's, never an invention: validate's refusal stands.

    There is no global scope for a custom profile, so a profile
    the tree does not hold and a body that names no scope is the refusal it
    always was — the repair makes existing files saveable, not new ones unscoped.
    """
    body = {key: valid("fresh")[key] for key in FIELDS}  # exactly the editor's six

    response = put(root, "fresh", body, monkeypatch=monkeypatch)

    assert response.status == 400
    assert "declares no scope" in json.loads(response.body)["error"]
    assert written(root, "fresh") is None


# --- 5. the version a save names -----------------------------------------------
#
# A profile file is a revisioned settings block: ``GET /api/profiles/<name>``
# answers the sha256 of the bytes the file holds, a save names that version back
# as ``base_version``, and a save whose base is no longer the file's is refused
# by the route and written nowhere. A body that names no version stays the
# ordinary editor save — the compatibility shape, pinned here.


def served_version(root, name="implementer", *, monkeypatch) -> str:
    """The version the read route serves for one block — the base a save names."""
    response = call(root, "GET", f"/api/profiles/{name}", session="s",
                    monkeypatch=monkeypatch)
    assert response.status == 200, response.body
    return json.loads(response.body)["version"]


def test_the_view_serves_the_sha256_of_the_bytes_the_file_holds(root, monkeypatch):
    path = root / "profiles" / "implementer.yaml"

    assert served_version(root, monkeypatch=monkeypatch) == \
        hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_version_moves_when_the_file_moves(root, monkeypatch):
    before = served_version(root, monkeypatch=monkeypatch)

    record(root, max_turns=41)

    assert served_version(root, monkeypatch=monkeypatch) != before


def test_a_save_naming_the_current_version_writes(root, monkeypatch):
    base = served_version(root, monkeypatch=monkeypatch)

    response = put(root, "implementer",
                   dict(profile_body(), max_turns=39, base_version=base),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert saved(root)["max_turns"] == 39


def test_a_save_naming_a_stale_version_is_a_conflict_by_name_and_writes_nothing(
        root, monkeypatch):
    stale = served_version(root, monkeypatch=monkeypatch)
    assert put(root, "implementer", dict(profile_body(), max_turns=39),
               monkeypatch=monkeypatch).status == 200
    before = written(root, "implementer")

    response = put(root, "implementer",
                   dict(profile_body(), max_turns=38, base_version=stale),
                   monkeypatch=monkeypatch)

    assert response.status == 409, response.body
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["conflict"] is True
    assert body["block"] == "implementer"
    assert "conflict" in body["error"]
    assert "implementer" in body["error"]
    assert "nothing was written" in body["error"]
    assert written(root, "implementer") == before, "a stale save wrote its body"


def test_a_save_naming_no_version_is_answered_as_it_is_today(root, monkeypatch):
    served_version(root, monkeypatch=monkeypatch)  # read, and deliberately unnamed
    assert put(root, "implementer", dict(profile_body(), max_turns=39),
               monkeypatch=monkeypatch).status == 200

    response = put(root, "implementer", dict(profile_body(), max_turns=38),
                   monkeypatch=monkeypatch)

    assert response.status == 200, response.body
    assert saved(root)["max_turns"] == 38, \
        "no version named: the save is the unconditional write it always was"


def test_one_blocks_version_does_not_let_another_block_save(root, monkeypatch):
    """One save bar belongs to one block: a version names its own file only."""
    assert put(root, "expert", dict(valid("expert"), scope=SCOPE),
               monkeypatch=monkeypatch).status == 200
    one = served_version(root, "implementer", monkeypatch=monkeypatch)
    two = served_version(root, "expert", monkeypatch=monkeypatch)
    assert one != two

    response = put(root, "implementer",
                   dict(profile_body(), max_turns=39, base_version=two),
                   monkeypatch=monkeypatch)

    assert response.status == 409, response.body
    assert json.loads(response.body)["block"] == "implementer"
    assert saved(root)["max_turns"] == 40


# --- The editor offers every tool a profile may carry -----------------------------


def _view_tools() -> list[str]:
    """The tool names the profile editor draws a checkbox for, in its order."""
    import re

    source = (REPO / "planner_panel" / "public" / "view-profiles.js").read_text(
        encoding="utf-8")
    block = source.partition("const TOOLS = [")[2].partition("];")[0]
    return re.findall(r"\[\s*'([a-z_]+)'\s*,", block)


def test_the_editor_draws_a_box_for_every_tool_a_profile_may_carry():
    """The editor saves only the tools it drew a box for: a tool a profile may
    carry and the editor does not know would be dropped from the file by the
    human's next save of an unrelated field."""
    assert sorted(_view_tools()) == sorted(profiles.TOOLS)
