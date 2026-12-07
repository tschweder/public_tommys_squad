"""agentctl/store/__init__.py — the persistence port.

This package holds the protocol the Scheduler's database work is written
against — and nothing else. ``agentctl/store/port.py`` is its one module: a
protocol, and ``PostgresRepository``, the production implementation, which
wraps ``agentctl.queue`` and adds no behaviour of its own.

The test double lives at ``tests/_memory_store.py``, is used only by tests, and
is imported by no module under ``agentctl/`` (``scripts/check_no_memory_store.py``
is what keeps that true). Production always uses PostgreSQL.
"""
