"""tests/browser/test_panel_planning.py — the Planning view is the
panel's own chat.

The Planning tab stops being an iframe of DeepSeek Harness and becomes the
panel's own chat over TPH: a list of sessions, a project picker
for a new one, the conversation streamed as it is written, a tool call as a
collapsible card, and the Planner's questions as buttons to click. Every answer
is read through the accessibility tree, never ``window.TS`` or a ``data-``
attribute — a sentence a person reads, a role a screen
reader announces.

The Planner behind these clicks is a real ``agentctl.tph.server``, run in a
thread over this test's own throwaway database, with a scripted
:class:`agentctl.testing.fake_model.FakeModel` underneath (``ScriptedPlanner``)
— never a real endpoint, so the pass spends no token and needs no model
configured. ``fake_tph`` must be built before ``panel``, because the panel's
``/tph/`` proxy reads ``TPH_URL`` when it registers its routes.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "tests") not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from agentctl import config, planner_tools  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.endpoints import Endpoint, Provider  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from planner_panel import events as live_events  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import endpoints as endpoint_routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402
from _support import requires_browser, start_server  # noqa: E402,F401
# ``SLUG``, the seeded project's own slug, and the tracked-connection seam a
# fake TPH is built with: one definition of each, in the file that already owns
# them.
import test_journey  # noqa: E402
from test_journey import TrackedConnections  # noqa: E402

TOKEN = "c190-tph-token"  # noqa: S105 - a throwaway test credential
PASSWORD = "c190-panel-pass"
#: ``switchable`` as the shipped profile has it, so the Planning view has the
#: Tool Groups to show that the owner switches on for one session.
PROFILE = {"role": "planner", "tools": ["planner"],
           "switchable": ["research", "proposals"],
           "max_steps": 10, "deadline_s": 20}
PROMPT_PATH = REPO / "prompts" / "planner.md"

#: The text a Planner's Markdown answer carries, and the tag inside it that
#: must reach the page as text and never as markup.
HEADING = "Plan"
SCRIPT_TAG = "<script>alert(1)</script>"
#: The inline marks one paragraph of the answer carries: strong, emphasis and
#: inline code, each drawn as its own element and never as its marker characters.
STRONG_TEXT = "two steps"
EMPHASIS_TEXT = "in order"
INLINE_CODE = "create_task"
ASSISTANT_MARKDOWN = (
    f"# {HEADING}\n\n"
    f"Here is a plan of **{STRONG_TEXT}**, *{EMPHASIS_TEXT}*, filed with"
    f" `{INLINE_CODE}`:\n\n"
    "- read the outline\n"
    "- write the tests\n\n"
    "```text\n"
    f"{SCRIPT_TAG}\n"
    "```\n"
)
FINAL_REPLY = "Thanks \u2014 filing it now."
QUESTION_TEXT = "Which project should this Task belong to?"
OPTION_RECOMMENDED = "Use this project"
OPTION_OTHER = "Ask me later"
#: The URL a `web_read` card shows — a documentation page, never a
#: Target Project's own and never one this deployment can reach.
RESEARCH_URL = "https://docs.python.org/3/library/http.server.html"
UNTRUSTED_HEADER = planner_tools.UNTRUSTED_HEADER


def _endpoint(base_url: str) -> Endpoint:
    provider = Provider(name="fake", api="openai-chat", base_url=base_url,
                        api_key_env="", thinking_format="none", levels=None,
                        temperature="never", tool_choice=True, passback="none")
    return Endpoint(profile="planner", provider=provider, base_url=None,
                    model="fake-model", api_key_env="", temperature=None,
                    reasoning=None, context_window=None, version="v1")


class ScriptedPlanner:
    """A :class:`FakeModel` responder answering one fixed script, call by
    call: a tool call then a Markdown answer, then a question then a short
    answer — exactly what a person sees in each test below, never guessed at.
    Each answer is handed over with ``reply``, the tool a Planner's turn ends
    with, and the view draws its message as the Planner's own bubble."""

    def __init__(self):
        self.calls = 0

    def __call__(self, request: dict) -> dict:
        self.calls += 1
        if self.calls == 1:
            return {"content": None,
                    "tool_calls": [{"name": "list_projects", "arguments": {}}]}
        if self.calls == 2:
            return {"content": None, "tool_calls": [{
                "name": "reply", "arguments": {"message": ASSISTANT_MARKDOWN}}]}
        if self.calls == 3:
            return {"content": None, "tool_calls": [{
                "name": "ask_user_question",
                "arguments": {"questions": [{
                    "id": "q1", "question": QUESTION_TEXT,
                    "options": [{"label": OPTION_RECOMMENDED, "description": "the seeded one"},
                               {"label": OPTION_OTHER}],
                }]},
            }]}
        return {"content": None, "tool_calls": [{
            "name": "reply", "arguments": {"message": FINAL_REPLY}}]}


def _wait_for_tph_turns(timeout: float = 5.0) -> None:
    """Block until every ``agentctl.tph.server`` turn thread this process
    started has finished, so a fixture never closes the database out from
    under one still writing to it (``_spawn_turn``'s worker is a bare daemon
    thread, outside the HTTP server's own lifecycle). A short grace sleep
    follows for the stream's own per-connection thread, which notices a gone
    peer only on its next poll — see the same helper in test_journey.py."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stragglers = [t for t in threading.enumerate()
                     if t.name.startswith("tph-turn-") and t.is_alive()]
        if not stragglers:
            break
        for straggler in stragglers:
            straggler.join(timeout=0.2)
    time.sleep(0.5)


@dataclass(frozen=True)
class PanelUnderTest:
    base_url: str
    httpd: object
    password: str
    root: Path
    debug: Path


@pytest.fixture()
def fake_tph(monkeypatch):
    """A real TPH, scripted. Built — and ``TPH_URL`` set — before ``panel``
    registers its proxy route."""
    connections = TrackedConnections()
    model = FakeModel(ScriptedPlanner())
    model_base_url = model.start()
    httpd = tph_server.build(
        token=TOKEN, client=ModelClient(None), conn_factory=connections,
        endpoint_for=lambda: _endpoint(model_base_url),
        profile=PROFILE, prompt_path=PROMPT_PATH, bind="127.0.0.1", port=0)
    thread = start_server(httpd)
    monkeypatch.setenv("TPH_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setenv("TPH_PANEL_TOKEN", TOKEN)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        model.stop()
        connections.close_all()


@pytest.fixture()
def panel(fresh_db, monkeypatch, tmp_path, fake_tph):
    """The real panel over a throwaway database, with the scripted TPH behind
    its ``/tph/`` proxy — this file's own ``panel``, built the way
    ``tests/browser/conftest.py``'s is, so ``seeded`` works unchanged."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    root = tmp_path / "tree"
    import shutil
    for name in ("profiles", "prompts", "config"):
        shutil.copytree(REPO / name, root / name)
    monkeypatch.setattr(profile_routes, "ROOT", str(root))
    monkeypatch.setattr(endpoint_routes, "ROOT", str(root))
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(root / "debug"))
    monkeypatch.setattr(live_events, "LISTEN_TICK_SECONDS", 0.02)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    under = PanelUnderTest(f"http://127.0.0.1:{httpd.server_address[1]}",
                           httpd, PASSWORD, root, root / "debug")
    try:
        yield under
    finally:
        live_events.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        _wait_for_tph_turns()


# --- the clicks ----------------------------------------------------------------


def _open_new_session(page, expect, project_slug: str):
    page.get_by_role("button", name="New session", exact=True).click()
    dialog = page.get_by_role("dialog", name="New planning session", exact=True)
    expect(dialog).to_be_visible()
    # Scoped to the dialog: the shell's own top bar carries a project picker
    # with the same accessible name, and a bare get_by_label would be ambiguous.
    dialog.get_by_label("Project", exact=True).select_option(project_slug)
    dialog.get_by_label("Title (optional)").fill("a test session")
    dialog.get_by_role("button", name="Start session", exact=True).click()
    expect(page.get_by_label("Message the Planner")).to_be_visible(timeout=15_000)


def _send(page, text: str):
    page.get_by_label("Message the Planner").fill(text)
    page.get_by_role("button", name="Send", exact=True).click()


@requires_browser
def test_sessions_list_and_new_session_opens_an_empty_conversation(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    # The seed holds three sessions — the plan the walk approves and releases,
    # the plan its go approves and releases, and the plan it ends. This test is
    # about the list before anybody planned, so all three are taken out.
    conn.execute("DELETE FROM planner_sessions WHERE id = ANY(%s::uuid[])",
                 ([test_journey.PLAN_SESSION, test_journey.GO_SESSION,
                   test_journey.CANCEL_SESSION],))
    conn.commit()
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)

    with walked("planning-sessions"):
        expect(page.get_by_text("No sessions yet")).to_be_visible()
        _open_new_session(page, expect, test_journey.SLUG)
        expect(page.get_by_text("No session open")).to_have_count(0)
        # The session, in the list — by its role: the conversation head draws
        # the same title, so a bare ``get_by_text`` resolves to two elements and
        # Playwright's strict mode refuses it (the list item is the button).
        expect(page.get_by_role("button", name="a test session")).to_be_visible()
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_sending_a_message_streams_markdown_and_a_tool_call_as_text(
        page, panel, expect, sign_in, open_view, titles, walked, seeded):
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)

    with walked("planning-message"):
        _send(page, "Please plan the next Task.")
        expect(page.get_by_text("Please plan the next Task.")).to_be_visible()

        # The tool call: a collapsed card named by the tool.
        expect(page.get_by_text("list_projects")).to_be_visible(timeout=15_000)
        expect(page.get_by_text("Arguments")).to_be_hidden()
        page.get_by_text("list_projects").click()
        expect(page.get_by_text("Arguments")).to_be_visible()
        expect(page.get_by_text("Result")).to_be_visible()
        expect(page.get_by_text("Running\u2026")).to_have_count(0, timeout=15_000)

        # The streamed answer, as Markdown elements — and the tag inside it as
        # text, never as a live <script> the browser would otherwise execute.
        # ``exact=True``: the page title is "Planning", which a substring match
        # for "Plan" also finds, and waiting for the *markdown* heading is the
        # point — it is the answer's own element.
        expect(page.get_by_role("heading", name=HEADING, exact=True)
               ).to_be_visible(timeout=15_000)
        expect(page.get_by_role("list").get_by_text("read the outline", exact=True)
               ).to_be_visible()
        expect(page.locator("code", has_text=SCRIPT_TAG)).to_be_visible()
        # Inline marks are elements too, and their marker characters are gone.
        answer = page.locator(".planning-md-paragraph", has_text="Here is a plan")
        expect(answer.locator("strong")).to_have_text(STRONG_TEXT)
        expect(answer.locator("em")).to_have_text(EMPHASIS_TEXT)
        expect(answer.locator("code")).to_have_text(INLINE_CODE)
        expect(answer).not_to_contain_text("**")
        expect(answer).not_to_contain_text("`")
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_question_renders_buttons_and_answering_disables_them(
        page, panel, expect, sign_in, open_view, titles, walked, seeded):
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    _send(page, "Please plan the next Task.")
    # ``exact=True`` — and it is load-bearing, not tidiness: the page title is
    # "Planning", which a substring match for "Plan" satisfies *before* the
    # answer exists, so a loose locator lets the test send its next message
    # while the first turn is still running, and TPH answers it 409.
    expect(page.get_by_role("heading", name=HEADING, exact=True)
           ).to_be_visible(timeout=15_000)

    with walked("planning-question"):
        _send(page, "Go ahead.")
        expect(page.get_by_text(QUESTION_TEXT)).to_be_visible(timeout=15_000)
        recommended = page.get_by_role("button", name=OPTION_RECOMMENDED, exact=True)
        other = page.get_by_role("button", name=OPTION_OTHER, exact=True)
        expect(recommended).to_be_visible()
        expect(other).to_be_visible()

        # A click only chooses: an answer is changeable until Submit, which is
        # the card's own button and is disabled until every question has one.
        submit = page.get_by_role("button", name="Submit answers", exact=True)
        recommended.click()
        expect(recommended).to_have_attribute("aria-pressed", "true")
        expect(recommended).to_be_enabled()
        expect(other).to_be_enabled()
        expect(submit).to_be_enabled()
        # Nothing is posted by the click alone: the Planner has not answered.
        expect(page.get_by_text(FINAL_REPLY)).to_have_count(0)

        submit.click()
        expect(recommended).to_be_disabled()
        expect(other).to_be_disabled()
        expect(submit).to_be_disabled()
        expect(page.get_by_text(f"Answered: {QUESTION_TEXT}: {OPTION_RECOMMENDED}")
               ).to_be_visible()
        expect(page.get_by_text(FINAL_REPLY)).to_be_visible(timeout=15_000)
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_archive_hides_a_session_and_a_reload_returns_to_the_same_one(
        page, panel, expect, sign_in, open_view, titles, walked, seeded):
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    _send(page, "Please plan the next Task.")
    expect(page.get_by_role("heading", name=HEADING, exact=True)
           ).to_be_visible(timeout=15_000)

    with walked("planning-reload"):
        address = page.evaluate("location.hash")
        assert address.startswith("#/planning/"), address
        page.reload()
        expect(page.get_by_role("heading", name="Planning", exact=True)
               ).to_be_visible(timeout=15_000)
        expect(page.get_by_text("Please plan the next Task.")).to_be_visible(timeout=15_000)
        assert page.evaluate("location.hash") == address

    with walked("planning-archive"):
        page.get_by_role("button", name="Archive", exact=True).click()
        expect(page.get_by_text("Session archived", exact=False)).to_be_visible()
        expect(page.get_by_text("a test session")).to_have_count(0)
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_stop_reaches_tph_and_says_when_no_turn_is_running(
        page, panel, expect, sign_in, open_view, titles, seeded):
    """The Stop button is wired through the panel's proxy to TPH's own
    ``POST /sessions/<id>/stop``: with the turn already answered there is
    nothing to stop, and the page says so in TPH's words."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    _send(page, "Please plan the next Task.")
    expect(page.get_by_role("heading", name=HEADING, exact=True)
           ).to_be_visible(timeout=15_000)
    _wait_for_tph_turns()

    page.get_by_role("button", name="Stop", exact=True).click()
    expect(page.get_by_text("no turn is running for this session", exact=False)
           ).to_be_visible()
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_the_owner_switches_web_research_on_for_one_session(
        page, panel, expect, sign_in, open_view, titles, walked, seeded):
    """The session's Tool Groups are switches in the conversation's head: both
    off in a new session; checking "Web research" sends TPH the whole list
    the owner wants on, through the panel's proxy, the conversation says which
    tools the Planner now holds, and the switch is still on when the page reads
    the session again."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)

    with walked("planning-tool-groups"):
        research = page.get_by_role("checkbox", name="Web research", exact=True)
        proposals = page.get_by_role(
            "checkbox", name="Proposals of skills, Workers and settings", exact=True)
        expect(research).to_be_visible(timeout=15_000)
        expect(research).not_to_be_checked()
        expect(proposals).not_to_be_checked()

        with page.expect_request(
                lambda r: r.method == "POST" and "/tph/sessions/" in r.url
                and r.url.endswith("/groups")) as posted:
            research.click()
        assert posted.value.post_data_json == {"groups": ["research"]}

        expect(page.get_by_text("Tools for this session: Web research switched on.")
               ).to_be_visible()
        expect(page.get_by_text("The owner switched on more tools for this session",
                                exact=False)).to_be_visible(timeout=15_000)
        expect(research).to_be_checked()
        expect(research).to_be_enabled()
        expect(proposals).not_to_be_checked()

        # Read again from TPH, not from what the page remembers.
        page.reload()
        research = page.get_by_role("checkbox", name="Web research", exact=True)
        expect(research).to_be_visible(timeout=15_000)
        expect(research).to_be_checked()
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_web_read_card_shows_its_url_as_a_link_that_opens_a_new_tab(
        page, panel, expect, sign_in, open_view, titles, walked, seeded):
    """A research tool card is read by a person, so the query and the
    URL it asked and the URL it read are text — and a URL is a link that opens
    in a new tab with ``rel="noopener"``, so the page it opens can never reach
    back through ``window.opener`` into the panel."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    # The scripted Planner answers with `reply` after the question, so the
    # `web_read` call the script would have to hold is never made: this file's
    # TPH offers no tools (`test_journey.TPH_PROFILE`), and the real call is
    # `tests/test_tph_research.py`'s. What is left to prove here is the card
    # itself, so it is built by the view's own function — the same one the
    # transcript calls for a `tool_call` event — from the argument, the result
    # and the event shape the other tests in this file already see.
    page.evaluate(
        """([name, args, result]) => {
            const card = window.TS.planningCard(name, args, result);
            document.getElementById('content').appendChild(card);
        }""",
        ["web_read", {"url": RESEARCH_URL},
         f"external web text\n{UNTRUSTED_HEADER}\n\nThe page's text, as the reader"
         " answered it."])

    with walked("planning-research"):
        # A card is collapsed (the transcript's own tests open one first), so
        # it is opened here the way a person opens it.
        page.locator("summary", has_text="web_read").click()
        link = page.get_by_role("link", name=RESEARCH_URL)
        expect(link).to_be_visible()
        assert link.get_attribute("href") == RESEARCH_URL
        assert link.get_attribute("target") == "_blank"
        rel = (link.get_attribute("rel") or "").split()
        assert "noopener" in rel, rel
        assert "noreferrer" in rel, rel
        # The result, once the card is opened, is labelled external web text.
        # The view renders text, never markup: the result is one <pre> whose
        # text is the label the model would read.
        result = page.locator("pre.planning-tool-result")
        expect(result).to_contain_text("external web text")
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_plan_is_approved_and_released_with_one_action_each(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """The rail's two plan actions: every draft approved after one reading,
    then every approved Task released — two clicks for a plan of two Tasks,
    where the cards would take four."""
    from agentctl import queue, spec
    from test_edit_parked import make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    tasks = [make_task(conn, project, session=session, title=title)
             for title in ("read the amount", "write the booking")]
    # The second Task replaces a rule: it is of type `change`.
    conn.execute("SELECT tomsquad_set_task_type(%s, 'change', 'panel')", (tasks[1],))
    conn.commit()
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()

    # Two Tasks that do not wait on each other: the rail says they can run
    # side by side, and leaves the concurrency limit to the owner.
    expect(rail.get_by_text("Up to 2 of these Tasks do not wait on each other",
                            exact=False)).to_be_visible()

    with walked("planning-plan-approve", control="Approve all"):
        rail.get_by_role("button", name="Approve all (2)", exact=True).click()
        dialog = page.get_by_role("dialog", name="Approve 2 specifications?",
                                  exact=True)
        expect(dialog).to_be_visible()
        # The approval does not replace the reading: both specifications are on
        # the one sheet, each with the hash the approval will name.
        for task_id, title in zip(tasks, ("read the amount", "write the booking")):
            sheet = dialog.get_by_role("region", name=f"Task {task_id}", exact=True)
            expect(sheet.get_by_text(title, exact=True)).to_be_visible()
            expect(sheet.get_by_text(
                f"sha256 {spec.state(conn, task_id)['sha256']}")).to_be_visible()
        # The sheet of the `change` Task says in words what its type allows;
        # the feature's sheet says nothing of the kind.
        says = "This Task may change or remove existing tests"
        expect(dialog.get_by_role("region", name=f"Task {tasks[1]}", exact=True)
               .get_by_text(says, exact=True)).to_be_visible()
        expect(dialog.get_by_role("region", name=f"Task {tasks[0]}", exact=True)
               .get_by_text(says, exact=False)).to_have_count(0)
        dialog.get_by_role("button", name="Approve these 2 specifications",
                           exact=True).click()
        expect(page.get_by_text("2 specifications approved", exact=False)
               ).to_be_visible()
        assert all(spec.state(conn, task_id)["approved"] for task_id in tasks)

    with walked("planning-plan-release", control="Release all"):
        expect(rail.get_by_role("button", name="Approve all (2)", exact=True)
               ).to_have_count(0)
        rail.get_by_role("button", name="Release all (2)", exact=True).click()
        expect(page.get_by_text("2 Tasks released", exact=False)).to_be_visible()
        assert [queue.task(conn, task_id)["state"] for task_id in tasks] == [
            "queued", "queued"]
        expect(rail.get_by_role("button", name="Release all (2)", exact=True)
               ).to_have_count(0)
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_plan_is_approved_and_released_with_one_go(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """The owner's go — one click, after one reading, approves every draft
    of the plan and releases every Task of it, and merges nothing. The two
    single steps stay beside it."""
    from agentctl import queue, spec
    from test_edit_parked import make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    titles_ = ("read the amount", "write the booking")
    tasks = [make_task(conn, project, session=session, title=title)
             for title in titles_]
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", tuple(tasks))
    conn.commit()
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()

    with walked("planning-plan-go", control="Go"):
        # The single steps stay beside the go.
        expect(rail.get_by_role("button", name="Approve all (2)", exact=True)
               ).to_be_visible()
        rail.get_by_role("button", name="Go (2)", exact=True).click()
        dialog = page.get_by_role(
            "dialog", name="Approve 2 specifications and release 2 Tasks?", exact=True)
        expect(dialog).to_be_visible()
        # The go does not replace the reading: both specifications are on the
        # one sheet, each with the hash the go will name, and the dialog says
        # that nothing is merged.
        for task_id, title in zip(tasks, titles_):
            sheet = dialog.get_by_role("region", name=f"Task {task_id}", exact=True)
            expect(sheet.get_by_text(title, exact=True)).to_be_visible()
            expect(sheet.get_by_text(
                f"sha256 {spec.state(conn, task_id)['sha256']}")).to_be_visible()
        expect(dialog.get_by_text("Nothing is merged.", exact=False)).to_be_visible()
        dialog.get_by_role("button", name="Approve 2 and release 2", exact=True).click()
        expect(page.get_by_text("2 specifications approved and 2 Tasks released",
                                exact=False)).to_be_visible()
        assert all(spec.state(conn, task_id)["approved"] for task_id in tasks)
        assert [queue.task(conn, task_id)["state"] for task_id in tasks] == [
            "queued", "queued"]
        # Nothing is left for the plan's actions to do.
        expect(rail.get_by_role("button", name="Go (2)", exact=True)).to_have_count(0)
        expect(rail.get_by_role("button", name="Release all (2)", exact=True)
               ).to_have_count(0)
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_replacement_on_the_rail_names_what_its_go_ends(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """A re-cut names the Task it replaces: the rail's card and the go's sheet
    say so, and the go — the owner's release — cancels the old Task and moves
    the Task that waited on it to the re-cut, in one action."""
    from agentctl import queue
    from test_edit_parked import OTHER_SESSION, make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    old = make_task(conn, project, state="failed", session=OTHER_SESSION,
                    title="the old cut")
    waiting = make_task(conn, project, state="queued", session=OTHER_SESSION,
                        title="waits on the old cut")
    recut = make_task(conn, project, session=session, title="the re-cut")
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (old, waiting))
    conn.execute("UPDATE tasks SET replaces = %s WHERE id = %s", (old, recut))
    conn.commit()
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()

    with walked("planning-plan-go-replacement", control="Go"):
        card = rail.get_by_role("article", name=f"Task {recut}: the re-cut", exact=True)
        expect(card.get_by_text("Replaces", exact=True)).to_be_visible()
        expect(card.get_by_text("the old cut", exact=True)).to_be_visible()
        rail.get_by_role("button", name="Go (1)", exact=True).click()
        dialog = page.get_by_role(
            "dialog", name="Approve 1 specification and release 1 Task?", exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text(f"the go ends #{old}", exact=False)).to_be_visible()
        dialog.get_by_role("button", name="Approve 1 and release 1", exact=True).click()
        expect(page.get_by_text(f"Replaced: #{old} cancelled", exact=False)
               ).to_be_visible()
        assert queue.task(conn, old)["state"] == "cancelled"
        assert queue.task(conn, recut)["state"] == "queued"
        blockers = conn.execute("SELECT blocker_id FROM task_dependencies"
                                " WHERE blocked_id = %s", (waiting,)).fetchall()
        conn.commit()
        assert blockers == [(recut,)]
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_the_approval_of_a_replacement_shows_what_its_release_ends(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """The name of the Task a Replacement replaces is part of its
    Specification: the owner sees it in the approval dialog, beside the hash
    that covers it."""
    from agentctl import spec
    from test_edit_parked import OTHER_SESSION, make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    old = make_task(conn, project, state="failed", session=OTHER_SESSION,
                    title="the cut that failed")
    recut = make_task(conn, project, session=session, title="the re-cut")
    conn.execute("UPDATE tasks SET replaces = %s WHERE id = %s", (old, recut))
    conn.commit()
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()

    with walked("planning-approve-replacement", control="Approve"):
        card = rail.get_by_role("article", name=f"Task {recut}: the re-cut", exact=True)
        card.get_by_role("button", name="Approve", exact=True).click()
        dialog = page.get_by_role("dialog",
                                  name=f"Approve the specification of Task #{recut}?",
                                  exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text("Replaces", exact=True)).to_be_visible()
        expect(dialog.get_by_text("the cut that failed", exact=True)).to_be_visible()
        expect(dialog.get_by_text(f"Its release ends #{old}", exact=False)
               ).to_be_visible()
        dialog.get_by_role("button", name="Approve this specification",
                           exact=True).click()
        expect(page.get_by_text(f"Task #{recut} approved", exact=False)).to_be_visible()
        assert spec.state(conn, recut)["approved"]
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_re_plan_hands_a_failed_task_to_the_planner_in_its_own_session(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """Re-plan, beside Requeue in the Task view of a failed Task the seeded plan's
    session filed: a dialog says what it does, and the owner lands in that
    session, where the turn's first message is a card that says the system
    wrote it — the owner typed nothing — and the Planner's answer follows. The
    Task stays failed: only the owner's go on a Replacement ends it."""
    from agentctl import queue

    failed = seeded["failed"]
    sign_in(page, panel, expect=expect)
    open_view(page, "board", expect=expect, headings=titles)
    card = page.get_by_role("article", name=f"Task {failed}: a failed task")
    expect(card).to_be_visible()
    # The card draws the table's controls; re-plan is the Task view's.
    expect(card.get_by_role("button", name="Re-plan", exact=True)).to_have_count(0)
    card.click()
    drawer = page.get_by_role("dialog", name="Task")

    with walked("replan", view="board", control="Re-plan"):
        expect(drawer.get_by_role("button", name="Requeue", exact=True)).to_be_visible()
        drawer.get_by_role("button", name="Re-plan", exact=True).click()
        dialog = page.get_by_role(
            "dialog", name=f"Hand Task #{failed}'s failure to the Planner?",
            exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text("You do not type it", exact=False)).to_be_visible()
        dialog.get_by_role("button", name="Re-plan", exact=True).click()
        expect(page.get_by_role("status").filter(
            has_text=f"Task #{failed} handed to the Planner")).to_be_visible()

    with walked("planning-replan"):
        expect(page.get_by_text(
            f"Written by the system for your re-plan of Task #{failed}",
            exact=False)).to_be_visible(timeout=15_000)
        expect(page.get_by_text("not typed by the owner", exact=False)).to_be_visible()
        expect(page.get_by_role("heading", name=HEADING, exact=True)
               ).to_be_visible(timeout=15_000)
        assert page.evaluate("location.hash").endswith(test_journey.PLAN_SESSION)
        assert page.page_errors == [], "the planning view threw"
    assert queue.task(conn, failed)["state"] == "failed"


@requires_browser
def test_a_plan_is_cancelled_with_one_action_and_its_pull_requests_are_left(
        page, panel, expect, sign_in, open_view, titles, walked, seeded, conn):
    """The owner gives a plan up with one click: every Task of it that waits is
    cancelled, and the one with a pull request is named and left to him."""
    from agentctl import queue
    from test_edit_parked import make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    parked = make_task(conn, project, session=session, title="still a draft")
    failed = make_task(conn, project, state="failed", session=session,
                       title="failed twice")
    reviewing = make_task(conn, project, state="reviewing", session=session,
                          title="waits for its merge")
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()

    with walked("planning-plan-cancel", control="Cancel plan"):
        rail.get_by_role("button", name="Cancel plan (2)", exact=True).click()
        dialog = page.get_by_role("dialog", name="Cancel this plan?", exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text(f"Cancelled: #{parked}, #{failed}.", exact=True)
               ).to_be_visible()
        expect(dialog.get_by_text(f"Left to you, with a pull request: #{reviewing}.",
                                  exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Cancel plan", exact=True).click()
        expect(page.get_by_text("Plan cancelled: 2 Tasks cancelled", exact=False)
               ).to_be_visible()
        assert [queue.task(conn, task_id)["state"]
                for task_id in (parked, failed, reviewing)] == [
            "cancelled", "cancelled", "reviewing"]
        expect(rail.get_by_role("button", name="Cancel plan (2)", exact=True)
               ).to_have_count(0)
        assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_draft_on_the_rail_offers_approve_and_an_approved_one_release(
        page, panel, expect, sign_in, open_view, titles, seeded, conn):
    """Package 11: the rail's card offered "Release" for a draft, which the
    queue then refused ("not approved"). A draft offers "Approve", like the
    Board's card; once approved, the same card offers "Release" and no longer
    "Approve" — never both, never the one that cannot work."""
    from agentctl import spec
    from test_edit_parked import make_task

    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    _open_new_session(page, expect, test_journey.SLUG)
    session = page.evaluate("location.hash").rsplit("/", 1)[1]
    project = conn.execute("SELECT id FROM projects WHERE slug = %s",
                           (test_journey.SLUG,)).fetchone()[0]
    task_id = make_task(conn, project, session=session, title="read the amount")
    rail = page.get_by_role("complementary", name="Tasks this session filed")
    rail.get_by_role("button", name="Refresh", exact=True).click()
    card = rail.get_by_role("article", name=f"Task {task_id}: read the amount",
                            exact=True)
    expect(card).to_be_visible()

    expect(card.get_by_role("button", name="Approve", exact=True)).to_be_visible()
    expect(card.get_by_role("button", name="Release", exact=True)).to_have_count(0)

    card.get_by_role("button", name="Approve", exact=True).click()
    dialog = page.get_by_role("dialog",
                              name=f"Approve the specification of Task #{task_id}?",
                              exact=True)
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Approve this specification",
                       exact=True).click()
    expect(page.get_by_text(f"Task #{task_id} approved", exact=False)).to_be_visible()
    assert spec.state(conn, task_id)["approved"]

    expect(card.get_by_role("button", name="Release", exact=True)).to_be_visible()
    expect(card.get_by_role("button", name="Approve", exact=True)).to_have_count(0)
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_only_a_reply_handed_over_is_drawn_as_the_planners_answer(
        page, panel, expect, sign_in, open_view, titles):
    """A `reply` whose result says it was delivered is the Planner's bubble; one
    answered "not run" — after a refused call, or a second `reply` — stays a
    tool card, because the owner was never handed that message."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(
        """(events) => {
            const box = document.createElement('div');
            box.id = 'transcript-under-test';
            for (const node of window.TS.planningTranscript(events)) box.appendChild(node);
            document.getElementById('content').appendChild(box);
        }""",
        [
            {"kind": "tool_call", "payload": {"id": "c1", "name": "reply",
                                              "arguments": {"message": "Held back."}}},
            {"kind": "tool_result", "payload": {
                "id": "c1", "content": "not run: an earlier call in this reply"
                                       " was refused — read its result first"}},
            {"kind": "tool_call", "payload": {"id": "c2", "name": "reply",
                                              "arguments": {"message": "Handed over."}}},
            {"kind": "tool_result", "payload": {
                "id": "c2", "content": "your message was handed to the owner;"
                                       " this turn has ended",
                "delivered": True}},
        ])
    box = page.locator("#transcript-under-test")
    expect(box.locator(".planning-msg-assistant")).to_have_count(1)
    expect(box.locator(".planning-msg-assistant")).to_contain_text("Handed over.")
    expect(box.locator("summary", has_text="reply")).to_have_count(1)
    expect(box.locator(".planning-msg-assistant", has_text="Held back.")).to_have_count(0)
    assert page.page_errors == [], "the planning view threw"
