"""tests/browser/test_panel_planning_questions.py — a question card chooses
freely, submits once, and never loses a choice to a re-render.

The Planning view renders the Planner's ``ask_user_question`` as a card of option
buttons. Two behaviours are proved here, both reported from the Planning view:

1. **One click settles one question, not the card.** A Planner that asks ten
   questions in one call is one card with ten blocks; clicking the first used
   to disable every button on the card, so the nine remainders could never be
   answered and the turn was stuck.
2. **A choice is changeable and nothing is posted until Submit.** The card has
   its own Submit button, disabled with a reason until every question has an
   answer; clicking another option of the same question replaces the choice,
   and no answer is posted before Submit. The view's transcript is rebuilt on
   every stream event, so the choices also have to survive a rebuild — the
   "it resets when I go idle" report.

The card is built by the view's own function — the same one the transcript
calls for a ``question`` event — from the event shape
``agentctl/tph/loop.py`` writes for ``ask_user_question``. The scripted
Planner behind the other Planning tests asks one question; asking ten would
mean ten more scripted turns for one view behaviour, so this file proves the
view's own function directly.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO / "tests"))

from _support import requires_browser  # noqa: E402,F401

#: Two questions in one call, each with two options — the shape the Planning
#: view sees in the browser: "Project home" and "Buyer audience".
QUESTIONS = [
    {"id": "home", "header": "Project home",
     "question": "Which project should hold the new app?",
     "options": [{"label": "A brand-new project"},
                 {"label": "order-app", "description": "the seeded project"}]},
    {"id": "buyers", "header": "Buyer audience",
     "question": "Who are the buyers ordering through the platform?",
     "options": [{"label": "Restaurants only"},
                 {"label": "Any B2B buyer"}]},
]

EXPECTED_ANSWER = ("Which project should hold the new app?: A brand-new project\n"
                   "Who are the buyers ordering through the platform?: "
                   "Restaurants only")

# `page.evaluate` takes ONE argument: a list passed directly arrives as that
# list, so the arrow function would receive `[[q1, q2], null]` and read it as
# its `questions`. The object wrapper is what makes two values two parameters.
_BUILD = """({questions, choices, typed}) => {
    window.__answers = [];
    const card = window.TS.planningQuestionCard(
        {id: 'call_1_0', name: 'ask_user_question', arguments: {questions}},
        (id, content) => { window.__answers.push([id, content]); card.setAnswered(content); },
        choices, typed);
    document.body.appendChild(card.node);
    // A card built from the wrong payload shape renders no options at all;
    // fail loud here rather than as a timeout on a button that never existed.
    if (!card.node.querySelector('.planning-question-options')) {
        throw new Error('the card rendered no options: check the payload shape');
    }
    return card.answerText();
}"""


@requires_browser
def test_choosing_one_question_leaves_the_others_answerable_until_submit(
        page, panel, expect, sign_in, open_view, titles):
    """Clicking the first question's option leaves the second clickable and
    posts nothing; Submit — the card's own button — is disabled until both are
    answered, and then posts the one answer naming both."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(_BUILD, {'questions': QUESTIONS, 'choices': None,
                           'typed': None})

    from_first = page.get_by_role("button", name="A brand-new project", exact=True)
    from_second = page.get_by_role("button", name="Restaurants only", exact=True)
    other_second = page.get_by_role("button", name="Any B2B buyer", exact=True)
    submit = page.get_by_role("button", name="Submit answers", exact=True)
    expect(from_first).to_be_visible()
    # Submit is there from the start, and says why it cannot be pressed.
    expect(submit).to_be_disabled()
    expect(page.get_by_text("2 of 2 unanswered", exact=True)).to_be_visible()

    from_first.click()
    # The first question is chosen, and still changeable — this is the fix.
    expect(from_first).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="order-app", exact=True)).to_be_enabled()
    # The second question is untouched.
    expect(from_second).to_be_enabled()
    expect(other_second).to_be_enabled()
    expect(submit).to_be_disabled()
    expect(page.get_by_text("1 of 2 unanswered", exact=True)).to_be_visible()
    # Nothing is posted until every question has an answer — and Submit.
    assert page.evaluate("window.__answers") == []

    from_second.click()
    expect(submit).to_be_enabled()
    assert page.evaluate("window.__answers") == []
    submit.click()

    expect(page.get_by_text("Answered: Which project should hold the new app?",
                            exact=False)).to_be_visible()
    answers = page.evaluate("window.__answers")
    assert answers == [["call_1_0", EXPECTED_ANSWER]], answers
    # Submitted: the card is final, and Submit cannot post twice.
    expect(submit).to_be_disabled()
    expect(from_second).to_be_disabled()
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_choice_can_be_changed_before_submit_and_the_answer_follows_it(
        page, panel, expect, sign_in, open_view, titles):
    """Choosing, then choosing again on the same question, leaves exactly one
    option marked and submits the second choice."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(_BUILD, {'questions': [
        {"id": "model-choice", "question": "cheap or fast?",
         "options": [{"label": "cheap"}, {"label": "fast"}]}],
         'choices': None, 'typed': None})

    cheap = page.get_by_role("button", name="cheap", exact=True)
    fast = page.get_by_role("button", name="fast", exact=True)
    submit = page.get_by_role("button", name="Submit answers", exact=True)
    cheap.click()
    expect(cheap).to_have_attribute("aria-pressed", "true")
    cheap.click()  # re-clicking the chosen one is still a choice, not a lock
    fast.click()
    expect(fast).to_have_attribute("aria-pressed", "true")
    expect(cheap).to_have_attribute("aria-pressed", "false")
    expect(cheap).to_be_enabled()  # still changeable back
    assert page.evaluate("window.__answers") == []

    submit.click()
    assert page.evaluate("window.__answers") == [["call_1_0", "cheap or fast?: fast"]]
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_choices_survive_a_re_render_of_the_transcript(
        page, panel, expect, sign_in, open_view, titles):
    """The transcript is rebuilt on every stream event; the view keeps the
    un-submitted choices, so a rebuild restores them instead of wiping them."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(_BUILD, {'questions': QUESTIONS, 'choices': None,
                           'typed': None})
    page.get_by_role("button", name="A brand-new project", exact=True).click()

    # A rebuild with the view's carried map, exactly as `transcriptNodes`
    # hands it to the card on the next stream event.
    page.evaluate("document.querySelectorAll('.planning-card-question').forEach((n) => n.remove())")
    page.evaluate(_BUILD, {'questions': QUESTIONS,
                           'choices': {'home': 'order-app'}})
    expect(page.get_by_role("button", name="order-app", exact=True)
           ).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="A brand-new project", exact=True)
           ).to_have_attribute("aria-pressed", "false")
    # One of the two is restored, so Submit is still waiting on the other.
    expect(page.get_by_role("button", name="Submit answers", exact=True)).to_be_disabled()
    expect(page.get_by_text("1 of 2 unanswered", exact=True)).to_be_visible()
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_a_question_can_be_answered_in_the_humans_own_words(
        page, panel, expect, sign_in, open_view, titles):
    """Each question has a free-text field beside its options: typing counts as
    that question's answer, it clears the option marks, an option chosen after
    clears the text, and the submitted answer carries the typed words."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(_BUILD, {'questions': QUESTIONS, 'choices': None, 'typed': None})

    submit = page.get_by_role("button", name="Submit answers", exact=True)
    own = page.get_by_role("textbox", name=re.compile("Your own answer"))
    expect(own).to_have_count(2)
    home_field = own.nth(0)
    buyers_field = own.nth(1)
    expect(home_field).to_be_visible()

    # A field someone focused and left blank is not an answer.
    home_field.click()
    home_field.press_sequentially("   ")
    expect(submit).to_be_disabled()
    expect(page.get_by_text("2 of 2 unanswered", exact=True)).to_be_visible()

    home_field.fill("")
    home_field.press_sequentially("A shop for offices")
    expect(home_field).to_have_class(re.compile(r"\bis-chosen\b"))
    expect(page.get_by_text("1 of 2 unanswered", exact=True)).to_be_visible()
    expect(submit).to_be_disabled()
    assert page.evaluate("window.__answers") == []

    # Typing is that question's answer; choosing an option replaces it.
    page.get_by_role("button", name="Any B2B buyer", exact=True).click()
    expect(submit).to_be_enabled()
    page.get_by_role("button", name="Restaurants only", exact=True).click()
    expect(submit).to_be_enabled()
    submit.click()

    assert page.evaluate("window.__answers") == [[
        "call_1_0",
        "Which project should hold the new app?: A shop for offices\n"
        "Who are the buyers ordering through the platform?: Restaurants only"]]
    assert page.page_errors == [], "the planning view threw"


@requires_browser
def test_choosing_an_option_clears_what_was_typed_for_that_question(
        page, panel, expect, sign_in, open_view, titles):
    """One answer per question: the field and the options cannot both hold one,
    so a question is answered once, by whichever came last."""
    sign_in(page, panel, expect=expect)
    open_view(page, "planning", expect=expect, headings=titles)
    page.evaluate(_BUILD, {'questions': [
        {"id": "q", "question": "cheap or fast?",
         "options": [{"label": "cheap"}, {"label": "fast"}]}],
        'choices': None, 'typed': None})

    own = page.get_by_role("textbox", name=re.compile("Your own answer"))
    submit = page.get_by_role("button", name="Submit answers", exact=True)
    cheap = page.get_by_role("button", name="cheap", exact=True)

    cheap.click()
    expect(cheap).to_have_attribute("aria-pressed", "true")
    own.fill("neither \u2014 as cheap as possible, honestly")
    expect(cheap).to_have_attribute("aria-pressed", "false")
    # Choosing an option then takes the answer back from the text.
    cheap.click()
    expect(own).to_have_value("")
    expect(cheap).to_have_attribute("aria-pressed", "true")
    expect(submit).to_be_enabled()
    submit.click()
    assert page.evaluate("window.__answers") == [["call_1_0", "cheap or fast?: cheap"]]
    assert page.page_errors == [], "the planning view threw"
