"""agentctl/junit.py — reading a JUnit report.

Red and green are read from the report the Acceptance Command wrote, never from
an exit code and never from what a model says about its own work.
The report is a file a Worker's toolchain produced, so this parser refuses what
it cannot trust: a document past a fixed size, a `DOCTYPE` or `ENTITY`
declaration that would make the parser fetch or expand something, malformed
XML, and a root that is not a test suite.

Counts come from `<testcase>` elements at any depth, never from a suite's own
`tests=`, `failures=` and `errors=` attributes: a report that lies in its
attributes changes no verdict.
"""

# debug: exempt — pure parsing

from __future__ import annotations

from dataclasses import dataclass
from xml.etree import ElementTree

MAX_BYTES = 5_000_000
_ROOTS = ("testsuites", "testsuite")
_REFUSED = (b"<!DOCTYPE", b"<!ENTITY")


@dataclass(frozen=True)
class JUnitSummary:
    """What the report says: tests, and how they ended."""

    tests: int
    failures: int
    errors: int
    skipped: int


def _local(tag) -> str:
    """A tag's name without its namespace, when it has one."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _has_child(case, name: str) -> bool:
    return any(_local(child.tag) == name for child in case)


def _testcases(xml: bytes) -> list:
    """Every ``<testcase>`` of a report this parser accepts, at any depth."""
    if len(xml) > MAX_BYTES:
        raise ValueError(f"the report is larger than {MAX_BYTES} bytes")
    upper = xml.upper()
    for marker in _REFUSED:
        if marker in upper:
            raise ValueError(f"the report declares {marker.decode()}, which is refused")
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as error:
        raise ValueError(f"the report is not well-formed XML: {error}") from error
    if _local(root.tag) not in _ROOTS:
        raise ValueError(
            f"the report's root is <{_local(root.tag)}>, not a test suite")

    return [element for element in root.iter() if _local(element.tag) == "testcase"]


def parse(xml: bytes) -> JUnitSummary:
    """The summary of a JUnit report, or ValueError saying why it is refused."""
    cases = _testcases(xml)
    return JUnitSummary(
        tests=len(cases),
        failures=sum(1 for case in cases if _has_child(case, "failure")),
        errors=sum(1 for case in cases if _has_child(case, "error")),
        skipped=sum(1 for case in cases if _has_child(case, "skipped")),
    )


#: How one test ended, in the order a case with several children is read: a
#: failure outranks an error, and either outranks a skip.
_ENDS = ("failure", "error", "skipped")


def cases(xml: bytes) -> dict:
    """``{test: how it ended}`` — ``passed``, ``failure``, ``error`` or ``skipped``.

    A test is named ``classname::name``, as the report names it. Two cases that
    share a name stay two entries (``#2``, ``#3`` …, in the report's order), so
    the count is the one ``parse`` gives. Refuses what ``parse`` refuses.
    """
    ends: dict[str, str] = {}
    for case in _testcases(xml):
        name = f"{case.get('classname') or ''}::{case.get('name') or ''}"
        key, number = name, 1
        while key in ends:
            number += 1
            key = f"{name}#{number}"
        ends[key] = next((end for end in _ENDS if _has_child(case, end)), "passed")
    return ends


#: How much of a failure's own words ``details`` keeps.
MESSAGE_LIMIT = 500


def details(xml: bytes) -> dict:
    """``cases`` with what each failure said: ``{test: {outcome, type, message,
    raised}}``.

    ``type`` and ``message`` are the attributes of the test's ``<failure>`` or
    ``<error>`` — the exception a runner names there — or, when it wrote no
    message, the first line of the element's text. ``raised`` is the exception
    the element's text ends in (:func:`raised`), ``""`` when it names none: a
    collection error's message is only "collection failure". They are the code
    under judgment's words, cut to :data:`MESSAGE_LIMIT` and never trusted for
    a count: what they decide is only whether a red test failed *at an
    assertion*, and ``raised`` decides nothing — it is what a refusal quotes.
    """
    found: dict[str, dict] = {}
    for case in _testcases(xml):
        name = f"{case.get('classname') or ''}::{case.get('name') or ''}"
        key, number = name, 1
        while key in found:
            number += 1
            key = f"{name}#{number}"
        end = next((end for end in _ENDS if _has_child(case, end)), "passed")
        kind = message = said = ""
        if end in ("failure", "error"):
            child = next(child for child in case if _local(child.tag) == end)
            kind = child.get("type") or ""
            message = child.get("message") or ""
            if not message:
                message = next(iter((child.text or "").strip().splitlines()), "")
            said = raised(child.text or "")
        found[key] = {"outcome": end, "type": kind[:MESSAGE_LIMIT],
                      "message": message[:MESSAGE_LIMIT], "raised": said[:MESSAGE_LIMIT]}
    return found


def raised(text: str) -> str:
    """The exception a failure's text ends in, as pytest writes it: the first
    line of the text's last ``E`` block — ``AttributeError: __file__`` — or
    ``""`` when the text has none."""
    block: list = []
    last: list = []
    for line in text.splitlines():
        if line == "E" or line.startswith("E "):
            block.append(line[1:].strip())
        elif block:
            last, block = block, []
    lines = [line for line in (block or last) if line]
    return lines[0] if lines else ""
