"""tests/test_public_source_case.py — the case manifest, and a case
that proves its own red→green.

A Public-Source Case is a committed manifest
naming the upstream repository, the pre-fix commit, the issue's text, the
Acceptance Command, the Agent Profiles and the plan shape, and it is used only
after its held-back test has been shown to fail at the base commit and pass at
the fix commit, both read from JUnit reports.

The screening is proven against a **local fixture repository this test creates**
(no network, no Forgejo, no model): ``screen()`` takes the clone URL as an
argument precisely so it can. The fixture's base commit is green on its own — the
held-back test file exists only at the fix commit — so a screen that read the
base export alone (without the fix commit's test files written in by ref) would
refuse it. That is what makes these tests evidence for the held-back overlay.

The Docker tests carry ``requires_docker`` and run in the check service, beside
every other gate test.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import cases, junit  # noqa: E402
from _support import _git, image, requires_docker  # noqa: E402,F401

import scripts.screen_case as screen_case  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CASES = REPO / "config" / "cases"

BASE = "a" * 40
FIX = "b" * 40

#: The Acceptance Command of every fixture below. It runs pytest's own JUnit
#: report into the path the gate exports as ``$TOMSQUAD_JUNIT``.
COMMAND = ("python3 -m pytest -q -p no:cacheprovider "
           "--junitxml=$TOMSQUAD_JUNIT tests")

#: The one manifest the repository commits: the worked example. The four cases
#: the human once named here (click #3487, click #2447, pluggy #733 and the
#: upstream-mode `sketchpad`) left with their projects —
#: a case is a project a deployment imports, so its manifest is that
#: deployment's own file and no repository's.
EXAMPLE_CASE = "_example.yaml"


# --- the manifest (PART 1) ------------------------------------------------------


def _raw(**overrides) -> dict:
    raw = {
        "slug": "click-9999",
        # The pair the case's IMPORT creates, never the upstream pair the clone
        # address names.
        "repo": "tomsquad-public/click-9999",
        "clone_addr": "https://github.com/pallets/click.git",
        "base_commit": BASE,
        "fix_commit": FIX,
        "test_paths": ["tests/test_utils.py"],
        "test_command": ("python3 -m pytest -q -p no:cacheprovider "
                         "--junitxml=$TOMSQUAD_JUNIT tests/test_utils.py"),
        "issue": "config/cases/click-9999/issue.md",
        "profiles": {"test": "testwriter", "implementation": "implementer-small",
                     "report": "reporter"},
        "overlay": "docker/worker/overlays/click.Dockerfile",
    }
    raw.update(overrides)
    return raw


def _manifest(tmp_path, **overrides) -> Path:
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(_raw(**overrides), sort_keys=False),
                    encoding="utf-8")
    return path


def test_load_case_returns_exactly_the_case_keys(tmp_path):
    case = cases.load_case(_manifest(tmp_path))
    assert tuple(case) == cases.CASE_KEYS


def test_load_case_reads_every_value_it_was_given(tmp_path):
    case = cases.load_case(_manifest(tmp_path))
    assert case["slug"] == "click-9999"
    assert case["repo"] == "tomsquad-public/click-9999"
    assert case["clone_addr"] == "https://github.com/pallets/click.git"
    assert (case["base_commit"], case["fix_commit"]) == (BASE, FIX)
    assert case["test_paths"] == ["tests/test_utils.py"]
    assert case["profiles"] == {"test": "testwriter",
                                "implementation": "implementer-small",
                                "report": "reporter"}
    assert case["overlay"] == "docker/worker/overlays/click.Dockerfile"
    assert case["issue"] == "config/cases/click-9999/issue.md"


# `mode` is the case kind, not a required value: an
# absent mode is the historical case, so manifests without one keep
# their meaning. A manifest that names the wrong keys for its mode is refused by
# name, which `tests/test_public_source_upstream.py` proves.
@pytest.mark.parametrize("key", [k for k in cases.CASE_KEYS if k != "mode"])
def test_load_case_refuses_a_manifest_without_a_key_by_name(tmp_path, key):
    raw = _raw()
    del raw[key]
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(path)

    assert key in str(caught.value), str(caught.value)


def test_load_case_refuses_an_empty_value_by_name(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, fix_commit="   "))

    assert "fix_commit" in str(caught.value)


def test_load_case_refuses_a_clone_addr_that_is_not_https(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path,
                                  clone_addr="git://github.com/pallets/click.git"))

    assert "https" in str(caught.value)
    assert "git://github.com/pallets/click.git" in str(caught.value)


@pytest.mark.parametrize("clone_addr", ["https://github.com/pallets/click.git",
                                        "https://github.com/pallets/click"])
def test_load_case_refuses_a_repo_that_is_its_clone_addrs_upstream_pair(
        tmp_path, clone_addr):
    """`repo` is the pair the IMPORT creates, never the upstream pair.

    The mistake this refuses is the one that made two cases one repository: each
    click case declared `repo: pallets/click`, so both imported into one pair and
    the resolution could not tell them apart. One sentence, naming both values.
    """
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, repo="pallets/click",
                                  clone_addr=clone_addr))

    message = str(caught.value)
    assert "repo" in message, message
    assert "pallets/click" in message, message
    assert "import" in message, message
    assert "its own pair" in message, message
    assert "\n" not in message, "a refusal is one sentence, never a traceback"


@pytest.mark.parametrize("repo", ["tomsquad-public/click-9999",
                                  "tomsquad-public/click-9999b"])
def test_load_case_accepts_a_repo_that_is_not_its_clone_addrs_pair(tmp_path, repo):
    """Two cases from one upstream repository are two pairs, and both load."""
    case = cases.load_case(_manifest(tmp_path, repo=repo))

    assert case["repo"] == repo
    assert case["clone_addr"] == "https://github.com/pallets/click.git"


def test_load_case_refuses_a_slug_outside_the_projects_rule(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, slug="Click_9999"))

    assert "slug" in str(caught.value)


def test_load_case_refuses_a_repo_that_is_not_an_owner_name_pair(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, repo="click"))

    assert "repo" in str(caught.value)


def test_load_case_refuses_an_acceptance_command_without_the_junit_path(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path,
                                  test_command="python3 -m pytest -q tests"))

    assert "$TOMSQUAD_JUNIT" in str(caught.value)


def test_load_case_refuses_a_glob_in_test_paths(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, test_paths=["tests/test_*.py"]))

    assert "tests/test_*.py" in str(caught.value)


def test_load_case_refuses_a_test_path_that_escapes_the_repository(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, test_paths=["../test_x.py"]))

    assert "../test_x.py" in str(caught.value)


def test_load_case_refuses_profiles_that_are_not_a_stage_mapping(tmp_path):
    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_case(_manifest(tmp_path, profiles=["testwriter"]))

    assert "profiles" in str(caught.value)


def test_load_all_skips_the_example_and_refuses_a_duplicate_slug(tmp_path):
    directory = tmp_path / "cases"
    directory.mkdir()
    (directory / "_example.yaml").write_text("this: is a template, not a case\n",
                                             encoding="utf-8")

    assert cases.load_all(directory) == []

    (directory / "one.yaml").write_text(
        yaml.safe_dump(_raw(slug="same-slug"), sort_keys=False), encoding="utf-8")
    (directory / "two.yaml").write_text(
        yaml.safe_dump(_raw(slug="same-slug"), sort_keys=False), encoding="utf-8")

    with pytest.raises(cases.CaseRefused) as caught:
        cases.load_all(directory)

    assert "duplicate slug" in str(caught.value)


def test_held_back_reads_the_fix_commits_test_files_as_bytes():
    calls: list[tuple[str, str]] = []

    def read_ref(path: str, ref: str) -> bytes:
        calls.append((path, ref))
        return f"the fix commit's {path}".encode()

    case = {"fix_commit": FIX, "test_paths": ["tests/a.py", "tests/b.py"]}
    held = cases.held_back(case, read_ref=read_ref)

    assert held == {"tests/a.py": b"the fix commit's tests/a.py",
                    "tests/b.py": b"the fix commit's tests/b.py"}
    assert calls == [("tests/a.py", FIX), ("tests/b.py", FIX)]
    assert all(isinstance(content, bytes) for content in held.values())


# --- the named cases -------------------------------------------------------------


def test_the_example_case_exists_with_its_issue_text_and_overlay():
    """The manifest the repository ships, with the issue text and everything pinned.

    The repository names no case of its own: ``load_all`` answers an
    empty list, and what is asserted below is asserted of the worked example,
    which the loader accepts as it stands.

    The per-case assertions split on the manifest's own ``mode``: an
    **upstream** case has no held-back triple — ``agentctl/cases.py`` refuses one that
    names ``base_commit``, ``fix_commit`` or ``test_paths``, and resolves its base
    at the start of a run — so this test asserts the opposite of the historical
    assertions for it rather than demanding keys its own validator forbids.
    """
    assert cases.load_all(CASES) == []
    loaded = [cases.load_case(CASES / EXAMPLE_CASE)]

    for case in loaded:
        issue = REPO / case["issue"]
        assert issue.is_file(), f"{case['slug']}: no issue text at {case['issue']}"
        assert issue.read_text(encoding="utf-8").strip()
        assert "$TOMSQUAD_JUNIT" in case["test_command"], case["slug"]
        assert case["overlay"], case["slug"]
        assert case["profiles"], case["slug"]

        if case.get("mode") == "upstream":
            # Its base is today's default branch tip, taken when a run starts,
            # and it has no fix commit and no held-back test to name.
            assert not case.get("test_paths"), case["slug"]
            assert not case.get("base_commit"), case["slug"]
            assert not case.get("fix_commit"), case["slug"]
            continue

        assert case["test_paths"], case["slug"]
        assert all("*" not in path and "?" not in path for path in case["test_paths"])
        for key in ("base_commit", "fix_commit"):
            sha = case[key]
            assert len(sha) == 40 and all(c in "0123456789abcdef" for c in sha), \
                f"{case['slug']}: {key} is not a commit sha: {sha!r}"
        assert case["base_commit"] != case["fix_commit"], case["slug"]


# --- the line the screening may not cross ----------------------------------------


def test_cases_module_reaches_no_network_and_defines_no_engine_entry_point():
    """No model, no token, no network; no carry/run_stage/execute_task/run_worker."""
    source = Path(cases.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(cases.__file__))

    imported: set[str] = set()
    identifiers: set[str] = set()
    functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.add(node.name)

    forbidden_modules = ("http", "urllib", "socket", "requests", "agentctl.model",
                         "agentctl.agent", "agentctl.carry")
    assert not {name for name in imported if name in forbidden_modules}, imported
    assert functions.isdisjoint({"carry", "run_stage", "execute_task", "run_worker"})
    assert [name for name in identifiers if "push" in name.lower()] == []
    assert [name for name in identifiers if "merge" in name.lower()] == []
    assert cases.COMPONENT == "cases"


# --- the screening against a local fixture (PART 2) ------------------------------


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> None:
    _git("add", "-A", cwd=root)
    _git("-c", "user.email=case@localhost", "-c", "user.name=case",
         "commit", "-m", message, cwd=root)


def _sha(root: Path, ref: str) -> str:
    return _git("rev-parse", ref, cwd=root).stdout.strip()


def _fixture(tmp_path, *, base_source: str, fix_source: str, fix_test: str):
    """A two-commit repository: the fix commit adds the held-back test file.

    The base commit is green on its own — the held-back file exists only at the
    fix commit — so the base run is red only when the fix commit's test files are
    written in by ref. That is the property every Docker test below relies on.
    """
    root = tmp_path / "fixture"
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)],
                   capture_output=True, check=True)
    _write(root, "widget.py", base_source)
    _write(root, "tests/test_smoke.py",
           "import widget\n\n\ndef test_smoke():\n"
           "    assert widget.answer() is not None\n")
    _commit(root, "base")
    base = _sha(root, "HEAD")

    _write(root, "widget.py", fix_source)
    _write(root, "tests/test_exact.py", fix_test)
    _commit(root, "fix")
    fix = _sha(root, "HEAD")
    return root, base, fix


def _passing_extra() -> str:
    return ("import widget\n\n\ndef test_exact():\n"
            "    assert widget.answer() == 1\n")


def _failing_extra() -> str:
    return ("import widget\n\n\ndef test_exact():\n"
            "    assert widget.answer() == 2\n")


@requires_docker
def test_screen_proves_red_green_against_a_local_fixture(image, tmp_path):
    """Red at the base (with the fix's test written in), green at the fix."""
    root, base, fix = _fixture(tmp_path, base_source="def answer():\n    return 1\n",
                               fix_source="def answer():\n    return 2\n",
                               fix_test=_failing_extra())

    result = cases.screen(str(root), base, fix, ["tests/test_exact.py"], COMMAND,
                          image=image, deps=None)

    assert result["reproduced"] is True
    assert result["refusal"] == ""
    assert result["base"]["tests"] >= 1
    assert result["base"]["failures"] + result["base"]["errors"] >= 1
    assert result["fix"]["exit_code"] == 0
    assert result["fix"]["failures"] == 0
    assert result["fix"]["errors"] == 0
    assert result["fix"]["tests"] >= result["base"]["tests"]
    # Both reports are kept, and both are the gate's own JUnit shape.
    assert junit.parse(result["base"]["report"]).failures >= 1
    assert junit.parse(result["fix"]["report"]).failures == 0


@requires_docker
def test_screen_refuses_a_case_that_is_not_red_at_the_base(image, tmp_path):
    """The added test passes at the base too: there is nothing to solve."""
    root, base, fix = _fixture(tmp_path, base_source="def answer():\n    return 1\n",
                               fix_source="def answer():\n    return 1\n",
                               fix_test=_passing_extra())

    result = cases.screen(str(root), base, fix, ["tests/test_exact.py"], COMMAND,
                          image=image, deps=None)

    assert result["reproduced"] is False
    refusal = result["refusal"]
    assert "base" in refusal, refusal
    # One sentence naming the transition and both JUnit counts.
    assert "fix" in refusal, refusal
    assert "\n" not in refusal, refusal


@requires_docker
def test_screen_case_cli_writes_both_reports(image, tmp_path, capsys):
    """The CLI writes base.xml and fix.xml beside the case and exits zero."""
    root, base, fix = _fixture(tmp_path, base_source="def answer():\n    return 1\n",
                               fix_source="def answer():\n    return 2\n",
                               fix_test=_failing_extra())
    screening = tmp_path / "screening"

    code = screen_case.main([
        "--clone-url", str(root), "--base-commit", base, "--fix-commit", fix,
        "--test-paths", "tests/test_exact.py", "--test-command", COMMAND,
        "--image", image, "--screening-dir", str(screening),
    ])

    assert code == 0
    assert (screening / "base.xml").is_file()
    assert (screening / "fix.xml").is_file()
    assert junit.parse((screening / "base.xml").read_bytes()).failures >= 1
    assert junit.parse((screening / "fix.xml").read_bytes()).failures == 0
    assert "red" in capsys.readouterr().out


@requires_docker
def test_screen_case_cli_refuses_with_one_sentence_and_keeps_the_reports(
        image, tmp_path, capsys):
    """A case that never goes green is refused, with both reports as evidence."""
    root, base, fix = _fixture(tmp_path, base_source="def answer():\n    return 1\n",
                               fix_source="def answer():\n    return 1\n",
                               fix_test=_failing_extra())
    screening = tmp_path / "screening"

    code = screen_case.main([
        "--clone-url", str(root), "--base-commit", base, "--fix-commit", fix,
        "--test-paths", "tests/test_exact.py", "--test-command", COMMAND,
        "--image", image, "--screening-dir", str(screening),
    ])

    assert code == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1, f"a refusal is one sentence, not {len(lines)}: {lines}"
    assert "fix" in lines[0], lines
    assert "Traceback" not in lines[0]
    assert (screening / "base.xml").is_file()
    assert (screening / "fix.xml").is_file()


# --- the --case form -------------------------------------------------------------
# The defect these tests pin: the ``--case`` form read
# the manifest's repo and overlay but passed the *CLI's* (absent) ``--base-commit``
# and ``--fix-commit`` into ``cases.screen``, so it always exited "the screening
# names no base_commit" whatever the manifest said. The proof asserts on the
# arguments ``screen`` receives — not on a second copy of the CLI — and on the two
# reports it writes beside the case it names.


def _case_dir(tmp_path, monkeypatch, **overrides):
    """A cases directory holding one manifest, and a forge resolved without one."""
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    data = _raw(**overrides)
    (cases_dir / f"{data['slug']}.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    token_file = tmp_path / "forgejo-bot-token"
    token_file.write_text("test-token", encoding="utf-8")
    monkeypatch.setattr(screen_case, "CASES_DIR", cases_dir)
    monkeypatch.setattr(screen_case.config, "forgejo", lambda: SimpleNamespace(
        internal_url="http://forge.test:3000/", bot_user="tsq-bot",
        bot_token_path=str(token_file)))
    monkeypatch.setattr(screen_case, "_case_image", lambda case: "tsq-case-image")
    return cases_dir, data


def _record_screen(monkeypatch, result):
    """Replace ``cases.screen`` with a recorder; return the dict it fills in."""
    seen: dict = {}

    def recorder(clone_url, base_commit, fix_commit, test_paths, test_command,
                 *, image, deps):
        seen.update(clone_url=clone_url, base_commit=base_commit,
                    fix_commit=fix_commit, test_paths=test_paths,
                    test_command=test_command, image=image, deps=deps)
        return result

    monkeypatch.setattr(cases, "screen", recorder)
    return seen


def _ok_result() -> dict:
    return {
        "reproduced": True,
        "refusal": "",
        "base": {"tests": 3, "failures": 1, "errors": 0, "report": b"<base report/>"},
        "fix": {"tests": 4, "failures": 0, "errors": 0, "report": b"<fix report/>"},
    }


def test_screen_case_case_form_passes_the_manifests_own_values(
        tmp_path, monkeypatch, capsys):
    """The ``--case`` form screens the case it names: its own four values."""
    cases_dir, data = _case_dir(tmp_path, monkeypatch)
    seen = _record_screen(monkeypatch, _ok_result())

    code = screen_case.main(["--case", data["slug"]])

    assert code == 0
    assert seen["base_commit"] == data["base_commit"] == BASE
    assert seen["fix_commit"] == data["fix_commit"] == FIX
    assert seen["test_paths"] == data["test_paths"] == ["tests/test_utils.py"]
    assert seen["test_command"] == data["test_command"]
    assert seen["clone_url"].endswith(f"{data['repo']}.git"), seen["clone_url"]
    assert seen["image"] == "tsq-case-image"
    # Both JUnit reports are written beside the case the command names.
    screening = cases_dir / data["slug"] / "screening"
    assert (screening / "base.xml").read_bytes() == b"<base report/>"
    assert (screening / "fix.xml").read_bytes() == b"<fix report/>"
    assert data["slug"] in capsys.readouterr().out


def test_screen_case_case_form_refuses_a_case_that_does_not_reproduce(
        tmp_path, monkeypatch, capsys):
    """A case that does not reproduce exits non-zero with one sentence."""
    cases_dir, data = _case_dir(tmp_path, monkeypatch)
    refusal = ("the case is not red at the base commit "
               "(base 3 tests/0 failures/0 errors; fix 4 tests/0 failures/0 errors)")
    _record_screen(monkeypatch, {
        "reproduced": False,
        "refusal": refusal,
        "base": {"tests": 3, "failures": 0, "errors": 0, "report": b"<base report/>"},
        "fix": {"tests": 4, "failures": 0, "errors": 0, "report": b"<fix report/>"},
    })

    code = screen_case.main(["--case", data["slug"]])

    assert code == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1, f"a refusal is one sentence, not {len(lines)}: {lines}"
    assert "base" in lines[0] and "fix" in lines[0], lines
    assert "Traceback" not in lines[0]
    # The reports survive the refusal: they are the evidence of the transition.
    screening = cases_dir / data["slug"] / "screening"
    assert (screening / "base.xml").is_file()
    assert (screening / "fix.xml").is_file()
