"""tests/test_planning_stream.py — the planning chat holds one
stream, and the message it was given.

The Planning tab is the panel's own chat over TPH,
and its conversation arrives on one long-lived stream. The view's lifecycle is
JavaScript, so the browser tier (``tests/browser/test_panel_planning.py``) is
where its behaviour is proved; this file pins the three facts that carried the
defect, in the source that carries them, because the check tier is the only
tier that runs here.

Each fact is one case:

* ``connecting`` is not a failure: ``openTphStream`` reports it synchronously
  when a stream is created, and a retry armed from it turns one stream into one
  per two seconds;
* ``open()`` closes the stream it replaces, so a re-render cannot leave two
  EventSources reading one session;
* ``sendMessage()`` clears the composer only after TPH has the message, so a
  refusal leaves the text where the human typed it.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VIEW = ROOT / "planner_panel" / "public" / "view-planning.js"
API = ROOT / "planner_panel" / "public" / "api.js"


def _between(text: str, start: str, end: str) -> str:
    """The source from ``start`` up to the first ``end`` after it."""
    first = text.index(start)
    return text[first:text.index(end, first)]


def test_the_synchronous_connecting_state_arms_no_retry():
    """``connecting`` is reported the moment a stream is made — it is not a death."""
    api = API.read_text(encoding="utf-8")
    assert api.index("handlers.onState('connecting')") < api.index("es.onopen")

    view = VIEW.read_text(encoding="utf-8")
    handler = _between(view, "onState: (state) => {", "\n        });")
    guard = handler.index("if (state === 'connecting') return;")
    assert guard < handler.index("stream.close()")
    assert guard < handler.index("setTimeout(open")


def test_opening_a_stream_closes_the_one_it_replaces():
    """One stream per session: the replaced one is closed before the next is made."""
    view = VIEW.read_text(encoding="utf-8")
    opening = _between(view, "const open = () => {", "this.stream = stream;")
    assert opening.index("this.closeStream()") < opening.index("TS.api.tphStream(")
    assert opening.count("TS.api.tphStream(") == 1


def test_the_composer_keeps_the_text_until_tph_has_it():
    """A refused or queued send must not leave an empty field and no bubble."""
    view = VIEW.read_text(encoding="utf-8")
    sending = _between(view, "async sendMessage() {", "async answerQuestion")
    answered = sending.index("await TS.api.tphSendMessage")
    cleared = sending.index("this.composeInput.value = ''")
    assert answered < cleared

    catch = sending[sending.index("catch (err) {"):]
    assert "composeInput.value" not in catch

def test_the_planners_inline_markdown_is_drawn_as_elements_with_text_nodes():
    """``**bold**``, ``*emphasis*`` and a backticked name inside a paragraph, a
    list item or a heading are elements, not the characters that mark them.

    The Planner's reply is untrusted text, so the inline renderer keeps the
    block renderer's rule: every piece reaches the DOM as a text node or through
    ``h()``'s ``text``, and nothing in this view parses a string as HTML.
    """
    view = VIEW.read_text(encoding="utf-8")
    assert "innerHTML" not in view
    assert "insertAdjacentHTML" not in view

    inline = _between(view, "function inlineNodes(", "function markdownNodes(")
    assert "h('code', { class: 'doc-inline-code', text:" in inline
    assert "h('strong', {}, inlineNodes(" in inline
    assert "h('em', {}, inlineNodes(" in inline
    # A lookbehind is a syntax error in a browser that lacks it, and a syntax
    # error in this file is a Planning tab that never draws.
    assert "(?<" not in view

    blocks = _between(view, "function markdownNodes(", "function messageBubble(")
    # The three blocks that hold prose go through the inline renderer; a
    # fenced block stays the text it is.
    assert "{ class: 'planning-md-heading' }, inlineNodes(heading[2])" in blocks
    assert "h('li', {}, inlineNodes(item))" in blocks
    assert "{ class: 'planning-md-paragraph' }, inlineNodes(para.join(' '))" in blocks
    assert "h('code', { text: body.join('\\n') })" in blocks
