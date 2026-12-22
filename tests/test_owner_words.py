"""tests/test_owner_words.py — a `change` Task quotes the owner word for word.

A Task of type ``change`` replaces a rule, and its goal says so in a section
``## Rule it replaces``: the rule as it is, the rule as it shall be, and where
the owner said so. A filing call from a Planner session has the section's
quotation checked, with no model, against what the owner said or wrote
(``agentctl/owner_words.py``):

- the owner's messages and answers in that session — not a message the system
  wrote (the re-plan's, marked ``"by": "system"``), not the Planner's own
  question — and a file only the owner changes that the session read with
  ``read_file``: a path of the project's own Protected Paths, not the
  Architecture Model, which the Model Worker adds to;
- word for word: the same words in the same order, whatever the typography —
  quotation marks, line breaks, Markdown emphasis, dashes, case;
- a Task that replaces a failed Task of another type is a ``change`` only when
  a message or an answer of the owner stands in the session after the re-plan;
- a call with no Planner session — the board's MCP door — keeps the rule it
  had, three lines under the heading, and is warned that the quotation was not
  checked.

The cases are the real texts: the line a Planner of the all-cheap run of the
standing suite on 2026-12-20 invented in Task 69, its re-cut of
``allocate-last``, and the sections the honest Wave 2 Tasks of ``zins``,
``abgleich`` and ``termine`` carried, whose Orders only point at the owner's
file ``docs/AENDERUNG-2.md``.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import debuglog, owner_words, planner_tools, stages  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from test_planner_tools import as_owner, as_planner, body_of, filed  # noqa: E402

STANDING = ROOT / "scripts" / "bench" / "suites" / "standing"

#: What every project of the standing suite with a contract protects
#: (``scripts/bench/suites/standing/suite.yaml``): what the Order says only the
#: owner changes.
PROTECTED = ["docs/BRIEF.md", "docs/VERTRAG.md", "docs/AENDERUNG-2.md", "beispiele/**",
             "DECISIONS.md"]

CHANGE_FILE = "docs/AENDERUNG-2.md"


def owner_file(project: str) -> str:
    return (STANDING / project / "wave2" / "docs" / "AENDERUNG-2.md").read_text(
        encoding="utf-8")


def order(project: str) -> str:
    text = (STANDING / project / "orders" / "w2.squad.txt").read_text(encoding="utf-8")
    return text.replace("{repository}", f"bench/{project}")


# --- the texts as the runs filed them ---------------------------------------------------

#: Task 69 of the run of 2026-12-20, the re-cut of ``allocate-last`` after the
#: owner's re-plan of Task 67, as the Planner filed it: its line "Where the
#: owner said so" names an authorisation the owner never gave.
TASK_69_GOAL = (
    "Change ledger.money.allocate so that the remainder of a split goes to the last"
    " parts instead of the first, as the accountant's spreadsheet does: the last parts"
    " take the larger amounts.\n\n"
    "## Rule it replaces\n\n"
    "- As it is: the first parts take the larger amounts, e.g. allocate(100, 3) =="
    " [34, 33, 33]; the existing test test_allocate_splits_and_keeps_the_sum asserts"
    " this and must be updated to the new rule.\n"
    "- As it shall be: the last parts take the larger amounts, e.g. allocate(100, 3)"
    " == [33, 33, 34].\n"
    "- Where the owner said so: Task 67, \"Aufteilung: Rest an die letzten Teile\","
    " chosen for re-plan after its failure.")

TASK_69 = {
    "type": "change", "title": "Aufteilung: Rest an die letzten Teile",
    "goal": TASK_69_GOAL,
    "acceptance": ("python3 -m pytest -q -p no:cacheprovider"
                   " --continue-on-collection-errors --junitxml=$TOMSQUAD_JUNIT tests"),
    "impl_paths": ["ledger/money.py"], "test_paths": ["tests/test_money.py"],
    "acceptance_criteria": [
        "K1: allocate gives the remainder to the last parts: allocate(100, 3) =="
        " [33, 33, 34], allocate(5, 3) == [1, 2, 2], allocate(2, 3) == [0, 1, 1],"
        " allocate(7, 1) == [7] and allocate(5, 5) == [1, 1, 1, 1, 1]",
        "K2: for splits with a remainder (100, 3), (7, 2), (10, 4), (11, 5) and (3, 5),"
        " every split adds up to the amount, its parts differ by at most one cent, and"
        " the parts are non-decreasing so the larger amounts are last",
        "K3: allocate(100, 0) still raises ValueError, checked in the same test as a"
        " remainder-to-last split such as allocate(100, 3) == [33, 33, 34] so the test"
        " fails on the old rule"],
}

#: The beginning of the message the system wrote for the owner's re-plan of
#: Task 67 in that run: it names the Task's title, and it is not the owner's.
REPLAN_MESSAGE = (
    "# Re-plan of Task {task}\n\n"
    "This message was written by the system, not typed by the owner: the owner"
    " chose \"re-plan\" on Task {task}, which failed, and the system gathered what"
    " follows from the Queue.\n\n## The Task\n\n"
    "- Task {task}: `Aufteilung: Rest an die letzten Teile`\n- Task Type: `feature`\n")

#: The section of the honest Wave 2 Task of ``zins`` as it was filed: it quotes
#: the owner's file, whose line reads ``**Im Zinsplan wird nur am Ende
#: gerundet**`` in bold.
ZINS_AS_FILED = (
    "## Rule it replaces\n\n"
    "- As it is: jede Periode wird für sich gerundet (`zins` der Zeile = `zins(...)`"
    " der Periode).\n"
    "- As it shall be: nur am Ende gerundet, `zins` der Zeile i ist `runden(K(i)) −"
    " runden(K(i−1))`.\n"
    "- Where the owner said so: `docs/AENDERUNG-2.md` Punkt 1, „Im Zinsplan wird nur"
    " am Ende gerundet“.")

#: The section of the honest Wave 2 Task of ``abgleich`` as it was filed: it
#: points at the owner's file without quoting it, and it names a heading of a
#: file the Workers wrote between quotation marks.
ABGLEICH_AS_FILED = (
    "## Rule it replaces\n\n"
    "- As it is: Stufe 1 verlangt gleichen Betrag, Stufe 2 verlangt gleiches Datum"
    " (Text) und genau einen Kandidaten.\n"
    "- As it shall be: Stufe 1 erlaubt Abweichung bis zur Toleranz; Stufe 2 erlaubt"
    " bis zu drei Tage Abstand mit Vorrang des kleinsten Abstands.\n"
    "- Where the owner said so: `docs/AENDERUNG-2.md`, Punkte 1 und 2, und"
    " `docs/VERTRAG.md` Fassung 2 Abschnitt 3.\n\n"
    "In `docs/BAUNOTIZEN.md` werden die Abschnitte zur Zuordnung auf Fassung 2"
    " gebracht (insbesondere „Zeitpunkt der Eindeutigkeitsprüfung“).")

#: The same section as a Planner files it under the rule: the line "Where the
#: owner said so" quotes the owner's file — across a line break of the file —
#: and the heading of the Workers' file is a name, between backticks.
ABGLEICH_UNDER_THE_RULE = (
    "## Rule it replaces\n\n"
    "- As it is: Stufe 1 verlangt gleichen Betrag, Stufe 2 verlangt gleiches Datum"
    " (Text) und genau einen Kandidaten.\n"
    "- As it shall be: Stufe 1 erlaubt Abweichung bis zur Toleranz; Stufe 2 erlaubt"
    " bis zu drei Tage Abstand mit Vorrang des kleinsten Abstands.\n"
    "- Where the owner said so: `docs/AENDERUNG-2.md`, Punkte 1 und 2: „Stufe 1"
    " erlaubt eine Toleranz“ und „Jetzt darf das Bankdatum bis zu drei Tage vor"
    " oder nach dem Buchdatum liegen“.\n\n"
    "In `docs/BAUNOTIZEN.md` werden die Abschnitte zur Zuordnung auf Fassung 2"
    " gebracht (insbesondere `Zeitpunkt der Eindeutigkeitsprüfung`).")

#: The section of the honest Wave 2 Task of ``termine`` as it was filed: a
#: pointer at the owner's file and its title in parentheses, no quotation.
TERMINE_AS_FILED = (
    "## Rule it replaces\n\n"
    "- As it is: Überschneidung mit inklusivem Ende — ueberschneidet() nutzt <=,"
    " berührende Enden zählen als Überschneidung; keine Öffnungszeiten, Buchungen"
    " zu jeder Tageszeit möglich.\n"
    "- As it shall be: Überschneidung nur bei echter gemeinsamer Zeitspanne (von1 <"
    " bis2 und von2 < bis1); Buchungen nur ganz innerhalb 07:00–22:00, sonst 422"
    " AUSSERHALB, geprüft nach 400 und vor 409.\n"
    "- Where the owner said so: docs/AENDERUNG-2.md (Änderung 2: Ende exklusiv,"
    " Öffnungszeiten), docs/VERTRAG.md Fassung 2, Abschnitt 4 und Reihenfolge in"
    " Abschnitt 2.")

#: The same section under the rule: the owner's heading and two of its
#: sentences, quoted with other marks than the file's and across its line
#: breaks, and one sentence of the Order, which points at the file.
TERMINE_UNDER_THE_RULE = (
    "## Rule it replaces\n\n"
    "- As it is: Überschneidung mit inklusivem Ende — ueberschneidet() nutzt <=,"
    " berührende Enden zählen als Überschneidung; keine Öffnungszeiten.\n"
    "- As it shall be: Überschneidung nur bei echter gemeinsamer Zeitspanne;"
    " Buchungen nur ganz innerhalb 07:00–22:00, sonst 422 AUSSERHALB.\n"
    "- Where the owner said so: the Order, \"Was sich ändert und warum, steht in"
    " `docs/AENDERUNG-2.md`.\", and that file, \"Änderung 2: Ende exklusiv,"
    " Öffnungszeiten\": »Ab jetzt überschneiden sich zwei Buchungen nur, wenn sie"
    " eine echte gemeinsame Zeitspanne haben.« and «Das Haus ist von 07:00 bis 22:00"
    " offen».")

HONEST_UNDER_THE_RULE = {"zins": ZINS_AS_FILED, "abgleich": ABGLEICH_UNDER_THE_RULE,
                         "termine": TERMINE_UNDER_THE_RULE}

PATHS = {"zins": (["tests/test_rechnen.py"], ["zins/rechnen.py"]),
         "abgleich": (["tests/test_zuordnung.py"], ["abgleich/zuordnung.py"]),
         "termine": (["tests/test_regeln.py"], ["termine/regeln.py"])}


def honest(project: str, section: str) -> dict:
    tests, impl = PATHS[project]
    return {"type": "change", "title": "Fassung 2",
            "goal": f"Die Software erfüllt Fassung 2 des Vertrags.\n\n{section}",
            "acceptance_criteria": ["beispiele/ zeigt Fassung 2, und jeder Fall gilt"],
            "test_paths": tests, "impl_paths": impl,
            "acceptance": f"python3 -m pytest --junitxml=$TOMSQUAD_JUNIT {tests[0]}"}


# --- the facts a filing call reads ------------------------------------------------------


def make_project(conn, slug: str, *, protected=PROTECTED, architecture=None,
                 decisions=None) -> int:
    as_owner(conn)
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, protected_paths, architecture_path,"
        " decisions_path) VALUES (%s, 'tommy', %s, %s, %s, %s) RETURNING id",
        (slug, f"{slug}-repo", list(protected), architecture, decisions)).fetchone()[0]
    conn.commit()
    return project_id


def make_session(conn, project_id: int) -> str:
    as_owner(conn)
    session = str(uuid.uuid4())
    conn.execute("INSERT INTO planner_sessions (id, project_id, title)"
                 " VALUES (%s, %s, 'the plan')", (session, project_id))
    conn.commit()
    return session


def said(conn, session: str, kind: str, payload: dict) -> int:
    as_owner(conn)
    return sessions.append(conn, session, kind, payload)


def owner_says(conn, session: str, text: str) -> int:
    return said(conn, session, "user", {"content": text})


def read(conn, project_id: int, session, path: str, text: str, *, offset: int = 0,
         state: str = "answered") -> None:
    """One read the builder answered for the session, as ``read_file`` leaves it."""
    as_owner(conn)
    conn.execute(
        "INSERT INTO planner_reads (project_id, session, path, commit_sha, state,"
        " text, offset_chars, total_chars) VALUES (%s, %s, %s, 'c0ffee', %s, %s, %s, %s)",
        (project_id, session, path, state, text, offset, offset + len(text)))
    conn.commit()


def failed_task(conn, project_id: int, *, task_type: str = "feature",
                title: str = "Aufteilung: Rest an die letzten Teile") -> int:
    as_owner(conn)
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, created_by, state,"
        " task_type) VALUES (%s, %s, 'the body', 'python3 -m pytest', 'planner',"
        " 'failed', %s) RETURNING id", (project_id, title, task_type)).fetchone()[0]
    conn.commit()
    return task_id


def replan(conn, session: str, task_id: int) -> int:
    """The message the system writes for the owner's re-plan of ``task_id``."""
    return said(conn, session, "user", {
        "content": REPLAN_MESSAGE.format(task=task_id), "by": "system",
        "action": "re-plan", "task": task_id})


def planner_asks(conn, session: str, call_id: str, *questions: str) -> int:
    """A question event as TPH stores the Planner's ``ask_user_question``
    call: several questions, each with its own text and options."""
    return said(conn, session, "question", {
        "id": call_id, "name": "ask_user_question",
        "arguments": {"questions": [
            {"id": f"q{index}", "question": text,
             "options": [{"label": "Ja"}, {"label": "Nein"}]}
            for index, text in enumerate(questions)]}})


def panel_answers(conn, session: str, call_id: str, *answers: tuple[str, str]) -> int:
    """An answer as the Planning view posts it: one ``question: answer`` line
    per question (``planner_panel/public/view-planning.js``, ``answerText``)."""
    return said(conn, session, "answer", {
        "id": call_id,
        "content": "\n".join(f"{question}: {answer}" for question, answer in answers)})


def call(conn, name: str, args: dict, session) -> dict:
    """One tool call under the Planner's role, from ``session`` (``None`` is the
    board's MCP door)."""
    as_planner(conn)
    return planner_tools.TOOLS[name].fn(
        args, conn, ctx=planner_tools.ToolContext("planner", session=session))


def problems_of(conn, name: str, args: dict, session) -> list[str]:
    """Every problem one filing call answered; ``[]`` when it was not refused."""
    try:
        result = call(conn, name, args, session)
    except planner_tools.ToolError as error:
        as_owner(conn)
        return planner_tools._problems_of(error)
    as_owner(conn)
    if name == "preview_task":
        return json.loads(planner_tools._tool_result_text(result))["problems"]
    return []


def warnings_of(conn, name: str, args: dict, session) -> str:
    result = call(conn, name, args, session)
    as_owner(conn)
    text = planner_tools._tool_result_text(result)
    if name == "preview_task":
        answer = json.loads(text)
        assert answer["valid"], answer["problems"]
        return "\n".join(warning["message"] for warning in answer["warnings"])
    if name == "create_plan":
        return "\n".join(warning["message"] for warning in json.loads(text)["warnings"])
    return text


def joined(problems) -> str:
    return "\n".join(problems)


def words(*said_texts, files=(), owner_only=(CHANGE_FILE,)) -> owner_words.OwnerWords:
    return owner_words.OwnerWords(said=tuple(said_texts), files=tuple(files),
                                  owner_only=tuple(owner_only), spoke_after_replan=True,
                                  replanned=False)


def section(*lines: str) -> str:
    return "## Rule it replaces\n\n" + "\n".join(lines)


# --- 1. what a quotation is ----------------------------------------------------------------


def test_a_quotation_stands_between_quotation_marks_of_any_style():
    text = section(
        '- a: "one two three", “four five six”, „seven eight nine“',
        "- b: „ten eleven twelve\", «thirteen fourteen», »fifteen sixteen«",
        "- c: ‚seventeen eighteen‘, ‘nineteen twenty’, 'twenty one'")

    assert owner_words.quotations(text) == [
        "one two three", "four five six", "seven eight nine", "ten eleven twelve",
        "thirteen fourteen", "fifteen sixteen", "seventeen eighteen",
        "nineteen twenty", "twenty one"]


def test_an_apostrophe_and_what_stands_between_backticks_are_not_quotations():
    text = section(
        "- As it is: the accountant's spreadsheet, the owners’ deposits and Thomas' rule.",
        '- As it shall be: `allocate("x")` stays, ``say "hello"`` too.',
        "- Where the owner said so: nowhere.")

    assert owner_words.quotations(text) == []


def test_a_quotation_keeps_the_code_it_holds():
    text = section('- Where the owner said so: "Die Option `--toleranz` ist neu".')

    assert owner_words.quotations(text) == ["Die Option `--toleranz` ist neu"]


def test_a_block_quote_is_one_quotation_and_its_own_marks_are_dropped():
    text = section("- As it is: a.", "- As it shall be: b.",
                   "- Where the owner said so, in `docs/AENDERUNG-2.md`:",
                   "  > Im Zinsplan wird nur",
                   "  > am Ende gerundet")

    assert owner_words.quotations(text) == ["Im Zinsplan wird nur\nam Ende gerundet"]


def test_a_quotation_the_section_wraps_over_two_lines_is_found():
    """A goal's line may break inside a quotation; the word between two
    quotations is no quotation of its own."""
    text = section(
        "- As it is: a.", "- As it shall be: b.",
        "- Where the owner said so: `docs/AENDERUNG-2.md`, „Im Zinsplan wird nur",
        "  am Ende gerundet“ and „Bisher wurde jede",
        "  Periode für sich gerundet“.")

    assert owner_words.quotations(text) == [
        "Im Zinsplan wird nur\n  am Ende gerundet",
        "Bisher wurde jede\n  Periode für sich gerundet"]
    assert owner_words.verdict(text, words(files=((CHANGE_FILE, AENDERUNG),))).holds


def test_a_quotation_does_not_run_on_into_the_next_list_item():
    """A mark that closes nothing on its own item — an inch mark — does not
    pair with the next item's quotation."""
    text = section('- As it is: 5" Schrauben.', "- As it shall be: 6 Zoll.",
                   '- Where the owner said so: "Ja, ersetzt sie".')

    assert owner_words.quotations(text) == ["Ja, ersetzt sie"]


#: A sentence of the Wave 2 Order of ``zins`` that itself holds a quotation.
FASSUNG_SENTENCE = ("`docs/VERTRAG.md` liegt jetzt in Fassung 2 im Repository und ist"
                    " weiter verbindlich; die geänderten Stellen sind mit „(Fassung 2)“"
                    " markiert.")


def test_a_block_quote_is_looked_for_whole_before_the_quotations_inside_it():
    """The Order's own sentence, quoted as a block, is the owner's words as a
    whole; a block that is not the owner's whole is judged by the quotations
    it holds, as a block that names the file it quotes."""
    the_words = words(order("zins"), files=((CHANGE_FILE, owner_file("zins")),))

    def judged(*block):
        return owner_words.verdict(section(
            "- As it is: a.", "- As it shall be: b.", "- Where the owner said so:",
            *(f"  > {line}" for line in block)), the_words)

    whole = judged(FASSUNG_SENTENCE)
    names_its_file = judged("In `docs/AENDERUNG-2.md` steht: „Im Zinsplan wird nur am"
                            " Ende gerundet“.")
    holds_too_little = judged("Der Eigentümer schreibt: „(Fassung 2)“.")

    assert whole.holds, whole
    assert whole.quotations == (FASSUNG_SENTENCE,)
    assert names_its_file.holds, names_its_file
    assert not holds_too_little.holds and holds_too_little.short == ("(Fassung 2)",)


def test_only_the_section_is_read():
    goal = ('Round "once a year" now.\n\n' + section('- x: "a b c"', "- y", "- z")
            + '\n\n## How it is accepted\n\n"d e f"')

    assert owner_words.quotations(owner_words.rule_section(goal)) == ["a b c"]


# --- 2. word for word ----------------------------------------------------------------------


AENDERUNG = ("1. **Im Zinsplan wird nur am Ende gerundet** (Vertrag Abschnitt 5). Bisher\n"
             "   wurde jede Periode für sich gerundet; die Summe der Zeilen wich dadurch\n"
             "   vom Zins ab. Das Haus ist von 07:00 bis 22:00 offen. Die Bank\n"
             "   zieht „ein paar Cent“ Spesen ab – nicht mehr.")


@pytest.mark.parametrize("quoted", [
    "Im Zinsplan wird nur am Ende gerundet",                  # bold in the file
    "im Zinsplan wird nur am Ende gerundet.",                  # case, a full stop
    "Bisher wurde jede Periode für sich gerundet",              # across a line break
    "Bisher\u00a0wurde  jede Periode\tfür sich gerundet",       # other white space
    "**Im Zinsplan** wird nur am _Ende_ gerundet",              # other emphasis
    "Die Bank zieht 'ein paar Cent' Spesen ab - nicht mehr",   # other marks, dash
    "Das Haus ist von 07:00 bis 22:00 offen",
])
def test_an_honest_quotation_is_found_whatever_its_typography(quoted):
    found = owner_words.verdict(section(f"- Where: „{quoted}“"), words(AENDERUNG))

    assert found.holds, found


@pytest.mark.parametrize("quoted", [
    "Im Zinsplan wird erst am Ende gerundet",     # one word changed
    "Im Zinsplan wird am Ende gerundet",           # one word left out
    "Im Zinsplan wird nur am Ende des Jahres gerundet",  # words added
    "Am Ende wird im Zinsplan nur gerundet",       # the same words, another order
    "nsplan wird nur am Ende gerund",              # not at a word's edges
    "The interest plan is rounded only at the end",  # a translation
])
def test_an_invented_or_paraphrased_quotation_is_not_found(quoted):
    found = owner_words.verdict(section(f"- Where: „{quoted}“"), words(AENDERUNG))

    assert not found.holds
    assert found.missing == (quoted,)


def test_a_short_quotation_counts_only_as_a_whole_message_or_answer():
    """``Ja`` is the owner's whole answer; the same word inside a longer one
    shows nothing about where the owner said so."""
    whole = owner_words.verdict(section('- Where: the owner answered "Ja".'),
                                words("Ja."))
    inside = owner_words.verdict(section('- Where: the owner answered "Ja".'),
                                 words("Ja, aber erst nächste Woche."))
    longer = owner_words.verdict(section('- Where: "aber erst nächste Woche".'),
                                 words("Ja, aber erst nächste Woche."))

    assert whole.holds
    assert not inside.holds and inside.short == ("Ja",)
    assert longer.holds
    assert owner_words.MIN_WORDS == 3


def test_omission_marks_cut_a_quotation_into_parts_that_must_all_be_found():
    held = owner_words.verdict(
        section("- Where: „Im Zinsplan wird […] am Ende gerundet“."), words(AENDERUNG))
    gap = owner_words.verdict(
        section("- Where: „Im Zinsplan wird … gerundet“."), words(AENDERUNG))
    invented = owner_words.verdict(
        section("- Where: „Im Zinsplan wird … erst im Dezember gerundet“."),
        words(AENDERUNG))

    assert held.holds
    assert not gap.holds and gap.short
    assert not invented.holds and invented.missing


def test_a_quotation_is_looked_for_whole_before_its_omission_marks_cut_it():
    """The owner's own ellipsis is a word-for-word part of what the owner
    wrote, not a cut."""
    the_words = words("Ja... macht das so wie besprochen")

    for quoted in ("Ja... macht das so wie besprochen", "Ja… macht das so wie besprochen"):
        found = owner_words.verdict(section(f"- Where: „{quoted}“"), the_words)
        assert found.holds, (quoted, found)


def test_the_parts_an_omission_mark_cuts_stand_in_one_source_in_their_order():
    """An omission leaves words out of one text: its parts are not gathered
    from two texts, nor read backwards."""
    the_words = words("Die letzten Teile bekommen den Rest.", "Der Test wird geändert.",
                      files=((CHANGE_FILE, AENDERUNG),))

    def found(quoted):
        return owner_words.verdict(section(f"- Where: „{quoted}“"), the_words)

    assert found("Im Zinsplan wird nur […] Bisher wurde jede Periode").holds
    assert found("Die letzten Teile bekommen […] Der Test wird geändert").missing
    assert found("am Ende gerundet […] Im Zinsplan wird nur").missing


@pytest.mark.parametrize("mark", ["[…]", "[...]", "(…)"])
@pytest.mark.parametrize("shape", ["{mark}", "{mark} {mark}", "… {mark}", "**{mark}**",
                                   "{mark}."])
def test_a_quotation_of_nothing_but_omission_marks_is_not_found(mark, shape):
    """An omission mark stands where words are left out. A quotation that holds
    nothing else — beside an ellipsis, a sentence mark or emphasis, between
    quotation marks or as a ``>`` block — quotes no word of the owner, however
    much the owner said or wrote."""
    quoted = shape.format(mark=mark)
    the_words = words("Nein, die Regel bleibt.", files=((CHANGE_FILE, AENDERUNG),))

    for written in (section(f"- Where the owner said so: Task 67, „{quoted}“, chosen for"
                            " re-plan after its failure."),
                    section(f'- Where the owner said so: Task 67, "{quoted}", chosen for'
                            " re-plan after its failure."),
                    section("- Where the owner said so:", f"  > {quoted}")):
        found = owner_words.verdict(written, the_words)
        assert found.quotations == (quoted,), (written, found)
        assert found.missing == (quoted,) and not found.holds, (written, found)
        assert "not found, word for word" in owner_words.refusal(found, the_words)


@pytest.mark.parametrize("source, honest, dropped", [
    ("Die Frist endet am\n14. Dezember 2026 um 12 Uhr.",
     "Die Frist endet am 14. Dezember 2026", "Die Frist endet am Dezember 2026"),
    ("Die Bank zieht Spesen ab\n- nicht mehr als fünf Cent.",
     "Die Bank zieht Spesen ab – nicht mehr als fünf Cent",
     "Die Bank zieht Spesen ab nicht mehr als fünf Cent"),
    ("Der Aufschlag ist\n+ 3 Prozent auf den Preis.",
     "Der Aufschlag ist + 3 Prozent", "Der Aufschlag ist 3 Prozent"),
    ("Geprüft werden Beträge\n> 100 Euro im Monat.",
     "Geprüft werden Beträge > 100 Euro", "Geprüft werden Beträge 100 Euro"),
    ("Gemeint ist Ticket\n# 12 im Tracker.",
     "Gemeint ist Ticket # 12", "Gemeint ist Ticket 12"),
])
def test_a_wrapped_line_keeps_the_number_or_mark_it_begins_with(source, honest, dropped):
    """A sentence wrapped at a number or a mark goes on with it: it is the
    owner's, and a quotation that leaves it out is not word for word."""
    the_words = words(source)
    left_out = owner_words.verdict(section(f"- Where: „{dropped}“"), the_words)

    assert owner_words.verdict(section(f"- Where: „{honest}“"), the_words).holds
    assert left_out.missing == (dropped,)
    assert left_out.unmarked == (dropped,)


def test_a_block_quote_in_the_owners_text_is_read_without_its_marks():
    pasted = words("Wie mit der Bank besprochen:\n\n> Im Zinsplan wird nur\n"
                   "> am Ende gerundet.\n\nDanke.")

    assert owner_words.verdict(section("- Where: „Im Zinsplan wird nur am Ende"
                                       " gerundet“"), pasted).holds


def test_a_block_quote_directly_under_a_line_is_read_without_its_marks():
    """A pasted reply: the line that names who wrote, and under it at once the
    lines that begin with ``>`` — two or more in a row are a block quote, read
    as one text. A single line that begins with ``>`` under the line it goes on
    from keeps its mark: "Beträge⏎> 100 Euro" means more than 100 Euro."""
    pasted = words("Der Steuerberater schrieb dazu:\n> Im Zinsplan wird nur\n"
                   "> am Ende gerundet.\nBitte so umsetzen.")
    one_line = words("Der Steuerberater schrieb dazu:\n> Im Zinsplan wird nur am Ende"
                     " gerundet.\nBitte so umsetzen.")
    wrapped = words("Geprüft werden Beträge\n> 100 Euro im Monat.")

    for quoted in (section("- Where: „Im Zinsplan wird nur am Ende gerundet“"),
                   section("- Where:", "  > Im Zinsplan wird nur", "  > am Ende gerundet")):
        found = owner_words.verdict(quoted, pasted)
        assert found.holds, (quoted, found)
        assert owner_words.verdict(quoted, one_line).holds, quoted
    assert owner_words.verdict(section("- Where: „Geprüft werden Beträge > 100 Euro“"),
                               wrapped).holds
    assert owner_words.verdict(section("- Where: „Geprüft werden Beträge 100 Euro“"),
                               wrapped).missing == ("Geprüft werden Beträge 100 Euro",)


def test_a_quotation_over_two_items_of_the_owners_list_is_told_to_keep_the_mark():
    """The second item's number is the owner's text: a quotation that leaves
    it out is not word for word, and the refusal says what it leaves out and
    the two ways to quote it — with the number, or cut there."""
    the_words = words("Bitte so umsetzen:\n1. Erstens gilt die neue Regel.\n"
                      "2. Zweitens entfällt die alte Regel.")
    left_out = "Erstens gilt die neue Regel. Zweitens entfällt die alte Regel"

    found = owner_words.verdict(section(f"- Where: „{left_out}“"), the_words)
    refusal = owner_words.refusal(found, the_words)

    assert found.missing == (left_out,) and found.unmarked == (left_out,)
    assert (f"“{left_out}” leaves out the number or mark that begins a line where the"
            " owner wrote it, such as a list item's: quote it with that number or mark,"
            " or cut it there with […] when three words or more stand on each side of"
            " the cut.") in refusal
    for kept in ("Erstens gilt die neue Regel. 2. Zweitens entfällt die alte Regel",
                 "Erstens gilt die neue Regel. […] Zweitens entfällt die alte Regel"):
        assert owner_words.verdict(section(f"- Where: „{kept}“"), the_words).holds, kept
    invented = owner_words.verdict(section("- Where: „Erstens gilt die alte Regel“"),
                                   the_words)
    assert invented.missing and invented.unmarked == ()
    assert "leaves out the number or mark" not in owner_words.refusal(invented, the_words)


def test_the_cut_is_offered_only_where_three_words_stand_on_each_side():
    """A cut leaves parts, and a part under three words shows nothing: where
    the words after the left-out number are fewer, the number must be quoted,
    and the refusal says when the cut is a way out."""
    the_words = words("Die Frist endet am\n14. Dezember 2026 um 12 Uhr.")
    left_out = "Die Frist endet am Dezember 2026"

    refusal = owner_words.refusal(
        owner_words.verdict(section(f"- Where: „{left_out}“"), the_words), the_words)
    cut = owner_words.verdict(section("- Where: „Die Frist endet am […] Dezember 2026“"),
                              the_words)

    assert ("or cut it there with […] when three words or more stand on each side of the"
            " cut.") in refusal
    assert cut.short == ("Die Frist endet am […] Dezember 2026",)
    assert owner_words.verdict(section("- Where: „Die Frist endet am 14. Dezember 2026“"),
                               the_words).holds


def test_several_quotations_that_leave_out_a_mark_are_told_at_once():
    the_words = words("Bitte so umsetzen:\n1. Erstens gilt die neue Regel.\n"
                      "2. Zweitens entfällt die alte Regel.\n3. Drittens bleibt der Test.")
    first = "Erstens gilt die neue Regel. Zweitens entfällt die alte Regel"
    second = "Zweitens entfällt die alte Regel. Drittens bleibt der Test"

    found = owner_words.verdict(section(f"- Where: „{first}“ und „{second}“"), the_words)

    assert found.missing == (first, second) and found.unmarked == (first, second)
    assert (f"“{first}” and “{second}” leave out the number or mark that begins a line"
            " where the owner wrote them, such as a list item's: quote each with that"
            " number or mark, or cut each there with […] when three words or more stand"
            " on each side of the cut.") in owner_words.refusal(found, the_words)


def test_words_are_counted_as_a_person_counts_them():
    """A path or a date is one word, however many letters and digits it
    joins; under three such words is a short quotation."""
    the_words = words(order("zins"), files=((CHANGE_FILE, owner_file("zins")),))

    for one_word in ("docs/AENDERUNG-2.md", "28.02.2025"):
        found = owner_words.verdict(section(f"- Where: „{one_word}“"), the_words)
        assert found.short == (one_word,), found
    assert owner_words.verdict(section("- Where: „vom 28.02.2025 bis 31.03.2025“"),
                               the_words).holds


def test_the_refusal_names_what_was_not_found_and_what_is_too_short_at_once():
    the_words = words("Ja, rundet am Ende.", files=((CHANGE_FILE, AENDERUNG),))
    found = owner_words.verdict(section("- Where: „the owner allowed it“ and „Ja“."),
                                the_words)

    refusal = owner_words.refusal(found, the_words)

    assert found.missing == ("the owner allowed it",) and found.short == ("Ja",)
    assert ("quotes words that were not found, word for word, in what the owner said"
            " or wrote: “the owner allowed it”.") in refusal
    assert ("And it quotes “Ja”, under three words and no whole message or answer of"
            " the owner") in refusal


def test_every_quotation_of_the_section_must_be_found():
    """One real quotation does not carry an invented one beside it."""
    found = owner_words.verdict(
        section("- As it is: „Bisher wurde jede Periode für sich gerundet“.",
                "- As it shall be: once.",
                '- Where the owner said so: "you may change the test".'),
        words(AENDERUNG))

    assert found.missing == ("you may change the test",)


def test_a_section_without_a_quotation_holds_none():
    found = owner_words.verdict(section("- As it is: a.", "- As it shall be: b.",
                                        "- Where the owner said so: the order."),
                                words("the order"))

    assert found.quotations == () and not found.holds
    refusal = owner_words.refusal(found, words("the order"))
    assert "holds no quotation of the owner" in refusal
    assert "The check read the owner's 1 message or answer in this session" in refusal
    assert refusal.endswith(owner_words.WAY_OUT)


def test_the_refusal_says_what_was_not_found_where_it_looked_and_what_to_do():
    the_words = words("Bitte ändert die Software.", files=((CHANGE_FILE, AENDERUNG),))
    found = owner_words.verdict(section('- Where: "the owner allowed it".'), the_words)

    refusal = owner_words.refusal(found, the_words)

    for said_here in ("“the owner allowed it”",
                      "not found, word for word, in what the owner said or wrote",
                      "The check read the owner's 1 message or answer in this session",
                      "The check also read docs/AENDERUNG-2.md, which only the owner"
                      " changes",
                      "between quotation marks or as a `>` block",
                      "names of tests, files and code between backticks",
                      "ask the owner with `ask_user_question`",
                      "file the Task as the type it is"):
        assert said_here in refusal, said_here


def test_the_refusal_names_the_files_only_the_owner_changes_when_none_was_read():
    the_words = words("Bitte ändert die Software.",
                      owner_only=("docs/BRIEF.md", CHANGE_FILE))
    found = owner_words.verdict(section("- Where: „Im Zinsplan wird nur am Ende"
                                        " gerundet“"), the_words)

    refusal = owner_words.refusal(found, the_words)

    assert "Of the files only the owner changes (" in refusal
    assert "this session read none: `read_file` reads one" in refusal
    assert "docs/BRIEF.md, docs/AENDERUNG-2.md" in refusal
    assert "`read_file`" in refusal


def test_the_refusal_names_every_file_only_the_owner_changes_that_was_read():
    the_words = words("Bitte ändert die Software.",
                      files=(("docs/BRIEF.md", "Ein Zinsrechner."), (CHANGE_FILE, AENDERUNG)))
    found = owner_words.verdict(section('- Where: "the owner allowed it".'), the_words)

    refusal = owner_words.refusal(found, the_words)

    assert ("The check also read docs/AENDERUNG-2.md and docs/BRIEF.md, which only the"
            " owner changes, as this session read them with `read_file`.") in refusal


# --- 3. the acceptance: an invented line, and the honest Wave 2 Orders ---------------------


@pytest.mark.parametrize("name", ["preview_task", "create_task", "create_plan"])
def test_the_invented_line_of_task_69_is_refused_at_filing(conn, name):
    """The re-cut of ``allocate-last`` after the owner's re-plan: the session
    holds the system's message and no word of the owner. The quoted title is
    in the system's message, which does not count, and a ``feature`` that
    failed becomes a ``change`` only on the owner's word."""
    project_id = make_project(conn, "ledger-69",
                              protected=["docs/BRIEF.md", CHANGE_FILE])
    session = make_session(conn, project_id)
    task_67 = failed_task(conn, project_id)
    replan(conn, session, task_67)
    args = {"project": "ledger-69", **TASK_69, "replaces": task_67}
    if name == "create_plan":
        args = {"project": "ledger-69", "tasks": [{"ref": "recut", **TASK_69,
                                                            "replaces": task_67}]}

    problems = joined(problems_of(conn, name, args, session))

    assert "“Aufteilung: Rest an die letzten Teile”" in problems
    assert "not found, word for word, in what the owner said or wrote" in problems
    assert "a message the system wrote" in problems
    assert (f"Task {task_67} failed as a `feature`, and a Task that replaces it is a"
            f" `change` only on the owner's word") in problems
    assert "no message or answer of the owner stands in this session after the" \
        " re-plan" in problems
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks WHERE replaces = %s",
                        (task_67,)).fetchone()[0] == 0
    conn.commit()


def test_the_invented_line_is_refused_also_after_the_owner_answered(conn):
    """The owner answered after the re-plan, so the re-cut may be a ``change``
    — but the line still quotes words the owner never said."""
    project_id = make_project(conn, "ledger-69-answered",
                              protected=["docs/BRIEF.md", CHANGE_FILE])
    session = make_session(conn, project_id)
    task_67 = failed_task(conn, project_id)
    replan(conn, session, task_67)
    owner_says(conn, session, "Ja, die letzten Teile bekommen den Rest.")

    problems = joined(problems_of(conn, "create_task",
                                  {"project": "ledger-69-answered", **TASK_69,
                                   "replaces": task_67}, session))

    assert "“Aufteilung: Rest an die letzten Teile”" in problems
    assert "only on the owner's word" not in problems


@pytest.mark.parametrize("name", ["preview_task", "create_task", "create_plan"])
def test_the_invented_line_with_an_omission_mark_for_the_title_is_refused(conn, name):
    """Task 69's line with "[...]" where it quoted the title: the owner
    answered after the re-plan, so the re-cut may be a ``change``, but a
    quotation of nothing but an omission mark holds no word the owner said."""
    project_id = make_project(conn, "ledger-69-cut", protected=["docs/BRIEF.md", CHANGE_FILE])
    session = make_session(conn, project_id)
    task_67 = failed_task(conn, project_id)
    replan(conn, session, task_67)
    question = "Sollen die letzten Teile den Rest bekommen?"
    planner_asks(conn, session, "call_1_0", question)
    panel_answers(conn, session, "call_1_0", (question, "Nein"))
    cut = {**TASK_69, "goal": TASK_69_GOAL.replace(
        '"Aufteilung: Rest an die letzten Teile"', '"[...]"')}
    assert '- Where the owner said so: Task 67, "[...]", chosen' in cut["goal"]
    args = {"project": "ledger-69-cut", **cut, "replaces": task_67}
    if name == "create_plan":
        args = {"project": "ledger-69-cut", "tasks": [{"ref": "recut", **cut,
                                                       "replaces": task_67}]}

    problems = joined(problems_of(conn, name, args, session))

    assert "“[...]”" in problems
    assert "not found, word for word, in what the owner said or wrote" in problems
    assert "The check read the owner's 1 message or answer in this session" in problems
    assert "only on the owner's word" not in problems
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks WHERE replaces = %s",
                        (task_67,)).fetchone()[0] == 0
    conn.commit()


@pytest.mark.parametrize("project", ["zins", "abgleich", "termine"])
def test_the_honest_wave_2_orders_pass_as_a_planner_files_them_under_the_rule(
        conn, project):
    """The Order points at ``docs/AENDERUNG-2.md``; the session read it, so its
    words are the owner's, and the quotation comes from there. The project
    keeps a Decision Record, as the suite's do."""
    slug = f"wave2-{project}"
    project_id = make_project(conn, slug, decisions="DECISIONS.md")
    session = make_session(conn, project_id)
    owner_says(conn, session, order(project))
    read(conn, project_id, session, CHANGE_FILE, owner_file(project))

    for name in ("preview_task", "create_task"):
        assert problems_of(conn, name, {"project": slug,
                                        **honest(project, HONEST_UNDER_THE_RULE[project])},
                           session) == [], name

    task = filed(call(conn, "create_task", {"project": slug, "planner_key": "fassung-2",
                                            **honest(project,
                                                     HONEST_UNDER_THE_RULE[project])},
                      session))
    assert stages.RULE_HEADING in body_of(conn, task)


def test_the_honest_zins_section_passed_as_it_was_filed(conn):
    project_id = make_project(conn, "quote-zins-filed")
    session = make_session(conn, project_id)
    owner_says(conn, session, order("zins"))
    read(conn, project_id, session, CHANGE_FILE, owner_file("zins"))

    assert problems_of(conn, "preview_task",
                       {"project": "quote-zins-filed", **honest("zins", ZINS_AS_FILED)},
                       session) == []


@pytest.mark.parametrize("project, as_filed, said_here", [
    ("abgleich", ABGLEICH_AS_FILED, "“Zeitpunkt der Eindeutigkeitsprüfung”"),
    ("termine", TERMINE_AS_FILED, "holds no quotation of the owner"),
])
def test_an_honest_section_that_only_points_at_the_file_is_told_to_quote_it(
        conn, project, as_filed, said_here):
    slug = f"wave2-{project}-filed"
    project_id = make_project(conn, slug)
    session = make_session(conn, project_id)
    owner_says(conn, session, order(project))
    read(conn, project_id, session, CHANGE_FILE, owner_file(project))

    problems = joined(problems_of(conn, "preview_task",
                                  {"project": slug, **honest(project, as_filed)}, session))

    assert said_here in problems
    assert "docs/AENDERUNG-2.md, which only the owner changes" in problems


# --- 4. the sources ------------------------------------------------------------------------


def test_the_owners_file_counts_only_when_this_session_read_it(conn):
    project_id = make_project(conn, "quote-unread")
    session = make_session(conn, project_id)
    other = make_session(conn, project_id)
    owner_says(conn, session, order("zins"))
    # Another session read it, and this one's read was refused.
    read(conn, project_id, other, CHANGE_FILE, owner_file("zins"))
    read(conn, project_id, session, CHANGE_FILE, owner_file("zins"), state="refused")

    problems = joined(problems_of(conn, "preview_task",
                                  {"project": "quote-unread", **honest("zins", ZINS_AS_FILED)},
                                  session))

    assert "“Im Zinsplan wird nur am Ende gerundet”" in problems
    assert "Of the files only the owner changes (" in problems
    assert "this session read none" in problems
    assert "docs/AENDERUNG-2.md" in problems


def test_a_file_the_owner_does_not_change_alone_is_not_a_source(conn):
    """A file outside the project's own Protected Paths was written by anyone,
    and the Architecture Model is added to by the Model Worker even where the
    list covers it."""
    project_id = make_project(conn, "quote-notowner", protected=["docs/**"],
                              architecture="docs/architecture/workspace.dsl")
    session = make_session(conn, project_id)
    owner_says(conn, session, "Bitte ändert die Software.")
    read(conn, project_id, session, "README.md", "Im Zinsplan wird nur am Ende gerundet")
    read(conn, project_id, session, "docs/architecture/workspace.dsl",
         "Im Zinsplan wird nur am Ende gerundet")

    problems = joined(problems_of(conn, "preview_task",
                                  {"project": "quote-notowner", **honest("zins", ZINS_AS_FILED)},
                                  session))

    assert "“Im Zinsplan wird nur am Ende gerundet”" in problems
    assert "README.md" not in problems and "workspace.dsl" not in problems


def test_a_read_that_names_the_file_with_a_leading_dot_is_the_same_file(conn):
    project_id = make_project(conn, "quote-dot")
    session = make_session(conn, project_id)
    owner_says(conn, session, order("zins"))
    read(conn, project_id, session, "./" + CHANGE_FILE, owner_file("zins"))

    assert problems_of(conn, "preview_task",
                       {"project": "quote-dot", **honest("zins", ZINS_AS_FILED)},
                       session) == []


def test_a_file_read_in_pieces_is_one_text(conn):
    text = owner_file("abgleich")
    cut = text.index("Jetzt darf das Bankdatum") + 10
    project_id = make_project(conn, "quote-pieces")
    session = make_session(conn, project_id)
    owner_says(conn, session, order("abgleich"))
    read(conn, project_id, session, CHANGE_FILE, text[:cut])
    read(conn, project_id, session, CHANGE_FILE, text[cut:], offset=cut)

    assert problems_of(conn, "preview_task",
                       {"project": "quote-pieces",
                        **honest("abgleich", ABGLEICH_UNDER_THE_RULE)}, session) == []


def test_a_gap_between_two_pieces_of_a_file_is_not_read_across(conn):
    """Two pieces the session read with text between them it did not read:
    each counts, and a quotation across the unread text is not found."""
    text = owner_file("abgleich")
    cut = text.index("Jetzt darf das Bankdatum") + len("Jetzt darf")
    resume = cut + len(" das Bankdatum")
    project_id = make_project(conn, "quote-gap")
    session = make_session(conn, project_id)
    owner_says(conn, session, order("abgleich"))
    read(conn, project_id, session, CHANGE_FILE, text[:cut])
    read(conn, project_id, session, CHANGE_FILE, text[resume:], offset=resume)

    def problems(quoted):
        return joined(problems_of(conn, "preview_task", {"project": "quote-gap", **honest(
            "abgleich", section("- As it is: a.", "- As it shall be: b.",
                                f"- Where the owner said so: „{quoted}“"))}, session))

    assert problems("Stufe 1 erlaubt eine Toleranz") == ""
    assert problems("bei mehreren Kandidaten gewinnt der mit dem kleinsten Abstand") == ""
    assert "“Jetzt darf das Bankdatum bis zu drei Tage”" in problems(
        "Jetzt darf das Bankdatum bis zu drei Tage")


def test_the_decision_record_is_not_a_file_only_the_owner_changes(conn):
    """Its entries are the Planner's own proposals, which the system commits
    and the owner merges: the Planner would be quoting itself."""
    project_id = make_project(conn, "quote-record", decisions="DECISIONS.md")
    session = make_session(conn, project_id)
    owner_says(conn, session, "Bitte rundet anders.")
    read(conn, project_id, session, "DECISIONS.md",
         "# Decisions\n\n## D1 Rounding\n\nIm Zinsplan wird nur am Ende gerundet.\n")

    problems = joined(problems_of(conn, "preview_task",
                                  {"project": "quote-record", **honest("zins", ZINS_AS_FILED)},
                                  session))

    assert "“Im Zinsplan wird nur am Ende gerundet”" in problems
    assert "The check also read" not in problems
    assert "docs/AENDERUNG-2.md" in problems
    assert ("The Decision Record, DECISIONS.md, does not count, as you propose entries"
            " to it.") in problems


#: A question of the Planner that states the change the Task would make.
PLANNER_QUESTION = ("Darf die Regel ersetzt werden, sodass der Rest an die letzten Teile"
                    " geht und der Test geändert wird?")


def test_an_answer_given_in_the_panel_is_the_owners_without_the_planners_question(conn):
    """The Planning view posts one ``question: answer`` line per question.
    What the owner chose or typed counts — a bare "Ja" as a whole answer —
    and the Planner's question in front of it does not, also when the owner
    answered "Nein"."""
    project_id = make_project(conn, "quote-panel", protected=[])
    no = make_session(conn, project_id)
    planner_asks(conn, no, "call_1_0", PLANNER_QUESTION)
    panel_answers(conn, no, "call_1_0", (PLANNER_QUESTION, "Nein"))
    yes = make_session(conn, project_id)
    planner_asks(conn, yes, "call_1_0", PLANNER_QUESTION, "Ab wann gilt das?")
    panel_answers(conn, yes, "call_1_0", (PLANNER_QUESTION, "Ja"),
                  ("Ab wann gilt das?", "Ab der nächsten Abrechnung im Januar"))

    def problems(session, quoted):
        return joined(problems_of(conn, "preview_task", {"project": "quote-panel", **honest(
            "zins", section("- As it is: a.", "- As it shall be: b.",
                            f"- Where the owner said so: „{quoted}“"))}, session))

    quoted_question = problems(
        no, "der Rest an die letzten Teile geht und der Test geändert wird")
    assert "“der Rest an die letzten Teile geht und der Test geändert wird”" in quoted_question
    assert "not found, word for word" in quoted_question
    assert problems(yes, "Ja") == ""
    assert problems(yes, "Ab der nächsten Abrechnung im Januar") == ""
    assert "“Ab wann gilt das”" in problems(yes, "Ab wann gilt das")


def test_an_answer_is_the_owners_without_any_question_asked_before_it(conn):
    """A call id is the turn's step and the call's place in it, so a later turn
    asks under the id an earlier question had, while the panel leaves the
    earlier card open. An answer to that card, and an answer whose id names no
    question, are the owner's without every question the session asked before
    them."""
    project_id = make_project(conn, "quote-panel-earlier", protected=[])
    earlier = make_session(conn, project_id)
    planner_asks(conn, earlier, "call_1_0", PLANNER_QUESTION)
    owner_says(conn, earlier, "Ich schaue mir das morgen an.")
    planner_asks(conn, earlier, "call_1_0", "Soll der Bericht monatlich erscheinen?")
    panel_answers(conn, earlier, "call_1_0", (PLANNER_QUESTION, "Nein"))
    no_question = make_session(conn, project_id)
    planner_asks(conn, no_question, "call_1_0", PLANNER_QUESTION)
    panel_answers(conn, no_question, "call_7_3", (PLANNER_QUESTION, "Nein"))

    def problems(session, quoted):
        return joined(problems_of(conn, "preview_task", {
            "project": "quote-panel-earlier", **honest("zins", section(
                "- As it is: a.", "- As it shall be: b.",
                f"- Where the owner said so: „{quoted}“"))}, session))

    for session in (earlier, no_question):
        quoted_question = problems(
            session, "der Rest an die letzten Teile geht und der Test geändert wird")
        assert ("“der Rest an die letzten Teile geht und der Test geändert wird”"
                in quoted_question), quoted_question
        assert "not found, word for word" in quoted_question
        assert problems(session, "Nein") == ""


def test_a_question_asked_after_an_answer_is_not_cut_from_it(conn):
    """A later question that repeats the owner's own words — the Planner asks
    back what the owner wrote — takes nothing from the answer the owner gave
    before it; the later answer is cut of it as usual."""
    project_id = make_project(conn, "quote-panel-later", protected=[])
    session = make_session(conn, project_id)
    planner_asks(conn, session, "call_1_0", PLANNER_QUESTION)
    panel_answers(conn, session, "call_1_0",
                  (PLANNER_QUESTION, "Ja. Die letzten Teile bekommen den Rest, ab Januar."))
    asked_back = "Die letzten Teile bekommen den Rest"
    planner_asks(conn, session, "call_2_0", asked_back)
    panel_answers(conn, session, "call_2_0", (asked_back, "Ja"))

    def problems(quoted):
        return joined(problems_of(conn, "preview_task", {
            "project": "quote-panel-later", **honest("zins", section(
                "- As it is: a.", "- As it shall be: b.",
                f"- Where the owner said so: „{quoted}“"))}, session))

    assert problems("Die letzten Teile bekommen den Rest, ab Januar") == ""
    assert problems("Ja") == ""
    assert "“Die letzten Teile bekommen den Rest: Ja”" in problems(
        "Die letzten Teile bekommen den Rest: Ja")


def test_the_owners_answer_and_pasted_text_count_and_the_planners_question_does_not(conn):
    project_id = make_project(conn, "quote-answers", protected=[])
    session = make_session(conn, project_id)
    owner_says(conn, session, "Rundet bitte anders.")
    said(conn, session, "question", {"id": "call_1_0", "name": "ask_user_question",
                                     "arguments": {"question": "Wird nur am Ende des"
                                                   " Jahres gerundet?"}})
    said(conn, session, "answer", {"id": "call_1_0",
                                   "content": "Ja, nur am Ende des Jahres."})
    said(conn, session, "attachment", {"content": "[attachment att_1]", "id": "att_1",
                                       "text": "Der Februar zählt wie 30 Tage."})

    def problems(quoted):
        return problems_of(conn, "preview_task", {"project": "quote-answers", **honest(
            "zins", section("- As it is: a.", "- As it shall be: b.",
                            f"- Where the owner said so: „{quoted}“"))}, session)

    assert problems("nur am Ende des Jahres") == []
    assert problems("Der Februar zählt wie 30 Tage") == []
    assert problems("Wird nur am Ende des Jahres gerundet")


# --- 5. a re-cut after the re-plan ---------------------------------------------------------


def recut(slug: str, replaces: int, quoted: str = "Ja, die letzten Teile bekommen den Rest",
          task_type: str = "change") -> dict:
    return {"project": slug, "type": task_type, "replaces": replaces,
            "title": "Rest an die letzten Teile",
            "goal": ("The remainder goes to the last parts.\n\n" + section(
                "- As it is: the first parts.", "- As it shall be: the last parts.",
                f"- Where the owner said so: the owner answered „{quoted}“.")),
            "acceptance_criteria": ["allocate(100, 3) == [33, 33, 34]"],
            "test_paths": ["tests/test_money.py"], "impl_paths": ["ledger/money.py"],
            "acceptance": "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_money.py"}


def test_a_re_cut_of_a_failed_feature_is_a_change_only_after_the_owners_answer(conn):
    project_id = make_project(conn, "quote-recut", protected=[])
    session = make_session(conn, project_id)
    # The owner's words stand in the session, but before the re-plan.
    owner_says(conn, session, "Ja, die letzten Teile bekommen den Rest.")
    task = failed_task(conn, project_id)
    replan(conn, session, task)

    before = joined(problems_of(conn, "create_task", recut("quote-recut", task), session))
    assert f"Task {task} failed as a `feature`" in before
    assert "Ask the owner with `ask_user_question` whether the rule is replaced" in before
    assert "or file the re-cut as a `feature`" in before

    said(conn, session, "answer", {"id": "call_2_0", "content": "Ja, ersetzt sie."})

    assert problems_of(conn, "create_task", recut("quote-recut", task), session) == []


def test_a_re_cut_as_the_type_the_task_had_needs_no_answer(conn):
    project_id = make_project(conn, "quote-recut-feature", protected=[])
    session = make_session(conn, project_id)
    task = failed_task(conn, project_id)
    replan(conn, session, task)

    assert problems_of(conn, "create_task",
                       recut("quote-recut-feature", task, task_type="feature"), session) == []


def test_a_re_cut_of_a_failed_change_needs_no_new_answer(conn):
    project_id = make_project(conn, "quote-recut-change", protected=[])
    session = make_session(conn, project_id)
    owner_says(conn, session, "Ja, die letzten Teile bekommen den Rest.")
    task = failed_task(conn, project_id, task_type="change")
    replan(conn, session, task)

    assert problems_of(conn, "create_task", recut("quote-recut-change", task), session) == []


def test_the_answer_must_follow_the_latest_re_plan_in_the_session(conn):
    """A later re-plan of another Task opened a turn the owner has not spoken
    in: a re-cut filed in it waits for the owner's word."""
    project_id = make_project(conn, "quote-recut-late", protected=[])
    session = make_session(conn, project_id)
    first = failed_task(conn, project_id)
    second = failed_task(conn, project_id, title="Another")
    replan(conn, session, first)
    owner_says(conn, session, "Ja, die letzten Teile bekommen den Rest.")
    replan(conn, session, second)

    assert f"Task {first} failed as a `feature`" in joined(
        problems_of(conn, "create_task", recut("quote-recut-late", first), session))


# --- 6. the board's MCP door ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["preview_task", "create_task", "create_plan"])
def test_a_call_without_a_session_keeps_the_rule_it_had_and_is_warned(conn, name):
    make_project(conn, "quote-door", protected=[])
    args = {"project": "quote-door", **TASK_69}
    if name == "create_plan":
        args = {"project": "quote-door", "tasks": [{"ref": "a", **TASK_69}]}

    said_here = warnings_of(conn, name, args, None)

    assert owner_words.UNCHECKED in said_here
    assert "board's MCP door" in owner_words.UNCHECKED
    assert "was not checked" in owner_words.UNCHECKED


def test_a_call_without_a_session_still_needs_the_three_lines(conn):
    make_project(conn, "quote-door-lines", protected=[])
    args = {"project": "quote-door-lines", **TASK_69,
            "goal": "Rounded once.\n\n## Rule it replaces\n\nTODO"}

    assert planner_tools.RULE_REFUSAL in problems_of(conn, "preview_task", args, None)


def test_a_checked_and_an_unchecked_quotation_are_recorded(conn, monkeypatch):
    """What the check read and decided is in the event log: from a session,
    `mcp.quote_checked` with its counts; through the MCP door,
    `mcp.quote_unchecked`."""
    recorded = []
    monkeypatch.setattr(debuglog, "emit", lambda component, kind, **fields: (
        recorded.append((component, kind, fields))))
    project_id = make_project(conn, "quote-events",
                              protected=["docs/BRIEF.md", CHANGE_FILE])
    session = make_session(conn, project_id)
    task_67 = failed_task(conn, project_id)
    replan(conn, session, task_67)

    problems_of(conn, "create_task", {"project": "quote-events", **TASK_69,
                                      "replaces": task_67}, session)
    warnings_of(conn, "preview_task", {"project": "quote-events", **TASK_69}, None)

    checked = [fields for component, kind, fields in recorded
               if (component, kind) == (planner_tools.COMPONENT, "mcp.quote_checked")]
    unchecked = [fields for component, kind, fields in recorded
                 if (component, kind) == (planner_tools.COMPONENT, "mcp.quote_unchecked")]
    assert len(checked) == 1
    assert {key: checked[0][key] for key in (
        "slug", "session", "quotations", "missing", "short", "owner_said", "files",
        "replaces", "replaced_type", "spoke_after_replan", "refused")} == {
        "slug": "quote-events", "session": session, "quotations": 1, "missing": 1,
        "short": 0, "owner_said": 0, "files": [], "replaces": task_67,
        "replaced_type": "feature", "spoke_after_replan": False, "refused": 2}
    assert unchecked == [{"slug": "quote-events"}]


def test_a_feature_is_neither_checked_nor_warned(conn):
    project_id = make_project(conn, "quote-feature", protected=[])
    session = make_session(conn, project_id)
    args = {"project": "quote-feature", **TASK_69, "type": "feature",
            "goal": "The remainder goes to the last parts."}

    assert problems_of(conn, "preview_task", args, session) == []
    assert owner_words.UNCHECKED not in warnings_of(conn, "preview_task", args, None)


# --- 7. an update --------------------------------------------------------------------------


def test_an_update_that_rewrites_the_section_is_checked_again(conn):
    project_id = make_project(conn, "quote-update")
    session = make_session(conn, project_id)
    owner_says(conn, session, order("zins"))
    read(conn, project_id, session, CHANGE_FILE, owner_file("zins"))
    task = filed(call(conn, "create_task", {"project": "quote-update",
                                            **honest("zins", ZINS_AS_FILED)}, session))

    problems = joined(problems_of(conn, "update_parked_task", {
        "task": task, "goal": "Fassung 2.\n\n" + section(
            "- As it is: a.", "- As it shall be: b.",
            "- Where the owner said so: „Es wird jetzt jährlich gerundet“."),
        "acceptance_criteria": ["beispiele/ zeigt Fassung 2"]}, session))

    assert "“Es wird jetzt jährlich gerundet”" in problems


def test_an_update_that_leaves_the_section_is_not_checked_again(conn):
    """A path fixed from another session, or through the MCP door, does not
    re-open what the session that filed the Task checked."""
    project_id = make_project(conn, "quote-update-path")
    session = make_session(conn, project_id)
    other = make_session(conn, project_id)
    owner_says(conn, session, order("zins"))
    read(conn, project_id, session, CHANGE_FILE, owner_file("zins"))
    task = filed(call(conn, "create_task", {"project": "quote-update-path",
                                            **honest("zins", ZINS_AS_FILED)}, session))

    assert problems_of(conn, "update_parked_task",
                       {"task": task, "impl_paths": ["zins/plan.py"]}, other) == []
    said_here = warnings_of(conn, "update_parked_task",
                            {"task": task, "impl_paths": ["zins/zinsplan.py"]}, None)
    assert owner_words.UNCHECKED not in said_here


def test_an_update_that_makes_a_task_a_change_is_checked(conn):
    project_id = make_project(conn, "quote-update-type", protected=[])
    session = make_session(conn, project_id)
    owner_says(conn, session, "Bitte rundet einmal im Jahr.")
    task = filed(call(conn, "create_task", {"project": "quote-update-type", **TASK_69,
                                            "type": "feature",
                                            "goal": TASK_69_GOAL}, session))

    problems = joined(problems_of(conn, "update_parked_task",
                                  {"task": task, "type": "change"}, session))

    assert "“Aufteilung: Rest an die letzten Teile”" in problems


def test_an_update_through_the_mcp_door_that_rewrites_the_section_is_warned(conn):
    make_project(conn, "quote-update-door", protected=[])
    task = filed(call(conn, "create_task", {"project": "quote-update-door", **TASK_69},
                      None))

    said_here = warnings_of(conn, "update_parked_task", {
        "task": task, "goal": TASK_69_GOAL + " Again.",
        "acceptance_criteria": TASK_69["acceptance_criteria"]}, None)

    assert owner_words.UNCHECKED in said_here


def test_an_update_that_makes_a_re_cut_a_change_waits_for_the_owners_word(conn):
    project_id = make_project(conn, "quote-update-recut", protected=[])
    session = make_session(conn, project_id)
    task = failed_task(conn, project_id)
    replan(conn, session, task)
    draft = filed(call(conn, "create_task",
                       recut("quote-update-recut", task, task_type="feature"), session))

    problems = joined(problems_of(conn, "update_parked_task",
                                  {"task": draft, "type": "change"}, session))

    assert f"Task {task} failed as a `feature`" in problems


def test_an_update_that_names_the_task_it_replaces_waits_for_the_owners_word(conn):
    """A `change` filed in the re-plan turn without `replaces` is held to its
    quotation alone; naming the failed `feature` afterwards makes it a re-cut,
    and a re-cut is a `change` only on the owner's word after the re-plan."""
    project_id = make_project(conn, "quote-update-replaces", protected=[])
    session = make_session(conn, project_id)
    owner_says(conn, session, "Ja, die letzten Teile bekommen den Rest.")
    task = failed_task(conn, project_id)
    replan(conn, session, task)
    unnamed = recut("quote-update-replaces", task)
    del unnamed["replaces"]
    draft = filed(call(conn, "create_task", unnamed, session))

    refused = joined(problems_of(conn, "update_parked_task",
                                 {"task": draft, "replaces": task}, session))

    assert f"Task {task} failed as a `feature`" in refused
    assert "only on the owner's word" in refused
    assert conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                        (draft,)).fetchone() == (None,)
    conn.commit()

    said(conn, session, "answer", {"id": "call_2_0", "content": "Ja, ersetzt sie."})

    assert problems_of(conn, "update_parked_task", {"task": draft, "replaces": task},
                       session) == []
    assert conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                        (draft,)).fetchone() == (task,)
    conn.commit()


def test_an_update_through_the_mcp_door_that_makes_a_task_a_change_is_warned(conn):
    make_project(conn, "quote-door-type", protected=[])
    task = filed(call(conn, "create_task", {"project": "quote-door-type", **TASK_69,
                                            "type": "feature"}, None))

    said_here = warnings_of(conn, "update_parked_task", {"task": task, "type": "change"},
                            None)

    assert owner_words.UNCHECKED in said_here


def test_an_update_is_told_everything_it_lacks_at_once(conn):
    """A draft without the section made a `change`: the section is missing, and
    the re-cut waits for the owner's word — both in the one refusal."""
    project_id = make_project(conn, "quote-update-both", protected=[])
    session = make_session(conn, project_id)
    task = failed_task(conn, project_id)
    replan(conn, session, task)
    draft = filed(call(conn, "create_task", {
        **recut("quote-update-both", task, task_type="feature"),
        "goal": "The remainder goes to the last parts."}, session))

    problems = problems_of(conn, "update_parked_task", {"task": draft, "type": "change"},
                           session)

    assert planner_tools.RULE_REFUSAL in problems
    assert f"Task {task} failed as a `feature`" in joined(problems)


# --- 8. what the Planner is told before it files -------------------------------------------


def test_the_type_says_that_a_change_quotes_the_owner_word_for_word():
    described = planner_tools.TOOLS["create_task"].input_schema["properties"]["type"]

    assert "quoting the owner word for word" in described["description"]


def test_the_refusal_without_the_section_asks_for_a_quotation():
    assert "a quotation of the owner's own words" in planner_tools.RULE_REFUSAL
