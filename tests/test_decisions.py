"""tests/test_decisions.py — the Decision Record, read from a tree.

One Markdown file in a Target Project's repository holds its decisions, each
with a link to where the decision lives. ``agentctl/decisions.py`` reads it:
the entries, the paths they link, which of those the commit does not hold, and
the text an agent is given. No model, no Git, no database — a tree on disk in,
plain data out.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import decisions  # noqa: E402

RECORD = """\
# Decisions

Start here. Every entry links the place where it lives.

## D1 — The architecture is modelled in Structurizr

The model is [the workspace](docs/architecture/workspace.dsl). Read it before
you add a module; the human changes it.

## D2: Amounts are read as the contract says

See [FORMAT](docs/FORMAT.md#betrag) and the [glossary](/docs/GLOSSARY.md).
The upstream description is at [bmd.com](https://www.bmd.com/) — not a file.

## How we name things

No id, still an entry: [the names](docs/names.md).

```markdown
## D99 — not an entry
[not a link](docs/missing-in-a-fence.md)
```
"""


def tree_with(tmp_path, files: dict) -> Path:
    for name, content in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return tmp_path


def full_tree(tmp_path) -> Path:
    return tree_with(tmp_path, {
        "DECISIONS.md": RECORD,
        "docs/architecture/workspace.dsl": "workspace {}\n",
        "docs/FORMAT.md": "# Format\n",
        "docs/GLOSSARY.md": "# Glossary\n",
        "docs/names.md": "# Names\n",
    })


# --- the entries and their links --------------------------------------------


def test_an_entry_is_a_level_two_heading_known_by_its_id():
    found = decisions.entries(RECORD)

    assert [(entry["id"], entry["title"]) for entry in found] == [
        ("D1", "The architecture is modelled in Structurizr"),
        ("D2", "Amounts are read as the contract says"),
        (None, "How we name things"),
    ]


def test_an_entrys_links_are_the_repository_paths_it_links():
    found = {entry["id"] or entry["title"]: entry["links"]
             for entry in decisions.entries(RECORD)}

    assert found["D1"] == ["docs/architecture/workspace.dsl"]
    # An anchor is dropped, a leading slash means the repository root, and a
    # web address is not a file.
    assert found["D2"] == ["docs/FORMAT.md", "docs/GLOSSARY.md"]
    assert found["How we name things"] == ["docs/names.md"]


def test_a_fenced_block_holds_no_entry_and_no_link():
    found = decisions.entries(RECORD)

    assert "D99" not in [entry["id"] for entry in found]
    assert "docs/missing-in-a-fence.md" not in decisions.links(found)


def test_a_link_is_resolved_from_the_records_own_directory():
    text = "## D1 — one\n\n[a](../src/app.py) [b](notes/x.md) [c](/README.md)\n"

    found = decisions.entries(text, "docs/DECISIONS.md")

    assert found[0]["links"] == ["src/app.py", "docs/notes/x.md", "README.md"]


def test_a_link_above_the_first_heading_is_not_lost():
    found = decisions.entries("See [the brief](BRIEF.md).\n\n## D1 — one\n")

    assert found[0] == {"id": None, "title": "", "links": ["BRIEF.md"]}
    assert found[1]["id"] == "D1"


# --- reading a tree ----------------------------------------------------------


def test_a_record_whose_links_all_resolve_is_valid_and_hashed(tmp_path):
    record = decisions.read(full_tree(tmp_path))

    assert record["status"] == "valid"
    assert record["sha256"] == hashlib.sha256(RECORD.encode()).hexdigest()
    assert record["text"] == RECORD
    assert record["links"] == ["docs/architecture/workspace.dsl", "docs/FORMAT.md",
                               "docs/GLOSSARY.md", "docs/names.md"]
    assert record["broken"] == [] and record["unlinked"] == []


def test_a_link_to_a_path_the_commit_does_not_hold_is_broken(tmp_path):
    tree = full_tree(tmp_path)
    (tree / "docs/GLOSSARY.md").unlink()

    record = decisions.read(tree)

    assert record["status"] == "valid"
    assert record["broken"] == ["docs/GLOSSARY.md"]


def test_a_link_that_climbs_out_of_the_repository_is_broken(tmp_path):
    tree = tree_with(tmp_path, {"DECISIONS.md": "## D1\n[up](../../etc/passwd)\n"})

    record = decisions.read(tree)

    assert record["broken"] == ["../../etc/passwd"]


def test_a_directory_is_something_a_link_may_name(tmp_path):
    tree = tree_with(tmp_path, {"DECISIONS.md": "## D1\n[docs](docs/)\n",
                                "docs/a.md": "a\n"})

    assert decisions.read(tree)["broken"] == []


def test_a_file_the_project_switched_on_and_the_record_does_not_link(tmp_path):
    tree = full_tree(tmp_path)

    linked = decisions.read(tree, expected=["docs/architecture/workspace.dsl"])
    unlinked = decisions.read(tree, expected=["docs/other/workspace.dsl", None])

    assert linked["unlinked"] == []
    assert unlinked["unlinked"] == ["docs/other/workspace.dsl"]


def test_a_tree_without_the_file_answers_absent(tmp_path):
    record = decisions.read(tree_with(tmp_path, {"README.md": "x\n"}))

    assert record["status"] == "absent"
    assert record["sha256"] is None and record["entries"] == []


def test_a_record_that_is_not_text_or_too_large_is_invalid(tmp_path):
    (tmp_path / "DECISIONS.md").write_bytes(b"\xff\xfe\x00decisions")
    assert decisions.read(tmp_path)["status"] == "invalid"
    assert "UTF-8" in decisions.read(tmp_path)["error"]

    (tmp_path / "DECISIONS.md").write_text(
        "x" * (decisions.RECORD_LIMIT_BYTES + 1), encoding="utf-8")
    large = decisions.read(tmp_path)
    assert large["status"] == "invalid" and "at most" in large["error"]


def test_a_path_outside_the_tree_is_never_read(tmp_path):
    (tmp_path / "secret.md").write_text("## D1\n", encoding="utf-8")
    inner = tmp_path / "tree"
    inner.mkdir()

    assert decisions.read(inner, "../secret.md")["status"] == "absent"
    assert decisions.read(inner, "/etc/hostname")["status"] == "absent"


def test_the_facts_of_a_record_carry_everything_but_its_text(tmp_path):
    record = decisions.read(full_tree(tmp_path))

    facts = decisions.facts(record)

    assert "text" not in facts
    assert facts["sha256"] == record["sha256"] and facts["status"] == "valid"
    assert [entry["id"] for entry in facts["entries"]] == ["D1", "D2", None]


# --- what an agent is given --------------------------------------------------


def test_an_agent_is_given_the_text_and_what_the_link_check_found(tmp_path):
    tree = full_tree(tmp_path)
    (tree / "docs/names.md").unlink()
    record = decisions.read(tree, expected=["docs/c4/workspace.dsl"])

    carried = decisions.carried(record)

    assert carried.startswith("# Decisions")
    assert "## D1 — The architecture is modelled in Structurizr" in carried
    assert "name no file at this commit: `docs/names.md`" in carried
    assert "not linked from it: `docs/c4/workspace.dsl`" in carried


def test_a_long_record_is_cut_and_says_where_the_rest_is(tmp_path):
    (tmp_path / "DECISIONS.md").write_text(
        "## D1 — one\n" + "word " * 4000, encoding="utf-8")

    carried = decisions.carried(decisions.read(tmp_path), limit=500)

    assert len(carried) < 600
    assert carried.endswith("[cut at 500 characters — read `DECISIONS.md` for the rest]")


def test_an_absent_or_unreadable_record_is_said_not_passed_over(tmp_path):
    absent = decisions.carried(decisions.read(tmp_path))
    assert "`DECISIONS.md`" in absent and "holds no such file" in absent

    (tmp_path / "DECISIONS.md").write_bytes(b"\xff\xfe")
    invalid = decisions.carried(decisions.read(tmp_path))
    assert "could not be read" in invalid


def test_a_project_that_has_not_opted_in_is_given_nothing():
    assert decisions.carried(None) == ""


# --- a change that removes what an entry links -------------------------------


def test_removing_a_linked_file_orphans_the_entry_that_links_it(tmp_path):
    record = decisions.read(full_tree(tmp_path))

    found = decisions.orphaned(record, ["docs/FORMAT.md", "src/unrelated.py",
                                        "docs/names.md"])

    assert found == [{"path": "docs/FORMAT.md", "entry": "D2"},
                     {"path": "docs/names.md", "entry": "How we name things"}]
    assert decisions.orphaned(None, ["docs/FORMAT.md"]) == []
    assert decisions.orphaned(decisions.read(tmp_path / "nowhere"), ["a"]) == []
