"""agentctl/cost.py — what the recorded tokens cost.

"What did this week cost?" is answered by multiplying the tokens an attempt
recorded — the ``attempts`` columns the Scheduler writes as the work happens
— by the per-model price the deployment put in
``config/prices.yaml``. Nothing here reads an event, a log, a blob
or a model's text, and nothing here meters the Planner: its traffic is the
Planner's own session rows.

Each model is priced by its own price. An attempt's requests can be served by
more than one model, so the attempt's ``model_usage`` — ``{model id:
{"tokens_in", "tokens_out"}}``, or the bare pair an older row holds — is what a
price is applied to, model by model. That record names the model that really
served, so a project whose settings put a role on another model than its
profile names is priced by the model it used. A price may have a second tier
for requests whose prompt is over a threshold; the loop counts those requests'
tokens apart (``tokens_in_above``, ``tokens_out_above``) and only they are
priced by it. An
attempt whose ``model_usage`` is empty or absent is the one model its
``model_id`` recorded, with the row's own totals: every row written without
``model_usage`` is priced exactly as it was.

Two rules are absolute:

- **Never guess a price.** A model the file does not price has no price at all:
  ``attempt_cost`` answers ``None``, ``task_cost`` counts its tokens as
  *unpriced* and adds no currency to the totals. A model with no price never
  becomes ``0`` and never borrows a default.
- **Money is ``Decimal`` throughout.** A YAML number is read once, through its
  own shortest decimal text (``Decimal(str(value))``), and every product and
  sum after that is exact ``Decimal`` arithmetic — no binary float ever reaches
  the totals. Currencies are never converted or added together, so an attempt
  whose priced models are in two currencies has no single ``attempt_cost``.

The rows these functions take are mappings with ``model_id``, ``tokens_in``,
``tokens_out`` and ``model_usage``; ``period_cost`` reads them
from the queue itself.
"""

# debug: exempt — pure arithmetic

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

# The panel and the builder run from the repository root (``/srv`` in the
# application image), where the deployment mounts ``./config`` read-only.
# A relative default resolves there.
DEFAULT_PRICES_PATH = "config/prices.yaml"

TOKENS_PER_MILLION = Decimal(1_000_000)

# Every attempt finished since the period started, and the columns a price is
# applied to — the model the attempt started on, its totals, and the
# tokens each model that served it spent. ``finished_at IS NULL`` is an attempt
# that has not ended, so it is not part of any period yet.
_PERIOD = """
SELECT a.model_id, a.tokens_in, a.tokens_out, a.model_usage
FROM attempts a
WHERE a.finished_at IS NOT NULL AND a.finished_at >= %s
"""


@dataclass(frozen=True)
class Price:
    """One model's price: what a million tokens cost in and out, and in what
    currency. Both amounts are exact ``Decimal`` values."""
    input_per_million: Decimal
    output_per_million: Decimal
    currency: str
    # The second tier, or three ``None``s: a request whose prompt is over
    # ``above_prompt_tokens`` is priced by the two ``_above`` amounts.
    above_prompt_tokens: int | None = None
    input_per_million_above: Decimal | None = None
    output_per_million_above: Decimal | None = None
    # What a million prompt tokens cost when they are read from, and written
    # to, the provider's prompt cache — both or neither. Over the threshold
    # they scale as the input price does.
    cache_read_per_million: Decimal | None = None
    cache_write_per_million: Decimal | None = None


# The same attempts, each with the Task and the project it belongs to, in the
# order the breakdown lists them: project by slug, then Task, then attempt.
_PERIOD_BY_TASK = """
SELECT p.slug, t.id, t.title, a.model_id, a.tokens_in, a.tokens_out, a.model_usage,
       s.type
FROM attempts a
JOIN tasks t ON t.id = a.task_id
JOIN projects p ON p.id = t.project_id
LEFT JOIN task_stages s ON s.id = a.stage_id
WHERE a.finished_at IS NOT NULL AND a.finished_at >= %s
ORDER BY p.slug, t.id, s.ordinal NULLS LAST, a.id
"""


def _amount(value, field, model_id, path) -> Decimal:
    """One price field as a ``Decimal``, or a ``ValueError`` naming it.

    A YAML integer or float is converted through its shortest decimal text, so
    the price the file wrote is the price that is used; a string is read as
    written. Anything that is not a finite, non-negative number is malformed.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(
            f"{path}: model {model_id!r}: {field} is missing or not a number:"
            f" {value!r}")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, (float, str)):
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            raise ValueError(
                f"{path}: model {model_id!r}: {field} is not a number:"
                f" {value!r}") from None
    else:
        raise ValueError(
            f"{path}: model {model_id!r}: {field} is not a number: {value!r}")
    if not amount.is_finite() or amount < 0:
        raise ValueError(
            f"{path}: model {model_id!r}: {field} must be a finite,"
            f" non-negative number: {value!r}")
    return amount


def load_prices(path=DEFAULT_PRICES_PATH) -> dict[str, Price]:
    """The deployment's prices, ``{model_id: Price}``.

    An empty ``models`` map — what the repository ships — means no prices, which is not
    an error: it is a deployment that has not priced its models. A malformed
    entry raises ``ValueError`` naming the model and the field, because a price
    that cannot be read must never quietly become a guess.
    """
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ValueError(f"{path}: is not valid YAML: {error}") from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping with a 'models' key")

    models = raw.get("models", {})
    if models is None:
        models = {}
    if not isinstance(models, dict):
        raise ValueError(
            f"{path}: models must be a mapping of model id to price:"
            f" {models!r}")

    prices: dict[str, Price] = {}
    for model_id, entry in models.items():
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(f"{path}: a model id must be a non-empty string:"
                             f" {model_id!r}")
        if not isinstance(entry, dict):
            raise ValueError(
                f"{path}: model {model_id!r}: expected a mapping of price"
                f" fields: {entry!r}")
        currency = entry.get("currency")
        if not isinstance(currency, str) or not currency.strip():
            raise ValueError(
                f"{path}: model {model_id!r}: currency is missing or empty:"
                f" {currency!r}")
        prices[model_id] = Price(
            input_per_million=_amount(entry.get("input_per_million"),
                                      "input_per_million", model_id, path),
            output_per_million=_amount(entry.get("output_per_million"),
                                       "output_per_million", model_id, path),
            currency=currency.strip(),
            **_second_tier(entry, model_id, path),
            **_cache_prices(entry, model_id, path),
        )
    return prices


_CACHE_FIELDS = ("cache_read_per_million", "cache_write_per_million")


def _cache_prices(entry, model_id, path) -> dict:
    """The entry's two cache prices, both or none.

    One without the other would leave half of a cached prompt with no price,
    and that must never quietly become the input price.
    """
    given = [field for field in _CACHE_FIELDS if field in entry]
    if not given:
        return {}
    if len(given) != len(_CACHE_FIELDS):
        missing = ", ".join(sorted(set(_CACHE_FIELDS) - set(given)))
        raise ValueError(
            f"{path}: model {model_id!r}: a cache price needs {missing} too")
    return {field: _amount(entry[field], field, model_id, path)
            for field in _CACHE_FIELDS}


_TIER_FIELDS = ("above_prompt_tokens", "input_per_million_above",
                "output_per_million_above")


def _second_tier(entry, model_id, path) -> dict:
    """The entry's second tier, all three fields of it or none.

    Half a tier is malformed: a threshold with one price missing would leave a
    request with no price at all, and that must never quietly become the first
    tier's.
    """
    given = [field for field in _TIER_FIELDS if field in entry]
    if not given:
        return {}
    if len(given) != len(_TIER_FIELDS):
        missing = ", ".join(sorted(set(_TIER_FIELDS) - set(given)))
        raise ValueError(
            f"{path}: model {model_id!r}: a second tier needs {missing} too")
    threshold = entry["above_prompt_tokens"]
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
        raise ValueError(
            f"{path}: model {model_id!r}: above_prompt_tokens must be a"
            f" positive whole number: {threshold!r}")
    return {"above_prompt_tokens": threshold,
            "input_per_million_above": _amount(
                entry["input_per_million_above"], "input_per_million_above",
                model_id, path),
            "output_per_million_above": _amount(
                entry["output_per_million_above"], "output_per_million_above",
                model_id, path)}


def tiers(prices) -> dict:
    """``{model: prompt tokens}`` for the models whose price has a second tier.

    What the agent loop counts by: it is the only place that sees one request's
    prompt size, so it is told where each model's price changes.
    """
    return {model: price.above_prompt_tokens for model, price in prices.items()
            if price.above_prompt_tokens is not None}


def _model_id(attempt) -> str | None:
    """The model an attempt's own row recorded, or None."""
    return attempt.get("model_id")


def _count(value) -> int:
    """A token column as an integer; a column that is NULL is no tokens."""
    return 0 if value is None else int(value)


def _tokens(attempt) -> tuple[int, int]:
    return _count(attempt.get("tokens_in")), _count(attempt.get("tokens_out"))


#: How many counts one model of one attempt has: the two totals, the part of
#: each in requests over the price tier, and the part of the prompt read from
#: and written to the cache — in all requests, then in those over the tier.
COUNTS = 8
_COUNT_KEYS = ("tokens_in", "tokens_out", "tokens_in_above", "tokens_out_above",
               "tokens_cache_read", "tokens_cache_write",
               "tokens_cache_read_above", "tokens_cache_write_above")


def _pair(counts) -> tuple:
    """One model's counts as :data:`COUNTS` integers, in ``_COUNT_KEYS``' order.

    The column holds the named mapping ``queue.usage_fact`` writes; the bare
    list an older row holds, and the one the loop counts in, are accepted too.
    A part that is missing or NULL counts as no tokens, never as a guess.
    """
    if isinstance(counts, dict):
        return tuple(_count(counts.get(key)) for key in _COUNT_KEYS)
    if isinstance(counts, (list, tuple)):
        values = [*counts, *([0] * COUNTS)]
        return tuple(_count(value) for value in values[:COUNTS])
    return (0,) * COUNTS


def _usage(attempt) -> dict:
    """``{model: counts}`` for one attempt, each as :func:`_pair` answers it.

    The models that served the attempt, each with what its own requests spent.
    An attempt whose ``model_usage`` is empty or absent — every row written
    before the column existed, and every caller that hands cost a mapping without the column —
    is the one model its ``model_id`` recorded, with the row's own totals:
    priced exactly as it was.
    """
    usage = attempt.get("model_usage")
    if isinstance(usage, dict) and usage:
        return {model: _pair(counts) for model, counts in usage.items()}
    return {_model_id(attempt): _pair(_tokens(attempt))}


def _cost_of(tokens_in: int, tokens_out: int, price: Price,
             in_above: int = 0, out_above: int = 0, cache=(0, 0, 0, 0)) -> Decimal | None:
    """Tokens × the model's price per million, in exact ``Decimal``.

    ``in_above`` and ``out_above`` are the part of the two totals spent in
    requests over the price's threshold: that part is priced by the second
    tier and the rest by the first. A price with no second tier prices all of
    it alike.

    ``cache`` is the part of ``tokens_in`` read from and written to the
    provider's prompt cache, and the part of those two in requests over the
    threshold. It is priced by the two cache prices and the rest of the prompt
    by the input price. ``None`` when a prompt was cached and the price names
    no cache price: a cached token priced as an uncached one is a guess.
    """
    read, written, read_above, written_above = cache
    if price.above_prompt_tokens is None:
        in_above = out_above = read_above = written_above = 0
    if (read or written) and price.cache_read_per_million is None:
        return None
    read_price = price.cache_read_per_million or Decimal(0)
    write_price = price.cache_write_per_million or Decimal(0)
    plain = tokens_in - in_above - (read - read_above) - (written - written_above)
    amount = (Decimal(plain) * price.input_per_million
              + Decimal(read - read_above) * read_price
              + Decimal(written - written_above) * write_price
              + Decimal(tokens_out - out_above) * price.output_per_million)
    if in_above or out_above:
        # Over the threshold a cached token costs more in the proportion an
        # uncached one does.
        scale = (price.input_per_million_above / price.input_per_million
                 if price.input_per_million else Decimal(1))
        amount += (Decimal(in_above - read_above - written_above)
                   * price.input_per_million_above
                   + Decimal(read_above) * read_price * scale
                   + Decimal(written_above) * write_price * scale
                   + Decimal(out_above) * price.output_per_million_above)
    return amount / TOKENS_PER_MILLION


def _priced(attempt, prices) -> tuple[dict, int]:
    """One attempt's cost per currency, and the tokens of it with no price.

    Each model is priced by its own price; a model the file does not
    price — or whose cached prompt it does not price — contributes nothing to
    the totals and every token of it to the unpriced count.
    """
    totals: dict[str, Decimal] = {}
    unpriced = 0
    for model, counts in _usage(attempt).items():
        tokens_in, tokens_out, in_above, out_above = counts[:4]
        price = prices.get(model)
        amount = (None if price is None else
                  _cost_of(tokens_in, tokens_out, price, in_above, out_above,
                           counts[4:]))
        if amount is None:
            unpriced += tokens_in + tokens_out
            continue
        totals[price.currency] = totals.get(price.currency, Decimal(0)) + amount
    return totals, unpriced


def attempt_cost(attempt, prices) -> Decimal | None:
    """One attempt's cost, or ``None`` when it has no single answer.

    Each of the attempt's models is priced by its own price and their sum
    is the attempt's cost. ``None`` when some of its tokens have no price — a
    partial sum would read as the whole cost, exactly as an unpriced single
    model answers — and ``None`` when its priced models are
    in more than one currency, because currencies are never added together.
    """
    totals, unpriced = _priced(attempt, prices)
    if unpriced or len(totals) != 1:
        return None
    return next(iter(totals.values()))


def task_cost(attempts, prices) -> dict:
    """``{"cost": {currency: Decimal}, "unpriced_tokens": int}`` over attempts.

    Currencies are never converted or added together: each is its own key, in
    the currency its own model's price names. Each model of an attempt is priced
    by its own price, and an attempt whose ``model_usage`` is empty is
    priced by its ``model_id``, as before. An attempt's tokens that have no
    price contribute to ``unpriced_tokens`` and nothing to ``cost``.
    """
    totals: dict[str, Decimal] = {}
    unpriced = 0
    for attempt in attempts:
        counted, missing = _priced(attempt, prices)
        unpriced += missing
        for currency, amount in counted.items():
            totals[currency] = totals.get(currency, Decimal(0)) + amount
    return {"cost": totals, "unpriced_tokens": unpriced}


def period_cost(conn, prices, *, since) -> dict:
    """The same shape over every attempt finished at or after ``since``.

    Read from the ``attempts`` columns alone; an attempt
    that has not finished belongs to no period yet. The read is committed, as
    the queue's other readers do, so the calling connection is left with no
    open transaction.
    """
    rows = conn.execute(_PERIOD, (since,)).fetchall()
    conn.commit()
    return task_cost(({"model_id": row[0], "tokens_in": row[1],
                       "tokens_out": row[2], "model_usage": row[3]}
                      for row in rows), prices)


def _counted() -> dict:
    """An empty running total: tokens, the tokens with no price, and money."""
    return {"tokens_in": 0, "tokens_out": 0, "unpriced_tokens": 0, "cost": {}}


def _add(total: dict, attempt, prices) -> None:
    """Add one attempt to a running total, model by model.

    The tokens are the ones a price is applied to — each model's own when the
    attempt recorded them, the row's totals otherwise — so a total's tokens and
    its unpriced tokens are counts of the same thing.
    """
    for counts in _usage(attempt).values():
        total["tokens_in"] += counts[0]
        total["tokens_out"] += counts[1]
    counted, missing = _priced(attempt, prices)
    total["unpriced_tokens"] += missing
    for currency, amount in counted.items():
        total["cost"][currency] = total["cost"].get(currency, Decimal(0)) + amount


def _add_models(models: dict, attempt, prices) -> None:
    """Add one attempt to a ``{model: running total}``, model by model.

    The model is the one the attempt's own record names as having served, so a
    role a project's settings put on another model is counted under that one.
    """
    for model, counts in _usage(attempt).items():
        entry = models.get(model)
        if entry is None:
            entry = models[model] = {"model": model, **_counted()}
        _add(entry, {"model_id": model, "model_usage": {model: counts}}, prices)


def _by_model(models: dict) -> list:
    """The models of one total, in name order; a model no row named is ``""``."""
    return [models[model] for model in sorted(models, key=lambda name: name or "")]


def period_breakdown(conn, prices, *, since) -> list[dict]:
    """The period by project and by Task: where the tokens went.

    One entry per project that has an attempt finished at or after ``since``,
    in slug order, each ``{"project", "tokens_in", "tokens_out",
    "unpriced_tokens", "cost", "models", "tasks"}`` with its Tasks in id order
    under the same keys (``"task"`` and ``"title"`` in place of ``"project"``,
    ``"stages"`` in place of ``"models"``). A Task's ``stages`` are its Stage
    types in Stage order — ``{"stage", …, "models"}`` — and every ``models``
    list names the models that really served, each with its own tokens and
    money, so a role a project's settings moved to another model is counted
    under the model it used. The rules
    are :func:`task_cost`'s: a model with no price adds its tokens to
    ``unpriced_tokens`` and nothing to ``cost``, so a deployment that prices
    nothing still reads which project and which Task spent what. The entries
    add up to :func:`period_cost`'s answer for the same period.
    """
    rows = conn.execute(_PERIOD_BY_TASK, (since,)).fetchall()
    conn.commit()
    projects: dict[str, dict] = {}
    tasks: dict[int, dict] = {}
    stages: dict[tuple, dict] = {}
    models: dict[object, dict] = {}     # a project's slug or a stage's key
    for slug, task_id, title, model_id, tokens_in, tokens_out, usage, kind in rows:
        project = projects.get(slug)
        if project is None:
            project = projects[slug] = {"project": slug, **_counted(),
                                        "models": [], "tasks": []}
        task = tasks.get(task_id)
        if task is None:
            task = tasks[task_id] = {"task": task_id, "title": title,
                                     **_counted(), "stages": []}
            project["tasks"].append(task)
        stage = stages.get((task_id, kind))
        if stage is None:
            stage = stages[(task_id, kind)] = {"stage": kind, **_counted(),
                                               "models": []}
            task["stages"].append(stage)
        attempt = {"model_id": model_id, "tokens_in": tokens_in,
                   "tokens_out": tokens_out, "model_usage": usage}
        _add(project, attempt, prices)
        _add(task, attempt, prices)
        _add(stage, attempt, prices)
        _add_models(models.setdefault(slug, {}), attempt, prices)
        _add_models(models.setdefault((task_id, kind), {}), attempt, prices)
    for slug, project in projects.items():
        project["models"] = _by_model(models[slug])
    for key, stage in stages.items():
        stage["models"] = _by_model(models[key])
    return list(projects.values())


# --- the Planner -------------------------------------------------------------------
#
# A Planner session is no Task and has no attempt: its requests are the rows of
# ``planner_events`` that carry tokens (an ``assistant`` step, a ``compaction``).
# They are priced by the same rule as a Worker's requests and reported beside
# the Tasks, never added into them: a Task's cost stays what its attempts cost.

_PLANNER_STEPS = """
SELECT p.slug, e.session, e.model_id, e.tokens_in, e.tokens_out,
       e.tokens_cache_read, e.tokens_cache_write
FROM planner_events e
JOIN planner_sessions s ON s.id = e.session
JOIN projects p ON p.id = s.project_id
WHERE e.tokens_in IS NOT NULL AND {where}
ORDER BY p.slug, e.session, e.seq
"""


def _planner_step(model_id, tokens_in, tokens_out, cache_read, cache_write) -> tuple:
    """One step as the mapping an attempt is priced from, and whether its cache
    share is known.

    A row with no cache share was recorded before the columns existed: every
    input token is priced as uncached, which can only be too much.
    """
    if cache_read is None and cache_write is None:
        return {"model_id": model_id, "tokens_in": tokens_in,
                "tokens_out": tokens_out}, False
    return {"model_id": model_id, "model_usage": {model_id: {
        "tokens_in": tokens_in, "tokens_out": tokens_out,
        "tokens_cache_read": cache_read, "tokens_cache_write": cache_write}}}, True


def _planner_total() -> dict:
    return {**_counted(), "steps": 0, "upper_bound": False}


def _planner_counted(rows, prices) -> dict:
    """The rows of :data:`_PLANNER_STEPS` as one total with its projects."""
    total = {**_planner_total(), "sessions": 0, "projects": []}
    projects: dict[str, dict] = {}
    seen: dict[str, set] = {}
    for slug, session, model_id, tokens_in, tokens_out, cache_read, cache_write in rows:
        step, known = _planner_step(model_id, _count(tokens_in), _count(tokens_out),
                                    cache_read, cache_write)
        entry = projects.get(slug)
        if entry is None:
            entry = projects[slug] = {"project": slug, **_planner_total(),
                                      "sessions": 0}
            seen[slug] = set()
        seen[slug].add(str(session))
        for counted in (total, entry):
            _add(counted, step, prices)
            counted["steps"] += 1
            counted["upper_bound"] = counted["upper_bound"] or not known
    for slug, entry in projects.items():
        entry["sessions"] = len(seen[slug])
    total["sessions"] = sum(entry["sessions"] for entry in projects.values())
    total["projects"] = [projects[slug] for slug in sorted(projects)]
    return total


def planner_period(conn, prices, *, since) -> dict:
    """What the Planner's sessions cost in every step recorded at or after
    ``since``.

    ``{"tokens_in", "tokens_out", "unpriced_tokens", "cost", "steps",
    "sessions", "upper_bound", "projects"}`` — ``cost`` per currency as
    :func:`task_cost` answers it, ``projects`` the same keys per project in
    slug order. ``upper_bound`` is true when a step in the total recorded no
    cache share and was therefore priced as uncached.
    """
    rows = conn.execute(_PLANNER_STEPS.format(where="e.created_at >= %s"),
                        (since,)).fetchall()
    conn.commit()
    return _planner_counted(rows, prices)


def planner_session(conn, session, prices) -> dict:
    """The same total for one session; ``projects`` holds its one project."""
    rows = conn.execute(_PLANNER_STEPS.format(where="e.session = %s::uuid"),
                        (str(session),)).fetchall()
    conn.commit()
    return _planner_counted(rows, prices)

