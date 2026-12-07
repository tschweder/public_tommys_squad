"""Not a project's conftest: this file keeps the *outer* suite from collecting
the fixture trees as if they were the repository's own tests.

The trees under this directory are data: the FastAPI fixture's
``tests/test_health.py`` exists so the outline's pytest layout can be rendered.
``collect_ignore_glob`` is relative to this file, so the fixture's nested test
files are never imported by the repository's own run.
"""

collect_ignore_glob = ["*/tests/*", "*/tests", "*/__tests__/*"]
