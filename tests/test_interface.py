"""tests/test_interface.py — the public interface of a Python file, read with ``ast``.

A refactor may move anything except what other code can see. ``interface``
reads a file's public names — what ``__all__`` lists, or every top-level name
without a leading underscore — with the part of each that a caller depends on:
a function's parameters (names, order, kind, which have a default and what it
is), whether it is async, a class's bases and its public methods. It executes
nothing, so the same reading is made again from git by ``verify``.

Deliberately not part of it: annotations, docstrings, bodies and private names.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import interface  # noqa: E402

BEFORE = '''
"""Prices."""
import os
from decimal import Decimal

RATE = 0.19
_cache = {}


def net(gross, rate=RATE, *, rounding="half-up"):
    return gross / (1 + rate)


async def fetch(url):
    return url


def _helper(x):
    return x


class Cart(dict):
    limit = 10

    def __init__(self, owner):
        self.owner = owner

    def total(self, *items, **options):
        return sum(items)

    @property
    def empty(self):
        return not self

    def _private(self):
        return 1
'''


def test_it_names_the_public_things_and_what_a_caller_sees():
    described = interface.describe(BEFORE)
    assert described == {
        "RATE": "name",
        "net": "def net(gross, rate=RATE, *, rounding='half-up')",
        "fetch": "async def fetch(url)",
        "Cart": "class Cart(dict)",
        "Cart.limit": "name",
        "Cart.__init__": "def __init__(self, owner)",
        "Cart.total": "def total(self, *items, **options)",
        "Cart.empty": "@property def empty(self)",
    }


def test_all_decides_when_it_is_there():
    source = "__all__ = ['a', 'Decimal']\nfrom decimal import Decimal\n" \
             "def a(): pass\ndef b(): pass\n"
    assert set(interface.describe(source)) == {"a", "Decimal"}


def test_a_body_an_annotation_and_a_private_name_are_not_the_interface():
    after = BEFORE.replace("return gross / (1 + rate)",
                           "factor = 1 + rate\n    return gross / factor") \
                  .replace("def net(gross, rate=RATE,", "def net(gross: float, rate=RATE,") \
                  .replace("def _helper(x):", "def _helper(x, y=1):")
    assert interface.compare({"shop/pricing.py": BEFORE},
                             {"shop/pricing.py": after}) == {
        "removed": [], "changed": [], "added": [], "unread": []}


def test_a_renamed_parameter_a_changed_default_and_a_removed_method_are_named():
    after = BEFORE.replace("def net(gross, rate=RATE,", "def net(amount, rate=RATE,") \
                  .replace('rounding="half-up"', 'rounding="down"') \
                  .replace("    def total(self, *items, **options):\n"
                           "        return sum(items)\n", "") \
                  .replace("def _helper(x):", "def helper(x):")
    found = interface.compare({"shop/pricing.py": BEFORE}, {"shop/pricing.py": after})
    assert found["removed"] == ["shop/pricing.py::Cart.total"]
    assert found["added"] == ["shop/pricing.py::helper"]
    assert found["changed"] == [
        "shop/pricing.py::net: def net(gross, rate=RATE, *, rounding='half-up')"
        " → def net(amount, rate=RATE, *, rounding='down')"]


def test_a_file_that_is_gone_took_its_names_with_it_and_a_new_one_adds_its_own():
    found = interface.compare({"a.py": "def f(): pass\n", "b.py": None},
                              {"a.py": None, "b.py": "def f(): pass\n"})
    assert found["removed"] == ["a.py::f"]
    assert found["added"] == ["b.py::f"]


def test_a_file_that_does_not_parse_is_said_not_guessed():
    found = interface.compare({"a.py": "def f(): pass\n"}, {"a.py": "def f(:\n"})
    assert found["unread"] == ["a.py"]
    assert interface.problems(found) == [
        "a.py cannot be read as Python — its interface cannot be compared"]


def test_only_what_was_there_before_is_a_problem():
    found = {"removed": ["a.py::f"], "changed": ["a.py::g: def g() → def g(x)"],
             "added": ["a.py::h"], "unread": []}
    assert interface.problems(found) == [
        "the public name a.py::f is gone",
        "the public interface changed: a.py::g: def g() → def g(x)"]


def test_a_command_s_listing_is_compared_line_by_line():
    found = interface.compare_listings("pkg.Func(int)\npkg.Old()\n",
                                       "pkg.Func(int)\npkg.New()\n")
    assert found == {"removed": ["pkg.Old()"], "changed": [],
                     "added": ["pkg.New()"], "unread": []}
