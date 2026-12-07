"""The fixture's own entry point: one class, one function, one import."""

import lib.helpers


class Service:
    """A class declaration, so the fixture names a kind besides a function."""

    def run(self):
        return lib.helpers.helper()


def stop():
    """A second top-level function, which nothing in the tree calls."""
