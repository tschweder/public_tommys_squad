"""agentctl/cost.py — what the recorded tokens cost.

"What did this week cost?" is answered by multiplying the tokens an attempt
recorded — the ``attempts`` columns the Scheduler writes as the work happens
— by the per-model price the deployment put in
``config/prices.yaml``. Nothing here reads an event, a log, a blob
or a model's text, and nothing here meters the Planner: its traffic is the
Planner's own session rows.

Each model is priced by its own price. An attempt's requests can be served by
more than one model, so the attempt's ``model_usage`` — ``{model id:
[tokens_in, tokens_out]}`` — is what a price is applied to, model by model. An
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


# The same attempts, each with the Task and the project it belongs to, in the
# order the breakdown lists them: project by slug, then Task, then attempt.
_PERIOD_BY_TASK = """
SELECT p.slug, t.id, t.title, a.model_id, a.tokens_in, a.tokens_out, a.model_usage
FROM attempts a
JOIN tasks t ON t.id = a.task_id
JOIN projects p ON p.id = t.project_id
WHERE a.finished_at IS NOT NULL AND a.finished_at >= %s
ORDER BY p.slug, t.id, a.id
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
        )
    return prices


def _model_id(attempt) -> str | None:
    """The model an attempt's own row recorded, or None."""
    return attempt.get("model_id")


def _count(value) -> int:
    """A token column as an integer; a column that is NULL is no tokens."""
    return 0 if value is None else int(value)


def _tokens(attempt) -> tuple[int, int]:
    return _count(attempt.get("tokens_in")), _count(attempt.get("tokens_out"))


def _pair(counts) -> tuple[int, int]:
    """One model's ``[tokens_in, tokens_out]`` as two integers.

    The column holds the pair the loop recorded; a mapping with the two named
    keys is accepted too, because that is the shape the panel's Task view hands
    back. A half that is missing or NULL counts as no tokens, never as a guess.
    """
    if isinstance(counts, dict):
        return _count(counts.get("tokens_in")), _count(counts.get("tokens_out"))
    if isinstance(counts, (list, tuple)):
        values = [*counts, 0, 0]
        return _count(values[0]), _count(values[1])
    return 0, 0


def _usage(attempt) -> dict:
    """``{model: (tokens_in, tokens_out)}`` for one attempt.

    The models that served the attempt, each with what its own requests spent.
    An attempt whose ``model_usage`` is empty or absent — every row written
    before the column existed, and every caller that hands cost a mapping without the column —
    is the one model its ``model_id`` recorded, with the row's own totals:
    priced exactly as it was.
    """
    usage = attempt.get("model_usage")
    if isinstance(usage, dict) and usage:
        return {model: _pair(counts) for model, counts in usage.items()}
    return {_model_id(attempt): _tokens(attempt)}


def _cost_of(tokens_in: int, tokens_out: int, price: Price) -> Decimal:
    """Tokens × the model's price per million, in exact ``Decimal``."""
    return (Decimal(tokens_in) * price.input_per_million
            + Decimal(tokens_out) * price.output_per_million
            ) / TOKENS_PER_MILLION


def _priced(attempt, prices) -> tuple[dict, int]:
    """One attempt's cost per currency, and the tokens of it with no price.

    Each model is priced by its own price; a model the file does not
    price contributes nothing to the totals and every token of it to the
    unpriced count.
    """
    totals: dict[str, Decimal] = {}
    unpriced = 0
    for model, (tokens_in, tokens_out) in _usage(attempt).items():
        price = prices.get(model)
        if price is None:
            unpriced += tokens_in + tokens_out
            continue
        totals[price.currency] = (totals.get(price.currency, Decimal(0))
                                  + _cost_of(tokens_in, tokens_out, price))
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
    for tokens_in, tokens_out in _usage(attempt).values():
        total["tokens_in"] += tokens_in
        total["tokens_out"] += tokens_out
    counted, missing = _priced(attempt, prices)
    total["unpriced_tokens"] += missing
    for currency, amount in counted.items():
        total["cost"][currency] = total["cost"].get(currency, Decimal(0)) + amount


def period_breakdown(conn, prices, *, since) -> list[dict]:
    """The period by project and by Task: where the tokens went.

    One entry per project that has an attempt finished at or after ``since``,
    in slug order, each ``{"project", "tokens_in", "tokens_out",
    "unpriced_tokens", "cost", "tasks"}`` with its Tasks in id order under the
    same keys (``"task"`` and ``"title"`` in place of ``"project"``). The rules
    are :func:`task_cost`'s: a model with no price adds its tokens to
    ``unpriced_tokens`` and nothing to ``cost``, so a deployment that prices
    nothing still reads which project and which Task spent what. The entries
    add up to :func:`period_cost`'s answer for the same period.
    """
    rows = conn.execute(_PERIOD_BY_TASK, (since,)).fetchall()
    conn.commit()
    projects: dict[str, dict] = {}
    tasks: dict[int, dict] = {}
    for slug, task_id, title, model_id, tokens_in, tokens_out, usage in rows:
        project = projects.get(slug)
        if project is None:
            project = projects[slug] = {"project": slug, **_counted(), "tasks": []}
        task = tasks.get(task_id)
        if task is None:
            task = tasks[task_id] = {"task": task_id, "title": title, **_counted()}
            project["tasks"].append(task)
        attempt = {"model_id": model_id, "tokens_in": tokens_in,
                   "tokens_out": tokens_out, "model_usage": usage}
        _add(project, attempt, prices)
        _add(task, attempt, prices)
    return list(projects.values())
