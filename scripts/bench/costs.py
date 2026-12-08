"""costs.py — what a run cost, from the events the agent loop emitted.

Every model request ends in one `model.response` event that carries the model
that answered and the tokens of that one request. That is the finest record
there is — an attempt's own columns are sums, and a sum cannot say which
requests crossed a price's threshold — so the benchmark prices the events:
tokens × `config/prices.yaml`, per request, in exact `Decimal`.

A model the price list does not name is never guessed at: its tokens are
counted, its cost is not, and the report names it.
"""
from __future__ import annotations

from decimal import Decimal

from agentctl import cost

#: One row per request: the Task, the Stage type its attempt belonged to, the
#: model, and the request's tokens.
EVENTS = (
    "SELECT e.task_id, COALESCE(s.type, 'other'), e.payload->>'model',"
    " (e.payload->>'tokens_in')::bigint, (e.payload->>'tokens_out')::bigint,"
    " COALESCE((e.payload->>'tokens_cache_read')::bigint, 0),"
    " COALESCE((e.payload->>'tokens_cache_write')::bigint, 0)"
    " FROM events e"
    " LEFT JOIN attempts a ON a.id = e.attempt_id"
    " LEFT JOIN task_stages s ON s.id = a.stage_id"
    " WHERE e.kind = 'model.response' AND e.payload ? 'tokens_in'"
    " AND e.task_id = ANY(%s) ORDER BY e.id")

ZERO = Decimal(0)


def request_cost(model, tokens_in: int, tokens_out: int, prices,
                 cache_read: int = 0, cache_write: int = 0) -> Decimal | None:
    """One request's cost, or ``None`` for a model with no price.

    A request whose prompt is over the price's threshold is priced by the
    second tier as a whole — the threshold is a property of the request. The
    part of the prompt read from or written to the provider's cache is priced
    by the model's cache prices; a model that cached and has none is unpriced.
    """
    price = prices.get(model)
    if price is None:
        return None
    above = (price.above_prompt_tokens is not None
             and tokens_in > price.above_prompt_tokens)
    return cost._cost_of(
        tokens_in, tokens_out, price,
        tokens_in if above else 0, tokens_out if above else 0,
        (cache_read, cache_write,
         cache_read if above else 0, cache_write if above else 0))


def priced(rows, prices) -> dict:
    """The rows of :data:`EVENTS`, summed per Task, Stage type and model."""
    tasks: dict = {}
    unpriced: set = set()
    for task_id, stage, model, tokens_in, tokens_out, *cached in rows:
        tokens_in, tokens_out = int(tokens_in or 0), int(tokens_out or 0)
        cache_read, cache_write = (int(value or 0) for value in (*cached, 0, 0)[:2])
        entry = tasks.setdefault(task_id, {
            "usd": ZERO, "tokens_in": 0, "tokens_out": 0, "requests": 0,
            "cache_read": 0, "cache_write": 0, "by_stage": {}, "by_model": {}})
        entry["tokens_in"] += tokens_in
        entry["tokens_out"] += tokens_out
        entry["cache_read"] += cache_read
        entry["cache_write"] += cache_write
        entry["requests"] += 1
        amount = request_cost(model, tokens_in, tokens_out, prices,
                              cache_read, cache_write)
        if amount is None:
            unpriced.add(str(model))
            amount = ZERO
        entry["usd"] += amount
        entry["by_stage"][stage] = entry["by_stage"].get(stage, ZERO) + amount
        entry["by_model"][str(model)] = entry["by_model"].get(str(model), ZERO) + amount
    return {"tasks": tasks, "unpriced": sorted(unpriced),
            "usd": sum((entry["usd"] for entry in tasks.values()), ZERO)}


def spent(conn, task_ids, prices) -> dict:
    """What the Tasks ``task_ids`` have cost so far."""
    if not task_ids:
        return priced([], prices)
    rows = conn.execute(EVENTS, (list(task_ids),)).fetchall()
    conn.commit()
    return priced(rows, prices)
