"""tests/browser/conftest.py — the browser pass's fixtures.

The one service that opens a real headless Chromium.
It holds no Docker socket, no host mount and no published port, so everything a
test needs has to be reachable from inside the container: the panel is started
in a thread on 127.0.0.1 over a throwaway database, exactly as
``tests/test_panel_board.py`` starts it, and the repository travels in the
image.

The driver is imported inside the fixtures and never at module level. The
``check`` service collects this directory with an image that has no browser, and
a module that cannot be imported is a collection error rather than a skip — so
the switch that keeps these tests out of the gate has to work before Playwright
is ever looked for.

Besides the launch, the page and the panel, this file holds the three helpers the
*Browser pass* contract names — ``sign_in``, ``open_view`` and ``artefact`` —
the ``seeded`` fixture, and one more name, ``walked``, which is a context
manager over a failing assertion and not a second name for anything: it exists
so a screenshot is written on failure and **never** on a pass, which
``assert cond, artefact(...)`` cannot do, because Python evaluates the message
before it evaluates the condition.

``walked`` is also the place a run records itself: the block it wraps is
one click, and its own exception is that click's own result, so the record this
file writes to ``.browser-shots/last-run.json`` needs no summary of the suite and
no judgement of its own.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "tests") not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from agentctl import config, forgejo  # noqa: E402
from planner_panel import events as live_events  # noqa: E402
from planner_panel import journey  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import endpoints as endpoint_routes  # noqa: E402
from planner_panel.routes import projects as project_routes  # noqa: E402
from planner_panel.routes import project_settings as project_settings_routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402
from _support import start_server  # noqa: E402
# The Planning view is the panel's own chat over TPH, so the panel this
# directory drives calls ``/tph/sessions`` the moment the view is opened — and a
# deployment installs TPH. The scripted TPH the journey's own tests
# build is imported rather than written a second time: without it
# every browser pass over the Planning tab would record the panel's own 500 in
# the console, which is a fact about the harness and not about the panel.
from test_journey import fake_tph  # noqa: E402,F401

#: Chromium runs as root in a container and cannot use its own sandbox there, so
#: ``--no-sandbox`` is not a choice. ``--disable-dev-shm-usage`` is the other
#: half of it: Docker Desktop's ``/dev/shm`` is 64 MB, and a Chromium that
#: outgrows it dies mid-run without saying why. Both are asserted on by
#: tests/browser/test_browser_stack.py, and neither may be spelled at a call
#: site: one place decides, so one place is where they are read.
LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]

#: A failed step's picture, beside the step that failed. Git-ignored
#: (tests/test_compose_shape.py proves it) and written only on demand.
SHOTS = REPO / ".browser-shots"

#: Where the session's own results are written when it ends. **Only when it
#: performed a step**: the ``check`` service collects this directory with an
#: image that has no browser, every test here skips, and a file appearing in the
#: repository while the suite runs fails
#: ``tests/test_board_mcp.py::test_neither_skill_tool_writes_a_file_anywhere``.
RUN_RECORD = SHOTS / "last-run.json"

#: What the record holds as the browser's own version, and where the record
#: carries each test's outcome. ``pytest_runtest_logreport`` cannot take a
#: fixture, so the hook writes here and the session fixture drains it in its
#: teardown — after every report, which is the only order that is complete.
OUTCOMES: list = []

#: The password a browser pass types when the environment names none. The
#: browser service carries the deployment's own ``PANEL_PASSWORD``, so a sign-in
#: test can drive a throwaway panel with the value a person would use without a
#: credential ever being written into a test file.
TEST_PASSWORD = "panel-pass-123"

#: The two values a pass in this directory could have typed, and the two it is
#: therefore the only place able to remove. Redaction covers the *shapes*
#: of credentials; the value of the panel's own password is not a shape, and
#: this file knows it. Removed as the row is recorded rather than as the
#: document is rendered, so the run record on disk never holds it either.
TYPED_PASSWORDS = tuple(sorted(
    {value for value in (os.environ.get("PANEL_PASSWORD", ""), TEST_PASSWORD)
     if len(value) >= 4}))


def redact_typed(text) -> str:
    """A sentence with the passwords this pass typed replaced."""
    cleaned = str(text)
    for password in TYPED_PASSWORDS:
        cleaned = cleaned.replace(password, "<redacted>")
    return cleaned

#: Each view's own ``title``, read from the frontend: what the sidebar entry
#: says, what the page heading says, and what ``open_view`` waits for. Read here
#: because a view that is renamed in ``view-<name>.js`` moves the browser pass
#: with it, rather than leaving a test asserting a heading nobody renders.
VIEW_NAME = re.compile(r"^\s*name:\s*'([\w-]+)',\s*$", re.MULTILINE)
VIEW_HEADING = re.compile(r"^\s*title:\s*'([^']+)',\s*$", re.MULTILINE)


def view_titles() -> dict:
    """``{'board': 'Board', …}``, the name a view registers and the text it shows."""
    public = REPO / "planner_panel" / "public"
    titles = {}
    for path in sorted(public.glob("view-*.js")):
        text = path.read_text(encoding="utf-8")
        name, heading = VIEW_NAME.search(text), VIEW_HEADING.search(text)
        if name and heading:
            titles[name.group(1)] = heading.group(1)
    return titles


def _shot(page, name, *, root=None) -> Path | None:
    """A PNG of the page exactly as it is; where it went, or ``None``.

    A picture that cannot be written is a missing artefact, never a failed pass:
    the artefact is evidence, and a test that goes red because the evidence
    could not be kept hides the failure it was about.
    """
    target = Path(root) if root is not None else SHOTS
    path = target / f"{name}.png"
    try:
        target.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(path))
    except Exception:
        return None
    return path


# --- the run's own results, kept by the session ------------------------------

#: How bad an outcome is, when the same test reports it more than once: pytest
#: writes a report per phase, so a test that passed its call and failed its
#: teardown is a failure, and the worst phase is the test's own result.
OUTCOME_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


def resolve_view(name: str, view: str | None = None) -> str | None:
    """Which sidebar view a step belongs to, or ``None`` when it belongs to none.

    Read off the step's **own name** — the label the test gave the click it is
    making — and never off the test having passed: a step named ``metrics`` is
    the Metrics view, and a step named ``sign-out`` is not a view at all. A name
    the sidebar does not list is a typo, and a typo that reached a document
    would read as a view that was never walked, so it is refused here rather
    than recorded.
    """
    if view is None:
        head = name.split("-", 1)[0]
        return head if head in journey.SURFACES else None
    if view not in journey.SURFACES:
        raise ValueError(f"{view!r} is not a view of the sidebar; the views are "
                         f"{list(journey.SURFACES)}")
    return view


@dataclass
class RunRecord:
    """What a browser session did, from its own results.

    One row per ``walked`` block, written as the block is entered, and settled
    as it leaves — so a row's verdict is that click's own exception and nothing
    else. A suite that is green because a test never ran records nothing, which
    is why :meth:`save` writes no file at all when no step was performed.
    """

    started: float = field(default_factory=time.time)
    #: Stamped when the session's results are written, so a run's own duration is
    #: the time from the first fixture to the last report. Left at zero until
    #: then, which is why :meth:`save` fills it in rather than overwriting one a
    #: caller set deliberately.
    finished: float = 0.0
    chromium: str = ""
    playwright: str = ""
    rows: list = field(default_factory=list)
    tests: list = field(default_factory=list)

    def note(self, *, test: str, step: dict, chromium: str | None = None,
             playwright: str | None = None) -> dict:
        """One step of the run, from the test that made it.

        A row is redacted on the way in, not on the way to the document: a
        failure sentence quotes what the page said, and a page answers a login
        with a password. The run record on disk is the first place that text
        exists, so it is the first place the value goes.
        """
        if chromium:
            self.chromium = chromium
        if playwright:
            self.playwright = playwright
        row = {key: (redact_typed(value) if isinstance(value, str) else value)
               for key, value in step.items()}
        self.rows.append(dict(row, test=test))
        return self.rows[-1]

    def settle(self, row: dict, *, ok, reason=None, artefact=None) -> dict:
        """A row's verdict, as the block it wraps came to — redacted on the way
        in, because a failure sentence is where a credential would appear."""
        row["ok"] = ok
        row["reason"] = redact_typed(reason) if reason else None
        row["artefact"] = redact_typed(artefact) if artefact else None
        return row

    def outcome(self, test: str, outcome: str) -> None:
        """What a test came to, keeping the worst phase it reported."""
        for row in self.tests:
            if row["id"] == test:
                if OUTCOME_RANK.get(outcome, 2) > OUTCOME_RANK.get(row["outcome"], 0):
                    row["outcome"] = outcome
                return
        self.tests.append({"id": test, "outcome": outcome})

    def save(self, path=RUN_RECORD) -> Path | None:
        """The record as JSON, or ``None`` — and no file — for a session that
        performed no step."""
        if not self.rows:
            return None
        self.finished = self.finished or time.time()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "started": self.started, "finished": self.finished,
            "chromium": self.chromium, "playwright": self.playwright,
            "tests": self.tests, "steps": self.rows,
        }, indent=2), encoding="utf-8")
        return path


def pytest_runtest_logreport(report):
    """Each test's own outcome, per phase, for the session to merge at its end."""
    if report.nodeid:
        OUTCOMES.append((report.nodeid, report.outcome))


@pytest.fixture(scope="session", autouse=True)
def run_record():
    """The session's record, written when it ends — and only if it did anything.

    Session-scoped and autouse, so a run records itself whether or not any test
    asks for it, and so the teardown happens after every ``logreport``: the
    record is what the run did, not what the last test did.
    """
    record = RunRecord()
    yield record
    for nodeid, outcome in OUTCOMES:
        record.outcome(nodeid, outcome)
    record.save(RUN_RECORD)


@dataclass(frozen=True)
class PanelUnderTest:
    """The panel a browser opened: its address, its server, its password."""

    base_url: str
    httpd: object
    password: str
    #: The throwaway copy of ``profiles/``, ``prompts/`` and ``config/`` this
    #: panel reads and writes through. The three trees the Settings views write
    #: are real files in the repository ``check`` bind-mounts read-write, so a
    #: pass that reads must still not be able to save a profile.
    root: Path
    debug: Path


# --- the helpers, as fixtures, so one definition serves every call ------------------


@pytest.fixture
def shot():
    """``shot(page, name, *, root=None)`` — the failure artefact of a step."""
    return _shot


@pytest.fixture
def launch_args():
    """``LAUNCH_ARGS`` itself, so a test can hold the one definition to its value."""
    return LAUNCH_ARGS


@pytest.fixture
def shots_dir():
    """``SHOTS`` itself: the directory a failed step's picture lands in."""
    return SHOTS


@pytest.fixture
def expect():
    """Playwright's auto-waiting assertions, imported here for the reason above.

    The default timeout is raised from Playwright's five seconds to fifteen. A
    view draws after its route answers, and a whole file of these passes runs one
    Chromium and one throwaway database at a time, so five seconds of contention
    on the machine is five seconds in which nothing is wrong with the panel. A
    failure that takes longer than that is a failure worth having.
    """
    from playwright.sync_api import expect as _expect

    _expect.set_options(timeout=15_000)
    return _expect


# --- the browser -----------------------------------------------------------------------


@pytest.fixture(scope="session")
def browser(run_record):
    """Headless Chromium, launched with ``LAUNCH_ARGS``.

    A launch that fails fails the test with the launcher's own message, because
    "the browser did not start" without the reason is the least useful line in a
    log: the launcher already says which executable it wanted and why it would
    not run it.

    The version the browser *reports* goes into the run record, never a pin
    written by hand: a proof that says which Chromium walked the panel is worth
    nothing if the number beside it is a claim.
    """
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    with sync_playwright() as driver:
        try:
            instance = driver.chromium.launch(headless=True, args=LAUNCH_ARGS)
        except PlaywrightError as error:
            pytest.fail(f"Chromium did not launch with {LAUNCH_ARGS}: {error}")
        run_record.chromium = f"Chromium {instance.version}"
        run_record.playwright = _playwright_version()
        yield instance
        instance.close()


def _playwright_version() -> str:
    """The driver that launched the browser, from the package that installed it."""
    from importlib import metadata

    try:
        return metadata.version("playwright")
    except metadata.PackageNotFoundError:  # pragma: no cover - the pin is there
        return "unknown"


@pytest.fixture
def page(browser):
    """A page with its console errors and its page errors collected.

    Both lists are the failure artefact a reader looks at first: a frontend that
    throws in its own JavaScript renders an empty screen and says so only here.
    They are attributes of the page rather than a second object, so a step reads
    ``page.goto(...)`` and then ``page.page_errors``.
    """
    context = browser.new_context()
    page = context.new_page()
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on("console", lambda message: message.type == "error"
            and console_errors.append(f"{message.text} ({message.location})"))
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.console_errors = console_errors
    page.page_errors = page_errors
    try:
        yield page
    finally:
        context.close()


#: The forge a browser pass is given: a test admin whose account exists nowhere,
#: and an address that is not a forge. Set in `os.environ` because the route reads
#: it on the server's thread (see `panel`).
FORGE_TEST_ENV = {
    "FORGEJO_ADMIN_USER": "browser-test-admin",
    "FORGEJO_ADMIN_PASSWORD": "browser-test-only",
    "FORGEJO_ROOT_URL": "http://forgejo.invalid",
}


# --- the panel a browser drives --------------------------------------------------------


@pytest.fixture
def panel(fresh_db, monkeypatch, tmp_path, fake_tph, capfd):
    """The real panel, in a thread, on 127.0.0.1, over the throwaway database.

    A browser in this container opens a loopback address, so the ephemeral port
    the server bound is the one the browser is given; the deployment's own
    database is never in play, and the Compose service has no mount with which to
    write one. ``config.db_dsn`` is pointed at the throwaway database, so a route
    that reached for the board would get that one.

    The three trees the Settings views *write* through are copied to
    ``tmp_path`` first and the routes are pointed there, so a pass that only
    reads still cannot save a profile, a provider or a reset into the
    repository. The listener's tick is shortened so a teardown does not wait half
    a second for it, as ``tests/test_journey.py``'s own fixture does.

    ``fake_tph`` is requested, and so built first, because the panel's
    ``/tph/`` proxy resolves its target when it registers its routes: the
    Planning view's own chat is what the panel calls, and a deployment has a TPH
    beside the panel. A file that needs a *scripted* TPH — the Planning view's
    own tests do — defines its own ``panel`` and ``fake_tph`` and shadows both.
    """
    password = os.environ.get("PANEL_PASSWORD") or TEST_PASSWORD
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", password)
    root = tmp_path / "tree"
    for name in ("profiles", "prompts", "config"):
        shutil.copytree(REPO / name, root / name)
    monkeypatch.setattr(profile_routes, "ROOT", str(root))
    monkeypatch.setattr(endpoint_routes, "ROOT", str(root))
    # New and Delete project write `config/projects/`, so the
    # route is rooted at this copy and a browser pass can never write a project
    # into the repository the image carries.
    monkeypatch.setattr(project_routes, "ROOT", str(root))
    # The settings control reads and writes the same directory.
    monkeypatch.setattr(project_settings_routes, "ROOT", root)
    # A create also creates its repository, which talks to the
    # forge. This service is given no forge address, so the fixture names a test
    # admin and makes every forge call a refusal: the file and the queue row are
    # what a browser test proves, and the repository half is proved by
    # tests/test_project_files.py.
    monkeypatch.setattr(
        project_routes.bootstrap, "ensure_repository",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            forgejo.ApiError("this test's forge is not reachable")))
    # `os.environ` itself, not `monkeypatch.setenv`: the route reads these on the
    # server's thread, which does not see the test's monkeypatched copy — a
    # browser pass found that, and no route test could. Restored afterwards so
    # the next test in this file starts from the deployment's own values.
    saved_forge = {name: os.environ.get(name) for name in FORGE_TEST_ENV}
    os.environ.update(FORGE_TEST_ENV)
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(root / "debug"))
    monkeypatch.setattr(live_events, "LISTEN_TICK_SECONDS", 0.02)
    httpd = server.build(password=password, port=0)
    thread = start_server(httpd)
    under = PanelUnderTest(f"http://127.0.0.1:{httpd.server_address[1]}",
                           httpd, password, root, root / "debug")
    try:
        yield under
    finally:
        for name, value in saved_forge.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        live_events.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# --- signing in, and walking the sidebar, the way a person does --------------------


@pytest.fixture
def titles():
    """``view_titles()``: the text each view shows, read from the frontend."""
    return view_titles()


@pytest.fixture
def sign_in():
    """``sign_in(page, under)`` — the panel's own login form, typed and submitted.

    No token, no cookie injected, no ``/api/whoami`` shortcut: a person types a
    password and presses the button, and a pass that skipped the form would not
    prove the form works (the *Browser pass* contract).
    """
    def _sign_in(page, under, *, expect=None):
        from playwright.sync_api import expect as auto

        expect = expect or auto
        page.goto(under.base_url)
        expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
        page.get_by_label("Panel password").fill(under.password)
        page.get_by_role("button", name="Sign in").click()
        expect(page.get_by_role("navigation", name="Views")).to_be_visible(
            timeout=15_000)
        return page

    return _sign_in


@pytest.fixture
def open_view():
    """``open_view(page, name)`` — click the sidebar entry, wait for its heading.

    The entry is found by its accessible name — the view's own ``title``, which
    is also its page heading — and clicked, so a test never constructs a ``#hash``
    and never calls ``goto`` on a view. Waiting for the heading is what makes the
    click mean something: the heading changes only when the view has run.
    """
    def _open_view(page, name, *, expect=None, headings=None):
        from playwright.sync_api import expect as auto

        expect = expect or auto
        heading = (headings or view_titles())[name]
        entry = page.get_by_role("navigation", name="Views").get_by_role(
            "link", name=re.compile(rf"^{re.escape(heading)}"))
        # The Review and Insight groups are folded until a person opens them,
        # and a folded group's entries are not there to click: the walk opens
        # the group by its own label first, as a person does.
        group = page.locator(".nav-group.is-folded").filter(
            has=page.locator(f'a.nav-item[data-view="{name}"]'))
        if group.count():
            group.locator("button.nav-group-label").click()
        expect(entry).to_be_visible(timeout=15_000)
        entry.click()
        expect(page.get_by_role("heading", name=heading, exact=True).first
               ).to_be_visible(timeout=15_000)
        return page

    return _open_view


# --- a failure is a picture, and only a failure ------------------------------


def artefact_paths(page, step, *, root=None) -> list:
    """The files a failed step's evidence is written to, in the order a reader
    wants them: the picture, the console, the page errors.

    Separate from :func:`artefact` because the two want different things — a
    message to name in a failure, and a set of paths to record in the run. A
    write failure is never fatal here either: the evidence is missing, the
    verdict is not.
    """
    target = Path(root) if root is not None else SHOTS
    written = []
    picture = _shot(page, step, root=target)
    if picture is not None:
        written.append(picture)
    for suffix, lines in (("console", getattr(page, "console_errors", [])),
                          ("page-errors", getattr(page, "page_errors", []))):
        path = target / f"{step}.{suffix}.txt"
        try:
            target.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines) or "(none)", encoding="utf-8")
        except OSError:
            continue
        written.append(path)
    return written


def _artefact_message(page, step, written) -> str:
    """The three things a reader looks at first, named in one message."""
    target = SHOTS
    if not written:
        return (f"[{step}] no artefact could be written to {target}; "
                f"console errors: {list(getattr(page, 'console_errors', []))}; "
                f"page errors: {list(getattr(page, 'page_errors', []))}")
    kinds = {".png": "screenshot", "console.txt": "console",
             "page-errors.txt": "page errors"}
    where = [f"{kinds.get(path.suffix, path.name)} {path}" for path in written]
    return (f"[{step}] " + "; ".join(where)
            + f"\n  console errors: {list(getattr(page, 'console_errors', []))}"
            + f"\n  page errors: {list(getattr(page, 'page_errors', []))}")


@pytest.fixture
def artefact():
    """``artefact(page, step)`` — the three things a reader looks at first.

    A screenshot, the console errors and the page errors, written beside the
    step that failed and named in one message. A write failure never fails the
    test: the evidence is missing, the verdict is not.
    """
    def _artefact(page, step, *, root=None):
        return _artefact_message(page, step,
                                 artefact_paths(page, step, root=root))

    return _artefact


#: What ``pytest.skip()`` raises, read off ``pytest`` rather than imported out
#: of its private module: a skipped step is its own outcome and must not be
#: turned into a failure by the thing that records it. ``()`` when pytest holds
#: no such attribute, which makes every ``isinstance`` below simply false.
SKIPPED = getattr(pytest.skip, "Exception", ())


@pytest.fixture
def walked(page, run_record, request):
    """``walked(name, *, view=None, control=None, text=None)`` — run a step, and
    let the run record it.

    Three jobs, and they are the same job: run the block, turn a red assertion
    into a picture **and a row**, and leave the run a record of what this click
    was. ``assert cond, artefact(page, step)`` cannot do the last two, because
    Python evaluates the message before it evaluates the condition, so the
    artefacts would be written on every passing test as well.

    The row's verdict is the block's own exception: ``True`` when it left, ``None``
    when it skipped, ``False`` when it raised. Nothing here reads whether the
    suite is green, and a step the run did not perform is a step the document
    does not carry.
    """
    @contextlib.contextmanager
    def _walked(name, *, view=None, control=None, text=None):
        row = run_record.note(test=request.node.nodeid, step={
            "name": name, "view": resolve_view(name, view), "control": control,
            "text": text, "ok": True, "artefact": None, "reason": None})
        try:
            yield row
        except BaseException as error:
            written = artefact_paths(page, name)
            if isinstance(error, SKIPPED):
                run_record.settle(row, ok=None, reason=str(error) or "skipped")
                raise
            run_record.settle(row, ok=False, reason=str(error) or type(error).__name__,
                              artefact="; ".join(str(path) for path in written) or None)
            if isinstance(error, AssertionError):
                pytest.fail(f"{error}\n"
                            f"{_artefact_message(page, name, written)}")
            raise
    return _walked


# --- what the views have something to render ------------------------------------


@pytest.fixture
def seeded(panel, conn):
    """A project's queue holding what every view needs an object of to render.

    The rows themselves are the journey tests' own helpers — ``make_project``,
    ``make_task``, ``raise_suggestion``, ``propose``, ``make_unit``,
    ``seed_execution`` and ``CUSTOM_PROVIDER`` are imported from
    ``tests/test_journey.py`` rather than written a second time, because two
    seeds of the same queue are two answers to "what does a Task look like" and
    only one of them is the one the routes return.

    The composition differs on purpose: the journey needs a route to answer for
    each step, while a browser needs each **view** to have something to draw —
    so this holds the objects a view renders rather than the requests it makes.

    The seed is written through the shared ``conn`` fixture, which truncates the
    throwaway database after each test. The database itself is session-scoped, so
    a second seed of the same slug in a second test would otherwise be a unique
    violation rather than a fresh queue — and, worse, a view could be looking at
    the previous test's rows.
    """
    import test_journey as rows

    # ``test_journey``'s seed reads its tree through the module-level ``TREE`` the
    # journey's own panel fixture fills, so filling it here is how one seed
    # serves both passes: the rows a browser reads are the rows the journey
    # proved, not a second answer to the same question. It is cleared in the
    # teardown below, so nothing outlives one test.
    rows.TREE.clear()
    rows.TREE.update({"root": panel.root, "debug": panel.debug})
    try:
        return rows.seed(conn)
    finally:
        rows.TREE.clear()

