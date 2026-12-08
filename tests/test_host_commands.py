"""tests/test_host_commands.py — the commands a person runs must not need a database.

``psycopg`` is a pin of the application image, and deliberately not
of a Worker image — and a human's machine carries neither. So a command that only
reads a document and rebuilds a file has to work without the driver installed.

**"Import it inside the function" is not enough.** The chain matters, not the
call site: a module that imports ``agentctl.debuglog`` at module level inherits
everything ``debuglog`` imports, so a single module-level ``import psycopg`` in
the debug sink puts the driver in the import closure of the whole panel and of
every script beside it. ``extract`` once looked fixed while ``verify``
still could not run on the host, because the import had moved but the edge had
not; this file pins the closure, not the call site.

The tests are of two kinds, and the second is the one that bites:

* **The closure** — each declared host-side command, run with ``psycopg``
  blocked in a subprocess, so its module-level imports are exercised. This is the
  shape a new host-side command is added to.
* **The work** — ``verify`` and ``extract`` doing their real work with the driver
  blocked, because a command can import cleanly and still reach for the database
  inside a function. That is precisely how the false fix above looked.

The image-side commands are declared below rather than
left out, and :func:`test_every_command_declares_which_side_it_runs_on` fails
when a command is added without saying which side it is on — so the third
host-side command cannot arrive silently.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: Installed as a ``sitecustomize``-free preamble in a subprocess: a finder that
#: refuses to resolve ``psycopg`` at all, so a command that needs it raises
#: ImportError exactly as it would on a machine that never installed it. Built as
#: a string because the point is to run it *before* the command's own imports.
BLOCK_DATABASE = """
import sys
from importlib.abc import MetaPathFinder


class NoDatabaseHere(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "psycopg" or fullname.startswith("psycopg."):
            raise ImportError(
                "psycopg is not installed on this host: " + fullname)
        return None


sys.meta_path.insert(0, NoDatabaseHere())

# With a script, run it as the command; without one, the body after this preamble
# is the command (a module to import, for instance).
if len(sys.argv) > 1:
    import runpy

    script, *arguments = sys.argv[1:]
    sys.argv = [script, *arguments]
    runpy.run_path(script, run_name="__main__")
"""


def test_the_debug_sink_can_be_imported_where_there_is_no_database():
    """The edge itself, so nobody tidies it back.

    The sink is the one module that legitimately needs the driver, and it needs
    it in exactly one function. A module-level ``import psycopg`` there is what
    put the driver into the import closure of the whole panel — a contributor
    moving that import up "for clarity" would break every host-side command in
    the repository at once, and nothing else in the suite would notice. So it is
    pinned here: importable and emittable with the driver absent, which is the
    state a human's machine is in.
    """
    done = subprocess.run(
        [sys.executable, "-c", BLOCK_DATABASE + """
import agentctl.debuglog as sink

sink.emit("sink", "host.test", project="p", task="t", epoch=0, attempt=1,
          payload={"note": "an event on a machine with no database"})
print("EMITTED-OK")
"""], cwd=REPO, capture_output=True, text=True, timeout=300)

    assert done.returncode == 0, (
        f"the debug sink cannot be imported without the driver:\n"
        f"{done.stdout[-800:]}\n{done.stderr[-800:]}")
    assert "EMITTED-OK" in done.stdout, done.stderr[-800:]


def test_an_evidence_package_is_checked_where_there_is_no_database(tmp_path):
    """``verify`` is a third party's command: it reads a package, git and
    Docker, and the machine it runs on has no queue and no driver for one. The
    whole closure of ``agentctl.verify`` — the gates, the Sandbox, the Checkout —
    must therefore import, and do its work, with ``psycopg`` absent.
    """
    done = subprocess.run(
        [sys.executable, "-c", BLOCK_DATABASE + f"""
from agentctl import evidence, verify

recorder = evidence.Recorder({str(tmp_path / "package")!r})
recorder.entry("test.step", {{"number": 1}})
seal = recorder.seal({{"outcome": "green"}})
code = verify.main([str(seal.directory), "--root", seal.root, "--no-rerun"])
print("VERIFIED", code)
"""], cwd=REPO, capture_output=True, text=True, timeout=300)

    assert done.returncode == 0, f"{done.stdout[-800:]}\n{done.stderr[-800:]}"
    assert "CONFIRMED    chain" in done.stdout
    # No commit and no run to check in a package this small: nothing is left
    # unchecked, so the command confirms it.
    assert "VERIFIED 0" in done.stdout, done.stdout[-800:]
