"""tests/browser/test_browser_stack.py — one real browser, in a
service that holds nothing else.

Every check so far sees the panel from outside: over HTTP, from a thread, from
a route test. This file is the one that opens it in a Chromium and reads what a
person reads, which is the only way to see a frontend that throws in its own
JavaScript or renders a view empty. The service that runs it
is declared in docker-compose.yml and proved by tests/test_compose_shape.py: no
Docker socket, no host mount, no published port, because Chromium runs with its
sandbox off and must therefore never share a container with the socket.

Nothing here needs the running stack to prove the service works: the `panel`
fixture starts the real panel in a thread over a throwaway database, on
127.0.0.1, where a browser in the same container can open it. The last test is
the one that needs the deployed panel, and is marked apart from it.

The driver is imported inside the fixtures, never at module level: the `check`
service collects this file with an image that has no browser, and a module that
cannot be imported is a collection error rather than a skip.
"""

from __future__ import annotations

import os
import re
import urllib.request

import pytest
from _support import requires_browser, requires_stack  # noqa: F401

#: The panel's own login view, as app.js renders it. Read by role and by name,
#: never by a class or a data attribute: what a person reads is the contract.
LOGIN_HEADING = "Sign in"
LOGIN_TITLE = "Sign in · tommy's squad"
BRAND = "tommy's squad"
DEPLOYED_PANEL = "http://panel:8090"


def _without_the_planner_frame(page) -> None:
    """Refuse the deleted harness's iframe, if anything still asked for it.

    The planning view used to embed a separate harness with its own JavaScript.
    That service and the route are gone, so the page loads
    nothing from it; the refusal is kept so a page that started asking again
    would fail on its own view rather than as a third party's noise in the
    panel's console. A refused request raises neither a console message nor a
    page error, so what is left is the panel's own frontend.
    """
    page.route("**" + "/d" + "sh/**", lambda route: route.abort())


def _the_login_is_there(page, expect, url) -> None:
    """Open a panel and wait for the login view a person would see."""
    _without_the_planner_frame(page)
    response = page.goto(url)
    assert response is not None, f"{url} answered nothing"
    assert response.status == 200, f"{url} answered {response.status}"
    expect(page.get_by_role("heading", name=LOGIN_HEADING)).to_be_visible()


# --- the launch ---------------------------------------------------------------------


@requires_stack
@requires_browser
def test_chromium_launches_headless_with_the_two_arguments_this_container_needs(launch_args):
    """The two arguments are one definition, and a test holds them to it.

    ``--no-sandbox`` because Chromium runs as root in a container and cannot use
    its own sandbox there; ``--disable-dev-shm-usage`` because Docker Desktop's
    ``/dev/shm`` is 64 MB and a Chromium that outgrows it dies mid-run rather
    than reporting anything. The next test is the proof that they were passed:
    a Chromium launched without ``--no-sandbox`` as root does not start at all.
    """
    assert launch_args == ["--no-sandbox", "--disable-dev-shm-usage"]


@requires_stack
@requires_browser
def test_the_running_chromium_names_its_own_version(browser):
    """A real version, never ``unknown`` — the pin is proved by what answers."""
    assert re.fullmatch(r"\d+\.\d+\.\d+\.\d+", browser.version), browser.version


# --- the panel, in a browser ------------------------------------------------------------


@requires_stack
@requires_browser
def test_the_browser_opens_the_panels_own_login_page(page, expect, panel):
    """The shell the panel serves is a page of hidden divs; this proves it ran.

    The served HTML carries no heading and no login card at all — ``app.js``
    builds both, after the first ``/api/whoami`` answers 401. Finding them in
    the browser therefore proves the frontend's JavaScript executed, which is
    exactly what an HTTP-level check cannot see.
    """
    served = urllib.request.urlopen(panel.base_url, timeout=10).read().decode("utf-8")
    assert LOGIN_HEADING not in served, "the shell would render the login itself"
    assert "login-card" not in served, "the shell would render the login card itself"
    assert "login-brand" not in served, "the shell would render the brand itself"

    _the_login_is_there(page, expect, panel.base_url)
    # The brand is drawn as an SVG lockup, so its accessible name is the word
    # ("role img"), and it also carries a <title> — `get_by_text` matches both
    # that title and the document's own `<title>`, and a strict match then fails
    # with two elements. The role is what a screen reader announces, which is
    # what this asserts.
    expect(page.get_by_role("img", name=BRAND, exact=True)).to_be_visible()
    assert page.title() == LOGIN_TITLE


@requires_stack
@requires_browser
def test_the_login_page_raises_nothing_but_its_own_refusal(page, expect, panel):
    """A failure is a picture, so the page must be quiet first.

    The one console error a signed-out panel produces is its own guard: the
    frontend asks ``/api/whoami`` and gets 401, which is what the login is.
    Chromium logs that refused request as a console error, so
    "no console errors at all" can never hold for a login page — this asserts
    that the ONLY error is that one, and that nothing threw.
    """
    _the_login_is_there(page, expect, panel.base_url)
    assert page.page_errors == [], "the panel's own JavaScript threw"
    unexpected = [error for error in page.console_errors if "/api/whoami" not in error]
    assert unexpected == [], f"the login page logged {unexpected}"
    assert page.console_errors, "the 401 that is the login was not logged at all"


@requires_stack
@requires_browser
def test_the_throwaway_database_is_the_only_database_the_pass_reads(page, expect, panel,
                                                                   fresh_db):
    """A panel a browser drives reads a database of its own, and no other.

    The fixture points ``config.db_dsn`` at the throwaway database, so a route
    that reached for the deployment's own board gets the throwaway one. This
    asserts that binding is really in place, that the panel answered from a
    migrated database, and that the deployment's own is not the one in play.
    """
    from agentctl import config

    assert config.db_dsn("panel") == fresh_db
    name = fresh_db.rsplit("/", 1)[-1]
    assert name.startswith("tomsquad_test_")
    assert name != os.environ["POSTGRES_DB"]

    _the_login_is_there(page, expect, panel.base_url)
    import psycopg

    with psycopg.connect(fresh_db) as migrated:
        applied = migrated.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
    assert applied > 0, "the panel answered from an unmigrated database"


# --- a failure is a picture --------------------------------------------------------------


@requires_stack
@requires_browser
def test_a_screenshot_is_written_where_a_failed_step_can_find_it(page, expect, panel,
                                                                shot, shots_dir, tmp_path):
    """``shot`` writes a real PNG and answers where it went.

    A test of the mechanism must not litter the repository, so the root is the
    one the test chooses; the default is the shots directory, which lives in the
    repository root and which tests/test_compose_shape.py proves is git-ignored.
    """
    _the_login_is_there(page, expect, panel.base_url)
    written = shot(page, "c92-smoke", root=tmp_path)
    assert written is not None and written.exists()
    assert written.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert shots_dir.name == ".browser-shots"


@requires_stack
@requires_browser
def test_a_screenshot_that_cannot_be_written_never_fails_the_test(page, expect, panel,
                                                                  shot, tmp_path):
    """A picture that cannot be written is a missing artefact, never a red pass."""
    _the_login_is_there(page, expect, panel.base_url)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("this is a file, so the shots directory cannot be made",
                       encoding="utf-8")
    assert shot(page, "c92-blocked", root=blocker) is None


# --- the deployed stack -------------------------------------------------------------------


@requires_stack
@requires_browser
def test_the_deployed_panel_answers_the_browser_too(page, expect):
    """The running stack's own panel, not only the one a test started.

    This is the part no throwaway database can stand in for: another process,
    another session store, and the real proxy in front of TPH. Signed out,
    because a browser here holds no session — signing in is a person's action and
    belongs to the panel walk.
    """
    _the_login_is_there(page, expect, DEPLOYED_PANEL)
    assert page.title() == LOGIN_TITLE
