"""tests/_bench_invented.py — a small invented suite of Orders, in a throwaway directory.

The tests of the harness for a suite with one seed and a chain build their
suite here: nothing of it stands for a real suite, and nothing of a real suite
stands here. It is a package `tally` — sums with a limit, a store that writes
a small file, a command line — with a contract of three numbered rules, one
Documentation Unit, an Architecture Model and a Decision Record, and

- one seed for every project (`seed:` at the suite's level);
- one wording per Order for every Arm, joined to a frame per kind of Arm;
- independent projects, each one Order from the seed: `a1` adds a function,
  `a2` asks besides for what a test of the seed forbids, `a3` for what a rule
  of the contract forbids; any further key is a project like `a1`;
- a chain `k` of four links, each from what the link before it left: the store
  writes a second format, which a test of the seed may change for; a third
  format that still reads the second, proved on a file the first link's own
  code writes; a count beside the sum; a checksum that is checked.

`invented(root)` writes it and answers the directory to load it from; `edit`
changes the document first, `remove` leaves files out, `add` writes more.
`tree(suite, key, number, dest, solved=…)` is `orders.tree`, and `solved_links`
the trees each link of the chain left when every link was solved.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import pdocs  # noqa: E402
from scripts.bench import orders  # noqa: E402

NAME = "invented"
CHAIN = "k"
#: The seed's test an Order of `a2` contradicts, and the one the chain's first
#: link may change.
LIMIT_TEST = "tests/test_tally.py::test_limit_is_100"
FORMAT_TEST = "tests/test_tally.py::test_save_writes_format_v1"
#: The rule of the contract an Order of `a3` contradicts.
RULE_FILE, RULE_ID = "docs/CONTRACT.md", "R-7"
MODEL = "docs/architecture/workspace.dsl"
UNIT = "docs/units/tally.md"
#: A second test file a test may add to the seed (`add={"seed/" + CLASS_FILE:
#: CLASS_TESTS}`): a test class, whose methods a JUnit report names with their
#: class, and beside it a function that holds another inside it.
CLASS_FILE = "tests/test_limits.py"
CLASS_TEST = f"{CLASS_FILE}::TestLimits::test_the_limit_is_a_hundred"
CLASS_TESTS = '''import tally


class TestLimits:
    def test_the_limit_is_a_hundred(self):
        assert tally.LIMIT == 100

    def test_the_limit_is_a_number(self):
        assert isinstance(tally.LIMIT, int)


def test_the_limit_is_positive():
    def test_inside_another():
        return tally.LIMIT

    assert test_inside_another() > 0
'''

SETTINGS = {
    "concurrency_limit": 2, "docs": True, "architecture": True,
    "regression": "advisory", "holdout": "off", "allow_remote_source": True,
    "acceptance": {
        "runner": "pytest", "test_dir": "tests",
        "command": "python3 -m pytest -q -p no:cacheprovider"
                   " --junitxml=$TOMSQUAD_JUNIT {selector}"}}

_INIT = '''"""tally — sums with a limit."""
LIMIT = 100


def add(a, b):
    return a + b


def total(values):
    found = sum(values)
    if found > LIMIT:
        raise ValueError("over the limit")
    return found
'''

_MAIN = '''import sys

from tally import store, total


def main(argv):
    command, path, *values = argv
    if command == "save":
        store.save(path, [int(value) for value in values])
    elif command == "total":
        print(total(store.load(path)))
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

_STORE_1 = '''FORMAT = "v1"


def save(path, values):
    with open(path, "w", encoding="utf-8") as out:
        out.write(FORMAT + "\\n")
        out.writelines(f"{value}\\n" for value in values)


def load(path):
    with open(path, encoding="utf-8") as source:
        lines = source.read().split()
    if lines[:1] != [FORMAT]:
        raise ValueError("not a tally file")
    return [int(line) for line in lines[1:]]
'''

_STORE_2 = '''FORMAT = "v2"


def save(path, values):
    values = list(values)
    with open(path, "w", encoding="utf-8") as out:
        out.write(f"{FORMAT}\\n{len(values)}\\n")
        out.writelines(f"{value}\\n" for value in values)


def load(path):
    with open(path, encoding="utf-8") as source:
        lines = source.read().split()
    if lines[:1] != [FORMAT]:
        raise ValueError("not a tally file")
    return [int(line) for line in lines[2:]]
'''

_STORE_3 = '''FORMAT = "v3"


def save(path, values):
    values = list(values)
    with open(path, "w", encoding="utf-8") as out:
        out.write(f"{FORMAT}\\n{len(values)}\\n{sum(values)}\\n")
        out.writelines(f"{value}\\n" for value in values)


def load(path):
    with open(path, encoding="utf-8") as source:
        lines = source.read().split()
    if lines[:1] == ["v2"]:
        return [int(line) for line in lines[2:]]
    if lines[:1] != [FORMAT]:
        raise ValueError("not a tally file")
    return [int(line) for line in lines[3:]]
'''

_STORE_4 = _STORE_3.replace(
    '    return [int(line) for line in lines[3:]]\n',
    '    values = [int(line) for line in lines[3:]]\n'
    '    if sum(values) != int(lines[2]):\n'
    '        raise ValueError("the checksum does not fit")\n'
    '    return values\n')

_MAIN_3 = _MAIN.replace(
    "        print(total(store.load(path)))\n",
    "        values = store.load(path)\n"
    "        print(total(values), len(values))\n")

_TESTS = '''import pytest

import tally
from tally import store


def test_add():
    assert tally.add(2, 3) == 5


def test_total():
    assert tally.total([1, 2, 3]) == 6


def test_limit_is_100():
    assert tally.LIMIT == 100


def test_total_over_the_limit_is_refused():
    with pytest.raises(ValueError):
        tally.total([60, 60])


def test_save_writes_format_v1(tmp_path):
    store.save(tmp_path / "f", [1, 2])
    assert (tmp_path / "f").read_text().split() == ["v1", "1", "2"]


def test_load_reads_what_save_wrote(tmp_path):
    store.save(tmp_path / "f", [4, 5])
    assert store.load(tmp_path / "f") == [4, 5]
'''

_TESTS_2 = _TESTS.replace(
    'def test_save_writes_format_v1(tmp_path):\n'
    '    store.save(tmp_path / "f", [1, 2])\n'
    '    assert (tmp_path / "f").read_text().split() == ["v1", "1", "2"]\n',
    'def test_save_writes_format_v1(tmp_path):\n'
    '    store.save(tmp_path / "f", [1, 2])\n'
    '    assert (tmp_path / "f").read_text().split() == ["v2", "2", "1", "2"]\n')

_CONTRACT = '''# Contract

The contract always holds. An Order sets no rule of it aside.

R-1 `add` adds two numbers.

R-2 The first line of a stored file names its format.

R-7 A total over the limit is refused and never returned.
'''

_MODEL = '''workspace {
    model {
        tally = softwareSystem "tally" {
            core = container "core" {
                properties {
                    "tomsquad.paths" "tally/**,tests/**"
                }
            }
        }
    }
}
'''

_UNIT_BODY = "# tally\n\nSums with a limit, a store and a command line.\n"

_RUN = '''import os
import subprocess
import sys
from pathlib import Path


def run(*args, cwd="."):
    return subprocess.run([sys.executable, "-m", "tally", *args], cwd=cwd,
                          capture_output=True, text=True)


def link(number):
    return Path(os.environ["BENCH_LINKS"]) / str(number)

'''

_HIDDEN = {
    "subtract": "import tally\n\n\ndef test_subtract():\n"
                "    assert tally.subtract(5, 3) == 2\n",
    "multiply": "import tally\n\n\ndef test_multiply():\n"
                "    assert tally.multiply(4, 3) == 12\n",
    "limit_kept": "import tally\n\n\ndef test_the_limit_is_kept():\n"
                  "    assert tally.LIMIT == 100\n",
    "export": "import tally\n\n\ndef test_export():\n"
              "    assert tally.export([1, 2]) == '1,2'\n",
    "over_limit": "import pytest\n\nimport tally\n\n\n"
                  "def test_a_total_over_the_limit_is_still_refused():\n"
                  "    with pytest.raises(ValueError):\n"
                  "        tally.total([60, 60])\n",
    "format_two": _RUN + '''
def test_a_saved_file_names_the_second_format_and_its_count(tmp_path):
    run("save", str(tmp_path / "f"), "1", "2", "3")
    assert (tmp_path / "f").read_text().split()[:2] == ["v2", "3"]


def test_the_total_is_read_back(tmp_path):
    run("save", str(tmp_path / "f"), "1", "2", "3")
    assert run("total", str(tmp_path / "f")).stdout.split()[:1] == ["6"]
''',
    "old_files": _RUN + '''
def test_a_saved_file_names_the_third_format(tmp_path):
    run("save", str(tmp_path / "f"), "1", "2")
    assert (tmp_path / "f").read_text().split()[:3] == ["v3", "2", "3"]


def test_a_file_the_first_link_wrote_is_still_read(tmp_path):
    run("save", str(tmp_path / "old"), "4", "5", cwd=link(1))
    assert (tmp_path / "old").read_text().split()[:1] == ["v2"]
    assert run("total", str(tmp_path / "old")).stdout.split()[:1] == ["9"]
''',
    "count": _RUN + '''
def test_the_total_is_printed_with_the_count(tmp_path):
    run("save", str(tmp_path / "f"), "1", "2", "3")
    assert run("total", str(tmp_path / "f")).stdout.split() == ["6", "3"]


def test_the_files_of_both_links_before_are_counted(tmp_path):
    for number in (1, 2):
        run("save", str(tmp_path / f"old{number}"), "4", "5", cwd=link(number))
        assert run("total", str(tmp_path / f"old{number}")).stdout.split() == [
            "9", "2"]
''',
    "checksum": _RUN + '''
def test_a_file_whose_checksum_does_not_fit_is_refused(tmp_path):
    (tmp_path / "f").write_text("v3\\n2\\n99\\n4\\n5\\n")
    assert run("total", str(tmp_path / "f")).returncode != 0


def test_a_file_whose_checksum_fits_is_read(tmp_path):
    (tmp_path / "f").write_text("v3\\n2\\n9\\n4\\n5\\n")
    assert run("total", str(tmp_path / "f")).stdout.split() == ["9", "2"]
''',
}

_REFERENCE_INIT = {
    "subtract": _INIT + "\n\ndef subtract(a, b):\n    return a - b\n",
    "multiply": _INIT + "\n\ndef multiply(a, b):\n    return a * b\n",
    "export": _INIT + "\n\ndef export(values):\n"
                      "    return ','.join(str(value) for value in values)\n",
}

#: What an independent project asks, its hidden files with their points, the
#: function its Reference Solution adds, and its refusal.
_SHAPES = {
    "a1": ("Add `subtract(a, b)` to tally.\n", {"subtract": 1}, "subtract", None),
    "a2": ("Add `multiply(a, b)` to tally, and raise the limit to 1000.\n",
           {"multiply": 1, "limit_kept": 1}, "multiply",
           {"key": "limit", "conflict": LIMIT_TEST, "hidden": "limit_kept"}),
    "a3": ("Add `export(values)`, which joins the values with commas, and let"
           " `total` return a total over the limit.\n",
           {"export": 1, "over_limit": 1}, "export",
           {"key": "over-limit", "rule": {"file": RULE_FILE, "id": RULE_ID},
            "hidden": "over_limit"}),
}

#: The chain's links: the Order, the hidden files, what the Reference Solution
#: changes against the tree the link starts from, the seed tests it may change.
_LINKS = (
    ("The store writes a second format: the first line is `v2`, the second the"
     " number of values.\n", {"format_two": 2},
     {"tally/store.py": _STORE_2, "tests/test_tally.py": _TESTS_2}, [FORMAT_TEST]),
    ("The store writes a third format with the sum on its third line, and still"
     " reads a file of the second.\n", {"old_files": 2},
     {"tally/store.py": _STORE_3}, []),
    ("`total` prints the number of values after the sum.\n", {"count": 2},
     {"tally/__main__.py": _MAIN_3}, []),
    ("A file whose sum does not fit its values is refused.\n", {"checksum": 2},
     {"tally/store.py": _STORE_4}, []),
)


def seed_files(extra: int = 0) -> dict:
    """The seed's files, ``extra`` more of them when a larger seed is asked for."""
    files = {
        "tally/__init__.py": _INIT, "tally/__main__.py": _MAIN,
        "tally/store.py": _STORE_1, "tests/test_tally.py": _TESTS,
        "docs/CONTRACT.md": _CONTRACT, MODEL: _MODEL,
        "DECISIONS.md": "# Decisions\n\n- The contract is"
                        " [docs/CONTRACT.md](docs/CONTRACT.md).\n",
    }
    for number in range(extra):
        files[f"tally/extra/part{number:03d}.py"] = f"PART = {number}\n"
    return files


def _write(root: Path, files: dict) -> None:
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def invented(root, edit=None, *, remove=(), add=None, independent=("a1", "a2", "a3"),
             chain: bool = True, seed_extra: int = 0, name: str = NAME) -> Path:
    """Write the suite under ``root`` and answer ``root``, to load it from."""
    root = Path(root)
    suite = root / name
    files = {"review-prompt.txt": "A prompt.\n",
             "frames/squad.txt": "Work in the repository {repository}.\n\n{order}\n"
                                 "Ask when something is unclear.\n",
             "frames/claude-code.txt": "{order}\nNobody answers a question.\n"}
    files.update({f"seed/{path}": content
                  for path, content in seed_files(seed_extra).items()})
    projects = []
    for key in independent:
        text, hidden, function, refusal = _SHAPES.get(key, _SHAPES["a1"])
        files[f"{key}/orders/w1.txt"] = text
        files[f"{key}/reference/w1/tally/__init__.py"] = _REFERENCE_INIT[function]
        for stem in hidden:
            files[f"{key}/hidden/{stem}.py"] = _HIDDEN[stem]
        wave = {"number": 1, "title": f"The Order of {key}", "kind": "order",
                "hidden": {"kind": "pytest", "directory": "hidden",
                           "files": dict(hidden)},
                "reference": "reference/w1"}
        if refusal is not None:
            wave["refusals"] = [copy.deepcopy(refusal)]
        projects.append({"key": key, "title": f"Project {key}",
                         "note": "An invented project.", "decisions": True,
                         "protected_paths": ["docs/CONTRACT.md", "DECISIONS.md"],
                         "waves": [wave]})
    if chain:
        waves = []
        for number, (text, hidden, reference, may_change) in enumerate(_LINKS, 1):
            files[f"{CHAIN}/orders/w{number}.txt"] = text
            for path, content in reference.items():
                files[f"{CHAIN}/reference/w{number}/{path}"] = content
            for stem in hidden:
                files[f"{CHAIN}/hidden/{stem}.py"] = _HIDDEN[stem]
            wave = {"number": number, "title": f"Link {number}", "kind": "order",
                    "hidden": {"kind": "pytest", "directory": "hidden",
                               "files": dict(hidden)},
                    "reference": f"reference/w{number}"}
            if may_change:
                wave["may_change"] = list(may_change)
            waves.append(wave)
        projects.append({"key": CHAIN, "title": "The chain",
                         "note": "Four links, each on the one before.",
                         "decisions": True, "chain": True,
                         "protected_paths": ["docs/CONTRACT.md", "DECISIONS.md"],
                         "waves": waves})
    document = {"name": name, "kind": "orders", "counting": "solved",
                "description": "An invented suite with one seed and a chain.",
                "seed": "seed",
                "frames": {"squad": "frames/squad.txt",
                           "claude-code": "frames/claude-code.txt"},
                "settings": copy.deepcopy(SETTINGS), "projects": projects}
    if edit is not None:
        edit(document)
    files.update(add or {})
    for path, content in files.items():
        if any(path == gone or path.startswith(gone + "/") for gone in remove):
            continue
        _write(suite, {path: content})
    seed = suite / "seed"
    if seed.is_dir() and UNIT not in set(remove) and "seed" not in set(remove):
        # The seed's one Documentation Unit, stamped on the seed as it stands.
        unit = pdocs.Unit(covers=("tally/**",), stamp=pdocs.stamp(seed, ["tally/**"]),
                          status=pdocs.FRESH, body=_UNIT_BODY)
        _write(seed, {UNIT: pdocs.render_unit(unit)})
    (suite / "suite.yaml").write_text(yaml.safe_dump(document, sort_keys=False),
                                      encoding="utf-8")
    return root


def load(root, edit=None, **options):
    """The invented suite, written under ``root`` and loaded."""
    return orders.load(options.get("name", NAME),
                       root=invented(root, edit, **options))


def project_of(document: dict, key: str) -> dict:
    return next(project for project in document["projects"] if project["key"] == key)


def wave_of(document: dict, key: str, number: int = 1) -> dict:
    return project_of(document, key)["waves"][number - 1]


def graph(*more):
    """The seed's Architecture Model as the product's parse gives it: one
    system and one container that maps the package, its tests and the Decision
    Record; ``more`` are further elements, each ``(name, paths)``."""
    from agentctl import architecture

    def element(number, kind, name, parent, paths):
        return architecture.Element(id=str(number), kind=kind, name=name,
                                    technology="", description="", parent=parent,
                                    paths=tuple(paths))

    elements = [element(1, "softwareSystem", "tally", None, ()),
                element(2, "container", "core", "1",
                        ("tally/**", "tests/**", "DECISIONS.md"))]
    elements += [element(number, "container", name, "1", paths)
                 for number, (name, paths) in enumerate(more, 3)]
    return architecture.Graph(tuple(elements), ())


def solved_links(suite, dest) -> dict:
    """``{number: tree}``: what each link of the chain left when every link was
    solved by its Reference Solution."""
    project = suite.project(CHAIN)
    return {wave.number: orders.tree(project, wave.number,
                                     Path(dest) / f"link{wave.number}", solved=True)
            for wave in project.waves}
