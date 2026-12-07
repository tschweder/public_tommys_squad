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


def parse(xml: bytes) -> JUnitSummary:
    """The summary of a JUnit report, or ValueError saying why it is refused."""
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

    cases = [element for element in root.iter() if _local(element.tag) == "testcase"]
    return JUnitSummary(
        tests=len(cases),
        failures=sum(1 for case in cases if _has_child(case, "failure")),
        errors=sum(1 for case in cases if _has_child(case, "error")),
        skipped=sum(1 for case in cases if _has_child(case, "skipped")),
    )
