"""tests/test_regression.py — the project's whole suite, before and after a Task.

The run of 2026-12-13 (``bench-results/compare-bmd-v2-2026-12-13``, REPORT.md
point 3): Task 110 ("malformed XML is NICHT_LESBAR, no reader rescues it")
removed the rescue Task 109 had built for an attribute whose prefix is not
bound, and so broke two tests of Task 109 in ``tests/test_waehrung.py``:

    FAILED tests/test_waehrung.py::test_k1_waehrung_in_jeder_fassung_mit_und_ohne_praefix[4p3]
    FAILED tests/test_waehrung.py::test_k1_documenttype_creditmemo_mit_und_ohne_praefix[4p3]
    2 failed, 1120 passed in 3.96s

Task 110 ran only its own ``tests/test_wohlgeformt.py``, was green, and
reached ``reviewing``; the Planner found the two failures a wave later with
an Acceptance Probe over the whole folder.

The seed below is that repository trimmed to what the case needs: the reader
as Task 109 left it (its rescue copied verbatim from bmd2 at ``a809219``,
``bmdbruecke/lesen/ebinterface.py``), the two example documents' root
elements, and the 4p3 tests of ``tests/test_waehrung.py`` with the helper
``_ebi`` as it was. Task 110 is replayed by scripted Workers: its test (an
``ebi:``-bound document whose ``eb:`` attributes are left unbound) and its
implementation (the rescue removed, ``fc2d1de``). Everything else — the
Sandboxes, the gates, the Evidence Package, ``verify`` — is the real thing.
One more test of the seed is red on the base commit already: it is not a
regression, whatever the Task does.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (carry, evidence, projects, queue, regression,  # noqa: E402
                      settings, verify)
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _stage_of,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    DEFAULT_BRANCH,
    FakeForgejo,
    OWNER,
    REPO_NAME,
    _attempts,
    _deps,
    _status,
    forge_root,
)

# --- the case: bmd2 after Task 109, and Task 110 ---------------------------------

CONVENTION = {
    "runner": "pytest", "test_dir": "tests",
    "command": "python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors"
               " --junitxml=$TOMSQUAD_JUNIT {selector}"}
#: Task 110's Acceptance Command, as the queue held it: the convention with
#: its selector.
ACCEPTANCE = CONVENTION["command"].replace("{selector}", "tests/test_wohlgeformt.py")

READER_109 = '''\
"""ebInterface reader, as Task 109 left it (bmd2 a809219, trimmed)."""
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

NAMENSRAEUME = {"http://www.ebinterface.at/schema/6p1/",
                "http://www.ebinterface.at/schema/5p0/",
                "http://www.ebinterface.at/schema/4p3/"}
BELEGART = {"Invoice": "ER", "CreditMemo": "EG"}


@dataclass
class Beleg:
    belegart: str
    waehrung: str


_START_TAG = re.compile(rb"<[A-Za-z_][^<>]*>")
_PRAEFIX_ATTRIBUT = re.compile(rb"""\\s([A-Za-z_][\\w.-]*):([A-Za-z_][\\w.-]*)\\s*=\\s*(?:"[^"]*"|'[^']*')""")
_GELESEN = (b"DocumentType", b"InvoiceCurrency")


def _ohne_ungebundene_attribute(daten: bytes) -> bytes:
    """Entfernt Attribute, deren Präfix nirgends gebunden ist (nicht wohlgeformt).

    Ein Attribut, das der Leser braucht (DocumentType, InvoiceCurrency), wird nie
    verworfen: dann bleibt die Datei nicht lesbar.
    """
    gebunden = set(re.findall(rb"xmlns:([A-Za-z_][\\w.-]*)\\s*=", daten)) | {b"xml", b"xmlns"}

    def attribute(tag):
        def ersatz(m):
            if m.group(1) in gebunden or m.group(2) in _GELESEN:
                return m.group(0)
            return b""

        return _PRAEFIX_ATTRIBUT.sub(ersatz, tag.group(0))

    return _START_TAG.sub(attribute, daten)


def _wurzel(daten):
    try:
        return ET.fromstring(daten)
    except ET.ParseError as fehler:
        if "unbound prefix" not in str(fehler):
            raise
        return ET.fromstring(_ohne_ungebundene_attribute(daten))


def lesen(daten):
    try:
        wurzel = _wurzel(bytes(daten))
    except ET.ParseError:
        return None
    ns = wurzel.tag[1:].partition("}")[0] if wurzel.tag.startswith("{") else ""
    if ns not in NAMENSRAEUME:
        return None

    def attribut(name):
        return wurzel.get(name) or wurzel.get("{%s}%s" % (ns, name))

    belegart = BELEGART.get(attribut("DocumentType"))
    waehrung = attribut("InvoiceCurrency")
    if belegart is None or not waehrung:
        return None
    return Beleg(belegart, waehrung)
'''

# Task 110's implementation: the rescue is gone, the document is parsed as it is.
READER_110 = (READER_109.split("_START_TAG")[0]
              + "def _wurzel(daten):\n    return ET.fromstring(daten)\n\n\n"
              + "def lesen(daten):" + READER_109.split("def lesen(daten):")[1])

GLANZWERK = """\
<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="http://www.ebinterface.at/schema/4p3/" xmlns:eb="http://www.ebinterface.at/schema/4p3/" eb:GeneratingSystem="Pruefer-Generator 1.0" eb:DocumentType="Invoice" eb:InvoiceCurrency="EUR" eb:Language="ger">
<InvoiceNumber>GW/26/0117</InvoiceNumber>
<Biller><Address><Name>Glanzwerk Reinigung KG</Name><Country eb:CountryCode="AT">Österreich</Country></Address></Biller>
</Invoice>
"""

PAPIERWELT = """\
<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="http://www.ebinterface.at/schema/6p1/" GeneratingSystem="Pruefer-Generator 1.0" DocumentType="Invoice" InvoiceCurrency="EUR" Language="ger">
<InvoiceNumber>PW-2026-0042</InvoiceNumber>
</Invoice>
"""

TEST_WAEHRUNG = '''\
"""Tests zur Währung (Aufgabe 109), gekürzt."""
from pathlib import Path

import pytest

from ebinterface import Beleg
from ebinterface import lesen as ebi_lesen

BELEGE = Path(__file__).resolve().parent.parent / "beispiele" / "belege"
NS = {
    "6p1": "http://www.ebinterface.at/schema/6p1/",
    "5p0": "http://www.ebinterface.at/schema/5p0/",
    "4p3": "http://www.ebinterface.at/schema/4p3/",
}


def _datei(name: str) -> bytes:
    return (BELEGE / name).read_bytes()


def _ersetze(text: str, alt: str, neu: str) -> str:
    assert alt in text, f"{alt!r} nicht im Beleg"
    return text.replace(alt, neu, 1)


def _ebi(ns: str, doctype="Invoice", waehrung="EUR", praefix=None) -> bytes:
    if ns == "4p3":
        text = _datei("02_glanzwerk.xml").decode("utf-8")
        text = _ersetze(text, 'eb:DocumentType="Invoice"', "@DOC@")
        text = _ersetze(text, 'eb:InvoiceCurrency="EUR"', "@CUR@")
        text = _ersetze(
            text,
            'xmlns:eb="http://www.ebinterface.at/schema/4p3/"',
            "@XMLNS@",
        )
    else:
        text = _datei("01_papierwelt.xml").decode("utf-8")
        text = _ersetze(text, 'DocumentType="Invoice"', "@DOC@")
        text = _ersetze(text, 'InvoiceCurrency="EUR"', "@CUR@")
        text = _ersetze(
            text,
            'xmlns="http://www.ebinterface.at/schema/6p1/"',
            f'xmlns="{NS[ns]}" @XMLNS@',
        )
    p = "" if praefix is None else praefix + ":"
    xmlns = f'xmlns:{praefix or "eb"}="{NS[ns]}"'
    text = text.replace("@XMLNS@", xmlns)
    text = text.replace("@DOC@", "" if doctype is None else f'{p}DocumentType="{doctype}"')
    text = text.replace("@CUR@", "" if waehrung is None else f'{p}InvoiceCurrency="{waehrung}"')
    return text.encode("utf-8")


def _ebi_lies(daten: bytes):
    try:
        return ebi_lesen(daten)
    except Exception as fehler:  # noqa: BLE001
        pytest.fail(f"ebInterface-Leser warf {type(fehler).__name__}: {fehler}")


def _ebi_beleg(daten: bytes) -> Beleg:
    beleg = _ebi_lies(daten)
    assert isinstance(beleg, Beleg), f"Beleg erwartet, erhalten: {beleg!r}"
    return beleg


def test_k1_glanzwerk_ergibt_eur_und_wird_gebucht():
    beleg = _ebi_beleg(_datei("02_glanzwerk.xml"))
    assert beleg.waehrung == "EUR"
    assert beleg.belegart == "ER"


@pytest.mark.parametrize("ns", ["6p1", "5p0", "4p3"])
def test_k1_waehrung_in_jeder_fassung_mit_und_ohne_praefix(ns):
    for praefix in (None, "eb", "ebi"):
        beleg = _ebi_beleg(_ebi(ns, praefix=praefix, waehrung="EUR"))
        assert (praefix, beleg.waehrung) == (praefix, "EUR")
        assert (praefix, beleg.belegart) == (praefix, "ER")


@pytest.mark.parametrize("ns", ["6p1", "5p0", "4p3"])
def test_k1_documenttype_creditmemo_mit_und_ohne_praefix(ns):
    for praefix in (None, "eb", "ebi"):
        beleg = _ebi_beleg(_ebi(ns, praefix=praefix, doctype="CreditMemo"))
        assert (praefix, beleg.belegart) == (praefix, "EG")
        assert (praefix, beleg.waehrung) == (praefix, "EUR")


@pytest.mark.parametrize("ns", ["6p1", "5p0", "4p3"])
def test_k1_unbekannter_documenttype_mit_und_ohne_praefix_ist_nicht_lesbar(ns):
    for praefix in (None, "eb"):
        assert (praefix, _ebi_lies(_ebi(ns, praefix=praefix, doctype="Rechnung"))) == (praefix, None)
'''

# Red on the base commit, and red after: never a regression.
TEST_OFFEN = ("def test_journal_kommt_mit_fassung_2_1():\n"
              "    assert False, 'noch nicht gebaut'\n")

SEED = {
    "ebinterface.py": READER_109,
    "beispiele/belege/01_papierwelt.xml": PAPIERWELT,
    "beispiele/belege/02_glanzwerk.xml": GLANZWERK,
    "tests/test_waehrung.py": TEST_WAEHRUNG,
    "tests/test_offen.py": TEST_OFFEN,
}

# Task 110's test: the prefix of the two attributes the reader reads is bound
# (`ebi`), the others' (`eb`) is not — Task 109's reader rescues it, and the
# Task says no reader may.
TEST_WOHLGEFORMT = '''\
"""Nicht wohlgeformtes XML ist NICHT_LESBAR, kein Leser rettet es (Aufgabe 110)."""
from pathlib import Path

import ebinterface

BELEGE = Path(__file__).resolve().parent.parent / "beispiele" / "belege"


def test_ungebundener_praefix_wird_nicht_gerettet():
    text = (BELEGE / "02_glanzwerk.xml").read_text("utf-8")
    text = text.replace("xmlns:eb=", "xmlns:ebi=", 1)
    text = text.replace("eb:DocumentType", "ebi:DocumentType", 1)
    text = text.replace("eb:InvoiceCurrency", "ebi:InvoiceCurrency", 1)
    assert ebinterface.lesen(text.encode("utf-8")) is None
'''

STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["ebinterface.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

#: The two tests the run of 2026-12-13 found broken, as JUnit names them.
BROKEN = [
    "tests.test_waehrung::test_k1_documenttype_creditmemo_mit_und_ohne_praefix[4p3]",
    "tests.test_waehrung::test_k1_waehrung_in_jeder_fassung_mit_und_ohne_praefix[4p3]",
]


def _seed(forge_root, tmp_path) -> None:
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    clone = tmp_path / "seed-109"
    subprocess.run(["git", "clone", str(remote), str(clone)],
                   capture_output=True, check=True)
    for name, content in SEED.items():
        target = clone / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "Task 109 merged", cwd=clone)
    _git("push", "origin", DEFAULT_BRANCH, cwd=clone)


def _write(path, content):
    return {"name": "write_file", "arguments": {"path": path, "content": content}}


#: Each Stage's Worker, one list of tool calls per turn. A file that exists is
#: read before it is overwritten, as the tools require.
SCRIPT = {
    "test": [[_write("tests/test_wohlgeformt.py", TEST_WOHLGEFORMT)]],
    "implementation": [[{"name": "read_file", "arguments": {"path": "ebinterface.py"}}],
                       [_write("ebinterface.py", READER_110)]],
    "report": [[_write(".tomsquad/note.md", "Malformed XML is refused.\n")]],
}


def _model(script):
    def respond(request):
        messages = request.get("messages") or []
        rounds = script.get(_stage_of(messages)) or []
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": rounds[done]}
    return FakeModel(respond)


def _run(conn, forge_root, tmp_path, monkeypatch, *, mode=None,
         convention=CONVENTION):
    _seed(forge_root, tmp_path)
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, acceptance)"
        " VALUES ('demo', %s, %s, %s, %s::jsonb) RETURNING id",
        (OWNER, REPO_NAME, DEFAULT_BRANCH,
         json.dumps(convention) if convention else None)).fetchone()[0]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'Malformed XML is NICHT_LESBAR',"
        " 'No reader rescues a document that is not well-formed.', %s,"
        " %s::jsonb, 0, 'planner')", (ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    overrides = {} if mode is None else {regression.SETTING: mode}
    resolved = settings.resolve({"retries.model": 1, **overrides})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    fake = _model(SCRIPT)
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()
    package = evidence.package_dir(project_id, task_id, claim.epoch)
    return SimpleNamespace(
        outcome=outcome, task=task_id, epoch=claim.epoch, forge=forge,
        package=package, manifest=evidence.read_manifest(package),
        remote=forge_root / OWNER / f"{REPO_NAME}.git",
        attempts=_attempts(conn, task_id, claim.epoch))


# --- the rule, without a Sandbox --------------------------------------------------


def _ends(**outcomes):
    return {name: {"outcome": end, "type": "", "message": "", "raised": ""}
            for name, end in outcomes.items()}


def test_a_test_that_passed_before_and_not_now_is_a_regression_and_nothing_else_is():
    base = _ends(kept="passed", broken="passed", errored="passed", gone="passed",
                 was_red="failure", still_red="failure", skipped="skipped")
    after = _ends(kept="passed", broken="failure", errored="error", was_red="passed",
                  still_red="failure", skipped="skipped", new="failure")

    assert regression.regressions(base, after) == ["broken", "errored", "gone"]
    assert regression.already_red(base) == ["still_red", "was_red"]
    assert regression.problems(["broken", "gone"], after) == [
        "broken passed on the base commit and ends in failure now",
        "gone passed on the base commit and is gone now"]


def test_the_suite_is_the_convention_without_its_selector_and_none_without_one():
    assert regression.suite_command(CONVENTION) == (
        "python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors"
        " --junitxml=$TOMSQUAD_JUNIT")
    assert regression.suite_command(None) is None
    assert regression.suite_command({"command": "make test"}) is None


def test_the_setting_is_advisory_unless_the_project_says_otherwise():
    entry = settings.entry_for(regression.SETTING)
    assert entry.default == "advisory"
    assert entry.choices == ("required", "advisory", "off")
    with pytest.raises(settings.SettingsError):
        settings.resolve({regression.SETTING: "blocking"})


# --- the case of 2026-12-13, as a real run ------------------------------------


@requires_docker
def test_advisory_reports_task_110s_regression_and_lets_it_through(
        conn, forge_root, tmp_path, image, monkeypatch, events):
    world = _run(conn, forge_root, tmp_path, monkeypatch)

    # Green, as in the run: its own Acceptance Command never ran test_waehrung.
    assert world.outcome == "reviewing", world.attempts
    held = world.manifest["tests"]["regression"]
    assert held["mode"] == "advisory"
    assert held["command"] == regression.suite_command(CONVENTION)
    assert held["regressions"] == BROKEN
    # The seed's red test is red on both sides and is not counted.
    assert held["already_red"] == 1
    assert held["before"] == {"tests": 11, "passed": 10, "failed": 1, "skipped": 0}
    assert held["after"] == {"tests": 12, "passed": 9, "failed": 3, "skipped": 0}
    files = world.package / evidence.FILES / "junit"
    assert (files / "regression-base.xml").is_file()

    body = world.forge.created[0]["body"]
    assert "Whole suite against the base commit — advisory" in body
    assert "**2 regressions** — passed on the base commit and not now:" in body
    for name in BROKEN:
        assert f"  - `{name}`" in body
    assert "- 1 already red on the base commit — not counted" in body

    (advised,) = [fields for _component, kind, fields in events
                  if kind == "scheduler.advisory" and fields["gate"] == "regression"]
    assert advised["passed"] is False
    assert advised["problems"][0] == (
        f"{BROKEN[0]} passed on the base commit and ends in failure now")

    # What the follow-merge reads: the regression is reported for this execution.
    assert regression.reported(conn, world.task) == BROKEN
    assert regression.reported(conn, world.task, world.epoch) == BROKEN

    # `verify` reads the same names from the stored reports and runs both again.
    points = verify.verify(world.package, repo=world.remote,
                           root=world.manifest["chain"]["root"])
    by_name = {point.name: point for point in points}
    assert by_name["regression"].verdict == verify.CONFIRMED, by_name["regression"]
    assert "2 regressions, advisory" in by_name["regression"].detail
    assert by_name["regression base run"].verdict == verify.CONFIRMED
    assert by_name["regression run"].verdict == verify.CONFIRMED
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.verdict, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


@requires_docker
def test_required_refuses_task_110_at_the_implementation_gate_with_the_names(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, monkeypatch, mode="required")

    assert world.outcome == "failed"
    implementation = [row for row in world.attempts if row["stage"] == "implementation"]
    assert implementation and all(row["outcome"] != "pass" for row in implementation)
    assert all(row["reason"].startswith("regression: ") for row in implementation), [
        row["reason"] for row in implementation]
    reason = _status(conn, world.task)["failure_reason"]
    assert reason.startswith("regression: ")
    for name in BROKEN:
        assert name in reason
    body = world.forge.created[0]["body"]
    assert BROKEN[0] in body
    # A refused Task reports no regression to merge past: there is nothing to merge.
    assert regression.reported(conn, world.task) == []
    # The package says what refused it, and `verify` reads it the same way.
    assert world.manifest["tests"]["regression"]["regressions"] == BROKEN
    points = verify.verify(world.package, repo=world.remote,
                           root=world.manifest["chain"]["root"])
    regression_point = next(point for point in points if point.name == "regression")
    assert regression_point.verdict == verify.CONFIRMED


@requires_docker
def test_off_runs_task_110_as_before(conn, forge_root, tmp_path, image, monkeypatch,
                                     events):
    world = _run(conn, forge_root, tmp_path, monkeypatch, mode="off")

    assert world.outcome == "reviewing", world.attempts
    assert world.manifest["tests"]["regression"] is None
    assert not list((world.package / evidence.FILES / "junit").glob("regression*"))
    assert "Whole suite" not in world.forge.created[0]["body"]
    assert regression.reported(conn, world.task) == []
    assert not [fields for _component, kind, fields in events
                if kind == "scheduler.advisory" and fields["gate"] == "regression"]


@requires_docker
def test_a_project_without_a_convention_has_no_suite_and_says_so(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, monkeypatch, mode="required",
                 convention=None)

    assert world.outcome == "reviewing"
    assert world.manifest["tests"]["regression"]["problem"] == regression.NO_CONVENTION
    assert f"- not run: {regression.NO_CONVENTION}" in world.forge.created[0]["body"]
    assert regression.reported(conn, world.task) == []
