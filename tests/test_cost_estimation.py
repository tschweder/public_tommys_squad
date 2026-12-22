"""tests/test_cost_estimation.py — cost estimation.

"What did this week cost?" is answered by multiplying the tokens the attempts
recorded by a per-model price from ``config/prices.yaml``.
Two rules are absolute, and they are what this file exists to pin:

- **Never guess a price.** A model the file does not price has no price at all:
  ``attempt_cost`` answers ``None``, its tokens are counted as *unpriced*, and
  the panel says "no price configured" — never ``0`` and never a default. An
  unreadable file is the same answer, not a 500.
- **Money is ``Decimal`` throughout, never float.** The arithmetic is exact, and
  what the panel serialises is a decimal string in plain notation — ``2E-7``
  would not be money any renderer can read (``fmt.money`` splits on ``.``).

The second half of the first rule: an attempt's requests can be served
by more than one model, so each of them is priced by its own price
from the attempt's ``model_usage``, and a model the file does not price counts
its own tokens as unpriced. An attempt whose ``model_usage`` is empty — every
row written before ``model_usage`` existed — is priced by its ``model_id``.

The Planner's model traffic is measured from its own session rows, not here: nothing here looks at the Planner. The cost is read from the
queue's own ``attempts`` columns, never from an event, a log or a
model's text.

The route tests drive the two routes over a fresh,
migrated throwaway database (``fresh_db``) and the panel server on an ephemeral
port, exactly as ``tests/test_task_metrics.py`` does.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import sys
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, cost, debuglog  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import metrics as panel_metrics  # noqa: E402
from _support import _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# A deployment's prices: two models, two currencies, so "per million" and "per
# currency" are both visible in the numbers. 0.20 in / 0.60 out per million
# (USD), 1.50 / 3.00 (EUR).
PRICES_YAML = """\
models:
  small-model:
    input_per_million: 0.20
    output_per_million: 0.60
    currency: USD
  euro-model:
    input_per_million: 1.50
    output_per_million: 3.00
    currency: EUR
"""

# 1 234 567 tokens in at 0.20 per million plus 765 432 out at 0.60 per million,
# exactly: 0.2469134 + 0.4592592 = 0.7061726 USD. A wrong divisor (1000) or one
# binary float anywhere changes it.
EXACT_USD = "0.7061726"

# A third model: 10 USD per million in, nothing out, so a second model's
# own price is visible beside the first's.
TINY_MODEL = """\
  tiny-model:
    input_per_million: 10
    output_per_million: 0
    currency: USD
"""

# The states a Task must have reached to be listed.
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOW = datetime.now(timezone.utc)


def at(seconds: float) -> datetime:
    """A time ``seconds`` after the fixed base the seeds use."""
    return BASE + dt.timedelta(seconds=seconds)


def ago(days: float) -> datetime:
    """A time ``days`` before now, for the period query's own clock."""
    return NOW - dt.timedelta(days=days)


# --- the prices file ------------------------------------------------------------


def write_prices(tmp_path, text=PRICES_YAML) -> str:
    """A deployment's ``config/prices.yaml`` on disk, and its path."""
    path = tmp_path / "prices.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    return str(path)


def prices_from(tmp_path, text=PRICES_YAML) -> dict:
    return cost.load_prices(write_prices(tmp_path, text))


def row(model_id, tokens_in=0, tokens_out=0, model_usage=None) -> dict:
    """An attempt as the panel reads it: the model id, the two token counts and,
    when present, the tokens each model that served it spent."""
    attempt = {"model_id": model_id, "tokens_in": tokens_in, "tokens_out": tokens_out}
    if model_usage is not None:
        attempt["model_usage"] = model_usage
    return attempt


def price(monkeypatch, tmp_path, text=PRICES_YAML) -> None:
    """Point the panel's route at a deployment's own prices file."""
    monkeypatch.setattr(panel_metrics, "PRICES_PATH", write_prices(tmp_path, text))


def _comment_above(text: str, model: str) -> str:
    """The comment lines that stand directly above a model's row."""
    lines = text.splitlines()
    row = lines.index(f"  {model}:")
    above = []
    for line in reversed(lines[:row]):
        if not line.strip().startswith("#"):
            break
        above.insert(0, line.strip().lstrip("#").strip())
    return " ".join(above)


def test_the_committed_prices_file_prices_the_models_it_sources():
    """The repository prices exactly the models whose list price was read from
    a named source on a named date, with the source and the date in the file —
    and no other model: a price is still never invented.

    Five rows: the three entered on 2026-10-06, the cache read of the second
    corrected to the 0.10 USD Anthropic's own page names; a successor at the
    same price per token; and an open model at OpenRouter's list price, marked
    as an estimate, with no cache price. The two rows added on 2026-12-22 are
    found by their figures and not named: no model name enters a test."""
    path = ROOT / "config" / "prices.yaml"
    prices = cost.load_prices(path)
    named = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}

    assert named <= set(prices) and len(prices) == 5
    assert (prices["claude-opus-5-5"].input_per_million,
            prices["claude-opus-5-5"].output_per_million) == (4, 20)
    corrected = prices["claude-sonnet-5-5"]
    assert (corrected.input_per_million, corrected.output_per_million) == (2, 10)
    assert (corrected.cache_read_per_million, corrected.cache_write_per_million) == \
        (Decimal("0.10"), Decimal("2.50"))
    haiku = prices["claude-haiku-5-5"]
    assert (haiku.input_per_million, haiku.output_per_million) == \
        (Decimal("0.1"), Decimal("0.5"))
    assert haiku.above_prompt_tokens == 100_000
    assert (haiku.input_per_million_above, haiku.output_per_million_above) == \
        (Decimal("0.5"), Decimal("2.5"))
    assert {price.currency for price in prices.values()} == {"USD"}
    text = path.read_text(encoding="utf-8")
    assert "2026-10-06" in text and "Source" in text

    others = sorted(set(prices) - named)
    successor = [model for model in others if prices[model] == corrected]
    assert len(successor) == 1, "a successor priced as the corrected row is"
    open_model, = set(others) - set(successor)
    listed = prices[open_model]
    assert (listed.input_per_million, listed.output_per_million) == \
        (Decimal("0.02"), Decimal("0.15"))
    assert listed.cache_read_per_million is None and listed.above_prompt_tokens is None
    said = _comment_above(text, successor[0])
    assert "2026-12-22" in said and "platform.claude.com" in said
    said = _comment_above(text, open_model)
    assert "2026-12-22" in said and "openrouter.ai" in said and "estimate" in said


def test_a_model_whose_provider_counts_its_cache_only_as_cached_is_priced_without_one():
    """An OpenAI-compatible provider — OpenRouter among them — answers what its
    server's cache served only as `cached`, which the loop counts and never
    prices (`tests/test_model_client.py`): the request carries no cache read
    or write, so the shipped row without a cache price prices it, every prompt
    token at the input price. It is found by having no cache price, not by
    its name."""
    from scripts.bench import costs as bench_costs
    from scripts.bench import facts as bench_facts

    prices = cost.load_prices(ROOT / "config" / "prices.yaml")
    open_model, = [model for model, price in prices.items()
                   if price.cache_read_per_million is None]
    # 5240 prompt tokens, 5172 of them `cached`, and 57 out, as the loop records
    # an OpenAI-compatible reply: no `tokens_cache_read`, no `tokens_cache_write`.
    expected = (Decimal(5240) * Decimal("0.02")
                + Decimal(57) * Decimal("0.15")) / Decimal(1_000_000)
    assert bench_costs.request_cost(open_model, 5240, 57, prices) == expected
    usage = bench_facts._usage([(open_model, 5240, 57, 0, 0)], prices)
    assert usage["unpriced"] == [] and usage["usd"] == expected
    # A cache read reported for it would leave it unpriced, never priced as if
    # nothing had been cached.
    assert bench_costs.request_cost(open_model, 5240, 57, prices, 5172, 0) is None


# --- a price with a second tier ---------------------------------------------------

TIERED = """\
models:
  tiered-model:
    input_per_million: 0.10
    output_per_million: 0.50
    above_prompt_tokens: 100000
    input_per_million_above: 0.50
    output_per_million_above: 2.50
    currency: USD
"""


def test_a_request_over_the_threshold_is_priced_by_the_second_tier(tmp_path):
    """A tier is decided per request, by that request's own prompt: the loop
    counts the tokens of the requests over the threshold apart, and only those
    are priced by the second tier."""
    prices = prices_from(tmp_path, TIERED)
    usage = {"tiered-model": {"tokens_in": 1_150_000, "tokens_out": 30_000,
                              "tokens_in_above": 150_000,
                              "tokens_out_above": 10_000}}

    amount = cost.attempt_cost(row("tiered-model", 1_150_000, 30_000, usage), prices)

    # 1 000 000 × 0.10 + 150 000 × 0.50 in; 20 000 × 0.50 + 10 000 × 2.50 out.
    assert amount == Decimal("0.1") + Decimal("0.075") + Decimal("0.01") + Decimal("0.025")


def test_usage_without_tier_counts_is_priced_by_the_first_tier(tmp_path):
    prices = prices_from(tmp_path, TIERED)

    for usage in ({"tiered-model": [1_000_000, 0]},
                  {"tiered-model": {"tokens_in": 1_000_000, "tokens_out": 0}}):
        assert cost.attempt_cost(row("tiered-model", 1_000_000, 0, usage),
                                 prices) == Decimal("0.1")


def test_the_thresholds_the_loop_counts_by_come_from_the_prices(tmp_path):
    prices = prices_from(tmp_path, TIERED + TINY_MODEL)

    assert cost.tiers(prices) == {"tiered-model": 100_000}


@pytest.mark.parametrize("missing", ["above_prompt_tokens",
                                     "input_per_million_above",
                                     "output_per_million_above"])
def test_half_a_second_tier_is_malformed(tmp_path, missing):
    text = "\n".join(line for line in TIERED.splitlines()
                     if not line.strip().startswith(missing + ":")) + "\n"

    with pytest.raises(ValueError) as raised:
        cost.load_prices(write_prices(tmp_path, text))

    assert "tiered-model" in str(raised.value)


def test_an_empty_models_map_means_no_prices(tmp_path):
    assert cost.load_prices(write_prices(tmp_path, "models: {}\n")) == {}
    # A file that configures nothing at all is a deployment with no prices
    # rather than a malformed one.
    assert cost.load_prices(write_prices(tmp_path, "# no models yet\n")) == {}


def test_load_prices_reads_the_models_the_file_names(tmp_path):
    prices = prices_from(tmp_path)

    assert set(prices) == {"small-model", "euro-model"}
    assert prices["small-model"] == cost.Price(
        input_per_million=Decimal("0.2"), output_per_million=Decimal("0.6"),
        currency="USD")
    assert prices["euro-model"].currency == "EUR"
    assert isinstance(prices["euro-model"].input_per_million, Decimal)


@pytest.mark.parametrize("text, needle", [
    # models is not a mapping of models
    ("models: []\n", "models"),
    ("models: nope\n", "models"),
    # an entry that is not a mapping, and one missing the keys a price needs
    ("models:\n  m: 5\n", "m"),
    ("models:\n  m:\n    output_per_million: 1\n    currency: USD\n", "m"),
    ("models:\n  m:\n    input_per_million: 1\n    output_per_million: 1\n", "m"),
    # a price that is not a number, and one that is not a price at all
    ("models:\n  m:\n    input_per_million: nope\n    output_per_million: 1\n    currency: USD\n", "m"),
    ("models:\n  m:\n    input_per_million: -0.2\n    output_per_million: 1\n    currency: USD\n", "m"),
    # a currency is not optional: a number with no currency cannot be money
    ("models:\n  m:\n    input_per_million: 1\n    output_per_million: 1\n    currency: ''\n", "m"),
])
def test_a_malformed_entry_raises_naming_it(tmp_path, text, needle):
    with pytest.raises(ValueError) as raised:
        cost.load_prices(write_prices(tmp_path, text))

    assert needle in str(raised.value)


def test_a_file_that_is_not_yaml_raises_naming_the_path(tmp_path):
    with pytest.raises(ValueError) as raised:
        cost.load_prices(write_prices(tmp_path, "models: [\n"))

    assert "prices.yaml" in str(raised.value)


# --- tokens × price, exactly ----------------------------------------------------


def test_tokens_times_the_price_per_million_exactly(tmp_path):
    prices = prices_from(tmp_path)

    amount = cost.attempt_cost(row("small-model", 1_234_567, 765_432), prices)

    assert isinstance(amount, Decimal)
    assert amount == Decimal(EXACT_USD)
    # Not a binary float: a float carries 0.7061726000000001, and every sum it
    # joins drifts.
    assert not isinstance(amount, float)


def test_two_models_with_different_prices_are_priced_apart(tmp_path):
    prices = prices_from(tmp_path, PRICES_YAML + """\
  tiny-model:
    input_per_million: 10
    output_per_million: 0
    currency: USD
""")

    counted = cost.task_cost(
        [row("small-model", 1_234_567, 765_432), row("tiny-model", 2_000_000, 0)],
        prices)

    # 0.7061726 + 2 000 000 × 10 / 1 000 000 = 0.7061726 + 20
    assert counted == {"cost": {"USD": Decimal("20.7061726")},
                       "unpriced_tokens": 0}


def test_two_currencies_stay_separate(tmp_path):
    prices = prices_from(tmp_path)

    counted = cost.task_cost(
        [row("small-model", 2_000_000, 1_000_000), row("euro-model", 1_000_000, 0)],
        prices)

    # 0.4 + 0.6 USD and 1.5 EUR — never added together, never converted.
    assert counted == {"cost": {"USD": Decimal("1.0"), "EUR": Decimal("1.5")},
                       "unpriced_tokens": 0}


def test_a_model_without_a_price_is_none_and_its_tokens_are_unpriced(tmp_path):
    """The first hard rule: no price means no number at all."""
    prices = prices_from(tmp_path)

    assert cost.attempt_cost(row("ghost-model", 1_000, 200), prices) is None
    # Even with no tokens: the model has no price, so there is nothing to say.
    assert cost.attempt_cost(row("ghost-model", 0, 0), prices) is None
    # A model id an attempt never recorded has no price either.
    assert cost.attempt_cost(row(None, 1_000, 0), prices) is None

    counted = cost.task_cost(
        [row("ghost-model", 1_000, 200), row("small-model", 1_000_000, 0)], prices)

    assert counted == {"cost": {"USD": Decimal("0.2")}, "unpriced_tokens": 1_200}


def test_an_unpriced_model_contributes_no_zero_to_the_cost(tmp_path):
    """A zero would say the model is free; the answer is an empty map."""
    prices = prices_from(tmp_path)

    counted = cost.task_cost([row("ghost-model", 4_000_000, 1_000_000)], prices)

    assert counted["cost"] == {}
    assert counted["unpriced_tokens"] == 5_000_000


# --- One attempt, several models, each at its own price -------------------


def test_a_two_model_attempt_is_priced_by_each_models_own_price(tmp_path):
    """The tokens are priced per model, never all at the ``model_id``'s price."""
    prices = prices_from(tmp_path, PRICES_YAML + TINY_MODEL)
    attempt = row("small-model", 1_234_567 + 2_000_000, 765_432,
                  model_usage={"small-model": [1_234_567, 765_432],
                               "tiny-model": [2_000_000, 0]})

    counted = cost.task_cost([attempt], prices)

    # 0.7061726 (small-model) + 2 000 000 × 10 / 1 000 000 = 20.7061726 USD —
    # not 3 234 567 in at small-model's 0.20, which would be 0.6469134.
    assert counted == {"cost": {"USD": Decimal("20.7061726")},
                       "unpriced_tokens": 0}
    assert cost.attempt_cost(attempt, prices) == Decimal("20.7061726")


def test_one_priced_and_one_unpriced_model_gives_a_cost_and_unpriced_tokens(tmp_path):
    """The priced model's tokens cost money; the unpriced model's are counted,
    never guessed at, and the attempt itself has no single cost."""
    prices = prices_from(tmp_path)
    attempt = row("small-model", 1_000_000 + 300, 200,
                  model_usage={"small-model": [1_000_000, 0],
                               "ghost-model": [300, 200]})

    counted = cost.task_cost([attempt], prices)

    assert counted == {"cost": {"USD": Decimal("0.2")}, "unpriced_tokens": 500}
    # part of the attempt's tokens have no price, so a partial sum is not its cost
    assert cost.attempt_cost(attempt, prices) is None


def test_a_row_written_before_this_card_is_priced_by_its_model_id(tmp_path):
    """An empty ``model_usage`` — every row before ``model_usage`` existed — answers exactly what
    it answered before: the one model its own row recorded."""
    prices = prices_from(tmp_path)
    before = row("small-model", 1_234_567, 765_432)
    after = row("small-model", 1_234_567, 765_432, model_usage={})

    assert cost.attempt_cost(before, prices) == Decimal(EXACT_USD)
    assert cost.attempt_cost(after, prices) == Decimal(EXACT_USD)
    assert cost.task_cost([before], prices) == cost.task_cost([after], prices)
    assert cost.task_cost([after], prices) == {"cost": {"USD": Decimal(EXACT_USD)},
                                               "unpriced_tokens": 0}

    # an old row whose model has no price is still no number at all
    ghost = row("ghost-model", 1_000, 200, model_usage={})
    assert cost.attempt_cost(ghost, prices) is None
    assert cost.task_cost([ghost], prices) == {"cost": {}, "unpriced_tokens": 1_200}


def test_a_two_model_attempt_in_two_currencies_has_no_single_cost(tmp_path):
    """``attempt_cost`` is one number: two priced models in two currencies have
    no single sum, and currencies are never added together. ``task_cost`` keeps
    them apart, as it always has."""
    prices = prices_from(tmp_path)
    attempt = row("small-model", 1_000_000 + 1_000_000, 0,
                  model_usage={"small-model": [1_000_000, 0],
                               "euro-model": [1_000_000, 0]})

    assert cost.attempt_cost(attempt, prices) is None
    assert cost.task_cost([attempt], prices) == {
        "cost": {"USD": Decimal("0.2"), "EUR": Decimal("1.5")},
        "unpriced_tokens": 0}


# --- the period query -----------------------------------------------------------


def test_the_period_query_counts_every_attempt_finished_since(conn, tmp_path):
    prices = prices_from(tmp_path)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="small-model",
                 tokens_in=1_000_000, tokens_out=0,
                 started=at(0), finished=at(50))          # before the period
    make_attempt(conn, task_id, epoch=2, attempt_no=1, model_id="small-model",
                 tokens_in=2_000_000, tokens_out=0,
                 started=at(100), finished=at(150))       # inside it
    make_attempt(conn, task_id, epoch=3, attempt_no=1, model_id="ghost-model",
                 tokens_in=300, tokens_out=0,
                 started=at(100), finished=at(200))       # inside it, unpriced
    make_attempt(conn, task_id, epoch=4, attempt_no=1, model_id="small-model",
                 tokens_in=5_000_000, tokens_out=0, started=at(300))  # never ended

    counted = cost.period_cost(conn, prices, since=at(100))

    assert counted == {"cost": {"USD": Decimal("0.4")}, "unpriced_tokens": 300}


def test_the_period_query_keeps_currencies_apart(conn, tmp_path):
    prices = prices_from(tmp_path)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="small-model",
                 tokens_in=1_000_000, tokens_out=0,
                 started=at(10), finished=at(20))
    make_attempt(conn, task_id, epoch=2, attempt_no=1, model_id="euro-model",
                 tokens_in=1_000_000, tokens_out=0,
                 started=at(20), finished=at(30))

    counted = cost.period_cost(conn, prices, since=at(0))

    assert counted["cost"] == {"USD": Decimal("0.2"), "EUR": Decimal("1.5")}
    assert counted["unpriced_tokens"] == 0


def test_the_period_query_prices_each_model_of_one_attempt(conn, tmp_path):
    """The ``model_usage`` column is read from the attempts table, like the totals are."""
    prices = prices_from(tmp_path, PRICES_YAML + TINY_MODEL)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="small-model",
                 tokens_in=1_234_567 + 2_000_000, tokens_out=765_432,
                 started=at(0), finished=at(10),
                 model_usage={"small-model": [1_234_567, 765_432],
                              "tiny-model": [2_000_000, 0]})

    counted = cost.period_cost(conn, prices, since=at(0))

    assert counted == {"cost": {"USD": Decimal("20.7061726")},
                       "unpriced_tokens": 0}


def test_the_period_query_reads_columns_never_events(conn, tmp_path):
    """The cost is the attempts' own columns; an event row
    full of invented tokens changes nothing."""
    prices = prices_from(tmp_path)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="small-model",
                 tokens_in=1_000, tokens_out=0, started=at(0), finished=at(10))
    conn.execute(
        "INSERT INTO events (component, kind, project_id, task_id, epoch, payload)"
        " VALUES ('builder', 'attempt.finished', %s, %s, 1, %s)",
        (project_id, task_id, json.dumps({"tokens_in": 10 ** 6,
                                          "cost": "999.99"})))
    conn.commit()

    counted = cost.period_cost(conn, prices, since=at(0))

    assert counted == {"cost": {"USD": Decimal("0.0002")}, "unpriced_tokens": 0}


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="cost") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, state="done", **fields) -> int:
    columns = {"project_id": project_id, "title": "a task", "acceptance": "true",
               "created_by": "planner", "state": state}
    columns.update(fields)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    task_id = conn.execute(
        f"INSERT INTO tasks ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_attempt(conn, task_id, *, epoch=1, attempt_no=1, outcome="pass",
                 model_id=None, tokens_in=0, tokens_out=0,
                 started=None, finished=None, model_usage=None) -> int:
    columns = {"task_id": task_id, "epoch": epoch, "attempt_no": attempt_no,
               "outcome": outcome, "model_id": model_id, "tokens_in": tokens_in,
               "tokens_out": tokens_out, "started_at": started or at(0),
               "finished_at": finished}
    if model_usage is not None:      # The tokens each model spent
        columns["model_usage"] = Jsonb(model_usage)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _login(port) -> str:
    """The session cookie, obtained the way the frontend obtains it."""
    payload = json.dumps({"password": PASSWORD}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login", body=payload,
                           headers={"Content-Type": "application/json",
                                    "X-Requested-With": "tomsquad"})
        response = connection.getresponse()
        assert response.status == 200
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("no session cookie")
    finally:
        connection.close()


def _get(port, path, cookie=None):
    headers = {"Cookie": cookie} if cookie else {}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        return response.status, (json.loads(body) if body else None)
    finally:
        connection.close()


# --- the routes -----------------------------------------------------------------


def one_priced_task(conn, rows) -> int:
    """A listed Task whose attempts are ``(model_id, tokens_in, tokens_out)``.

    The attempts finished half a day ago, so they are inside every cost period
    the contract allows — the row's own ``cost`` does not depend on the period,
    but ``GET /api/cost`` does.
    """
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done", claimed_at=at(0),
                        updated_at=at(600))
    for index, (model_id, tokens_in, tokens_out) in enumerate(rows, start=1):
        make_attempt(conn, task_id, epoch=index, attempt_no=1, model_id=model_id,
                     tokens_in=tokens_in, tokens_out=tokens_out,
                     started=ago(0.6), finished=ago(0.5))
    return task_id


def test_the_metrics_route_prices_each_tasks_tokens(panel, conn, monkeypatch, tmp_path):
    price(monkeypatch, tmp_path)
    task_id = one_priced_task(conn, [("small-model", 1_234_567, 765_432)])
    port = panel.server_address[1]

    status, data = _get(port, "/api/metrics", _login(port))

    assert status == 200
    row = data["tasks"][0]
    assert row["id"] == task_id
    assert (row["tokens_in"], row["tokens_out"]) == (1_234_567, 765_432)
    assert row["cost"] == {"USD": EXACT_USD}
    assert row["unpriced"] is False


def test_the_metrics_route_says_no_price_configured_never_zero(panel, conn,
                                                               monkeypatch, tmp_path):
    """The acceptance criterion: an unpriced model says so instead of pretending
    to be free. An empty cost map is that sentence; ``{"USD": "0"}`` is a lie."""
    price(monkeypatch, tmp_path)
    one_priced_task(conn, [("ghost-model", 4_000_000, 1_000_000)])
    port = panel.server_address[1]

    status, data = _get(port, "/api/metrics", _login(port))

    assert status == 200
    row = data["tasks"][0]
    assert row["cost"] == {}
    assert row["unpriced"] is True


def test_the_metrics_route_keeps_the_currencies_apart(panel, conn, monkeypatch,
                                                      tmp_path):
    price(monkeypatch, tmp_path)
    one_priced_task(conn, [("small-model", 1_234_567, 765_432),
                           ("euro-model", 1_000_000, 0)])
    port = panel.server_address[1]

    status, data = _get(port, "/api/metrics", _login(port))

    assert status == 200
    assert data["tasks"][0]["cost"] == {"USD": EXACT_USD, "EUR": "1.5"}


def test_with_the_committed_prices_file_an_unsourced_model_is_unpriced(panel, conn):
    """No monkeypatched file: the route resolves the panel's own
    ``config/prices.yaml`` (``/srv/config/prices.yaml``), which
    prices only the models it names a source for — so every token of any other
    model is unpriced."""
    assert panel_metrics.PRICES_PATH == cost.DEFAULT_PRICES_PATH
    assert "any-model" not in cost.load_prices(ROOT / "config" / "prices.yaml")
    one_priced_task(conn, [("any-model", 1_000, 200)])
    port = panel.server_address[1]
    cookie = _login(port)

    status, metrics_body = _get(port, "/api/metrics", cookie)
    cost_status, cost_body = _get(port, "/api/cost", cookie)

    assert status == 200 and cost_status == 200
    assert metrics_body["tasks"][0]["cost"] == {}
    assert metrics_body["tasks"][0]["unpriced"] is True
    assert cost_body["cost"] == {}
    assert cost_body["unpriced_tokens"] == 1_200


def test_the_cost_route_answers_the_period_per_currency(panel, conn, monkeypatch,
                                                        tmp_path):
    price(monkeypatch, tmp_path)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="small-model",
                 tokens_in=1_234_567, tokens_out=765_432,
                 started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, task_id, epoch=2, attempt_no=1, model_id="euro-model",
                 tokens_in=1_000_000, tokens_out=0,
                 started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, task_id, epoch=3, attempt_no=1, model_id="ghost-model",
                 tokens_in=10, tokens_out=5,
                 started=ago(0.6), finished=ago(0.5))
    port = panel.server_address[1]

    status, data = _get(port, "/api/cost", _login(port))

    assert status == 200
    assert set(data) == {"days", "cost", "unpriced_tokens", "projects", "planner"}
    assert data["days"] == 7
    assert data["cost"] == {"USD": EXACT_USD, "EUR": "1.5"}
    assert data["unpriced_tokens"] == 15


def test_the_cost_route_honours_days_and_bounds_it_to_one_and_ninety(
        panel, conn, monkeypatch, tmp_path):
    price(monkeypatch, tmp_path)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    # One 1 000 000-token attempt is 0.2 USD; the ages put one attempt in each
    # window the contract allows, and one outside all of them.
    for epoch, days in ((1, 0.5), (2, 20), (3, 60), (4, 100)):
        make_attempt(conn, task_id, epoch=epoch, attempt_no=1,
                     model_id="small-model", tokens_in=1_000_000, tokens_out=0,
                     started=ago(days), finished=ago(days))
    port = panel.server_address[1]
    cookie = _login(port)

    _, week = _get(port, "/api/cost", cookie)
    _, month = _get(port, "/api/cost?days=30", cookie)
    _, quarter = _get(port, "/api/cost?days=90", cookie)
    _, clamped = _get(port, "/api/cost?days=999", cookie)
    _, zero = _get(port, "/api/cost?days=0", cookie)
    _, unreadable = _get(port, "/api/cost?days=nope", cookie)

    assert {key: week[key] for key in ("days", "cost", "unpriced_tokens")} == \
        {"days": 7, "cost": {"USD": "0.2"}, "unpriced_tokens": 0}
    # ... and the breakdown is the same window: one attempt of the four.
    assert [(project["project"], project["cost"], project["tokens_in"])
            for project in week["projects"]] == [("cost", {"USD": "0.2"}, 1_000_000)]
    assert month["days"] == 30 and month["cost"] == {"USD": "0.4"}
    assert quarter["days"] == 90 and quarter["cost"] == {"USD": "0.6"}
    # 999 is clamped to the ceiling, not honoured; the 100-day attempt is
    # outside every window the contract allows.
    assert clamped["days"] == 90 and clamped["cost"] == {"USD": "0.6"}
    assert zero["days"] == 1 and zero["cost"] == {"USD": "0.2"}
    assert unreadable["days"] == 7


def test_money_arrives_as_an_exact_decimal_string_never_a_float(panel, conn,
                                                                monkeypatch, tmp_path):
    price(monkeypatch, tmp_path)
    one_priced_task(conn, [("small-model", 1, 0)])   # 0.2 / 1 000 000
    port = panel.server_address[1]
    cookie = _login(port)

    _, metrics_body = _get(port, "/api/metrics", cookie)
    _, cost_body = _get(port, "/api/cost", cookie)

    for amount in (metrics_body["tasks"][0]["cost"]["USD"],
                   cost_body["cost"]["USD"]):
        assert isinstance(amount, str)
        assert amount == "0.0000002"
        # Plain notation: "2E-7" is not money a renderer can read.
        assert "e" not in amount.lower()


def test_a_malformed_prices_file_leaves_every_model_unpriced(
        panel, conn, monkeypatch, tmp_path):
    """A deployment typo is not a price. The panel answers "no price
    configured" rather than 500, and never guesses."""
    price(monkeypatch, tmp_path, "models:\n  small-model:\n"
                                 "    input_per_million: nope\n"
                                 "    output_per_million: 1\n    currency: USD\n")
    one_priced_task(conn, [("small-model", 1_000, 200)])
    port = panel.server_address[1]
    cookie = _login(port)

    status, metrics_body = _get(port, "/api/metrics", cookie)
    cost_status, cost_body = _get(port, "/api/cost", cookie)

    assert status == 200 and cost_status == 200
    assert metrics_body["tasks"][0]["cost"] == {}
    assert metrics_body["tasks"][0]["unpriced"] is True
    assert cost_body["cost"] == {} and cost_body["unpriced_tokens"] == 1_200


def test_a_missing_prices_file_leaves_every_model_unpriced(panel, conn,
                                                           monkeypatch):
    """``/srv/config/prices.yaml`` comes from a read-only mount; without
    it the panel still answers, and still does not invent a price."""
    monkeypatch.setattr(panel_metrics, "PRICES_PATH", "config/no-such-prices.yaml")
    one_priced_task(conn, [("any-model", 1_000, 200)])
    port = panel.server_address[1]

    status, data = _get(port, "/api/metrics", _login(port))

    assert status == 200
    assert data["tasks"][0]["cost"] == {}
    assert data["tasks"][0]["unpriced"] is True


def test_the_cost_route_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/cost")

    assert status == 401
    assert body == {"error": "authentication required"}


# --- the period, by project and by Task ------------------------------------------
#
# A deployment whose models have no price was told one number: the tokens nobody
# priced, over everything. Where they went is the question that number raises, so
# the period is also answered per project and per Task — tokens always, money
# where a price exists, and never a guessed price in between.


def _two_projects(conn):
    """Two projects: one Task on an unpriced model, one on a priced and an
    unpriced one, and an attempt outside the period that belongs to neither."""
    alpha = make_project(conn, "alpha")
    beta = make_project(conn, "beta")
    first = make_task(conn, alpha, state="done", title="Parse amounts")
    second = make_task(conn, beta, state="done", title="Render the report")
    third = make_task(conn, beta, state="failed", title="Wire the runner")
    make_attempt(conn, first, attempt_no=1, model_id="ghost-model",
                 tokens_in=8_000, tokens_out=1_000, started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, first, attempt_no=2, model_id="ghost-model",
                 tokens_in=2_000, tokens_out=500, started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, second, model_id="small-model",
                 tokens_in=1_000_000, tokens_out=0, started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, third, model_id="ghost-model",
                 tokens_in=300, tokens_out=30, started=ago(0.6), finished=ago(0.5))
    make_attempt(conn, third, attempt_no=2, model_id="ghost-model",
                 tokens_in=9_999, tokens_out=9_999, started=ago(40), finished=ago(39))
    make_attempt(conn, third, attempt_no=3, model_id="ghost-model",
                 tokens_in=7_777, tokens_out=7_777, started=ago(0.1), finished=None)
    return first, second, third


def test_the_period_is_answered_per_project_and_per_task(conn, tmp_path):
    prices = prices_from(tmp_path)
    first, second, third = _two_projects(conn)

    projects = cost.period_breakdown(conn, prices, since=ago(7))

    assert [project["project"] for project in projects] == ["alpha", "beta"]
    alpha, beta = projects
    assert (alpha["tokens_in"], alpha["tokens_out"], alpha["unpriced_tokens"]) == \
        (10_000, 1_500, 11_500)
    assert alpha["cost"] == {}
    (task,) = alpha["tasks"]
    assert {key: task[key] for key in ("task", "title", "tokens_in", "tokens_out",
                                       "unpriced_tokens", "cost")} == {
        "task": first, "title": "Parse amounts", "tokens_in": 10_000,
        "tokens_out": 1_500, "unpriced_tokens": 11_500, "cost": {}}
    assert [task["task"] for task in beta["tasks"]] == [second, third]
    assert beta["tasks"][1]["unpriced_tokens"] == 330, (
        "the attempt before the period and the one that has not finished are no"
        " part of it")
    assert beta["unpriced_tokens"] == 330
    assert set(beta["cost"]) == {"USD"} and beta["cost"] == beta["tasks"][0]["cost"]


def test_the_breakdown_adds_up_to_the_periods_own_totals(conn, tmp_path):
    prices = prices_from(tmp_path)
    _two_projects(conn)

    projects = cost.period_breakdown(conn, prices, since=ago(7))
    whole = cost.period_cost(conn, prices, since=ago(7))

    assert sum(project["unpriced_tokens"] for project in projects) == \
        whole["unpriced_tokens"]
    assert sum((project["cost"].get("USD", 0) for project in projects)) == \
        whole["cost"]["USD"]


def test_a_two_model_attempt_counts_each_models_tokens_once(conn, tmp_path):
    prices = prices_from(tmp_path)
    task_id = make_task(conn, make_project(conn), state="done")
    make_attempt(conn, task_id, model_id="small-model", tokens_in=150, tokens_out=50,
                 model_usage={"small-model": [100, 40], "ghost-model": [50, 10]},
                 started=ago(0.6), finished=ago(0.5))

    (project,) = cost.period_breakdown(conn, prices, since=ago(7))

    assert (project["tokens_in"], project["tokens_out"]) == (150, 50)
    assert project["unpriced_tokens"] == 60


def test_the_cost_route_names_the_tokens_of_an_unpriced_deployment_by_task(panel, conn):
    """The committed prices file prices nothing — the deployment this was
    reported from — and the route still says where every token went."""
    first, _second, third = _two_projects(conn)
    port = panel.server_address[1]

    status, data = _get(port, "/api/cost", _login(port))

    assert status == 200
    assert data["cost"] == {}
    assert [project["project"] for project in data["projects"]] == ["alpha", "beta"]
    alpha = data["projects"][0]
    assert alpha["unpriced_tokens"] == 11_500 and alpha["cost"] == {}
    (task,) = alpha["tasks"]
    assert {key: task[key] for key in ("task", "title", "tokens_in", "tokens_out",
                                       "unpriced_tokens", "cost")} == {
        "task": first, "title": "Parse amounts", "tokens_in": 10_000,
        "tokens_out": 1_500, "unpriced_tokens": 11_500, "cost": {}}
    assert task["stages"][0]["models"][0]["model"] == "ghost-model"
    assert data["projects"][1]["tasks"][-1]["task"] == third
    assert sum(project["unpriced_tokens"] for project in data["projects"]) == \
        data["unpriced_tokens"]


def test_the_routes_breakdown_carries_money_as_decimal_strings(panel, conn, monkeypatch,
                                                               tmp_path):
    price(monkeypatch, tmp_path)
    _two_projects(conn)
    port = panel.server_address[1]

    _, data = _get(port, "/api/cost", _login(port))

    beta = data["projects"][1]
    assert isinstance(beta["cost"]["USD"], str)
    assert beta["cost"] == beta["tasks"][0]["cost"]


# --- by Stage type and by the model that really served ---------------------------
#
# "What did the test Stage cost, and on which model?" A project's settings can
# put a role on another model than its profile names, so the model is read from
# what the attempt recorded per model, never from the profile.


def _staged(conn):
    """One Task with a test Stage served by two models and an implementation
    Stage whose attempt recorded an override model its row does not name."""
    task_id = make_task(conn, make_project(conn, "staged"), state="done")
    stages = {}
    for ordinal, kind in enumerate(("test", "implementation"), start=1):
        stages[kind] = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id", (task_id, ordinal, kind)).fetchone()[0]
    first = make_attempt(conn, task_id, attempt_no=1, model_id="small-model",
                         tokens_in=1_500_000, tokens_out=0,
                         model_usage={"small-model": [1_000_000, 0],
                                      "ghost-model": [500_000, 0]},
                         started=ago(0.6), finished=ago(0.5))
    second = make_attempt(conn, task_id, attempt_no=2, model_id="small-model",
                          tokens_in=2_000_000, tokens_out=0,
                          model_usage={"tiny-model": {"tokens_in": 2_000_000,
                                                      "tokens_out": 0}},
                          started=ago(0.6), finished=ago(0.5))
    conn.execute("UPDATE attempts SET stage_id = %s WHERE id = %s",
                 (stages["test"], first))
    conn.execute("UPDATE attempts SET stage_id = %s WHERE id = %s",
                 (stages["implementation"], second))
    conn.commit()
    return task_id


def test_a_task_is_broken_down_by_stage_type_and_serving_model(conn, tmp_path):
    prices = prices_from(tmp_path, PRICES_YAML + TINY_MODEL)
    _staged(conn)

    (project,) = cost.period_breakdown(conn, prices, since=ago(7))
    (task,) = project["tasks"]

    assert [stage["stage"] for stage in task["stages"]] == ["test", "implementation"]
    test, implementation = task["stages"]
    assert [(m["model"], m["tokens_in"], m["unpriced_tokens"]) for m in test["models"]] == [
        ("ghost-model", 500_000, 500_000), ("small-model", 1_000_000, 0)]
    assert test["models"][1]["cost"] == {"USD": Decimal("0.2")}
    assert test["cost"] == {"USD": Decimal("0.2")} and test["unpriced_tokens"] == 500_000
    # The model that served, not the one the attempt row started with.
    assert [m["model"] for m in implementation["models"]] == ["tiny-model"]
    assert implementation["cost"] == {"USD": Decimal("20")}
    # A project names its models too, and everything adds up.
    assert [(m["model"], m["tokens_in"]) for m in project["models"]] == [
        ("ghost-model", 500_000), ("small-model", 1_000_000),
        ("tiny-model", 2_000_000)]
    assert task["cost"] == {"USD": Decimal("20.2")} == project["cost"]


def test_the_cost_route_carries_stages_and_models_as_decimal_strings(
        panel, conn, monkeypatch, tmp_path):
    price(monkeypatch, tmp_path, PRICES_YAML + TINY_MODEL)
    _staged(conn)
    port = panel.server_address[1]

    _, data = _get(port, "/api/cost", _login(port))

    (project,) = data["projects"]
    stage = project["tasks"][0]["stages"][1]
    assert stage["stage"] == "implementation"
    assert stage["models"] == [{"model": "tiny-model", "tokens_in": 2_000_000,
                                "tokens_out": 0, "unpriced_tokens": 0,
                                "cost": {"USD": "20"}}]
    assert project["models"][2]["cost"] == {"USD": "20"}


def test_the_metrics_route_prices_a_task_by_the_models_that_served_it(
        panel, conn, monkeypatch, tmp_path):
    """A Task row's cost is priced from each attempt's own per-model record: an
    attempt a project's settings put on another model is priced by that one."""
    price(monkeypatch, tmp_path, PRICES_YAML + TINY_MODEL)
    _staged(conn)
    port = panel.server_address[1]

    _, data = _get(port, "/api/metrics", _login(port))

    assert data["tasks"][0]["cost"] == {"USD": "20.2"}
    assert data["tasks"][0]["unpriced"] is True


# --- the Planner's own cost -------------------------------------------------------
#
# Found with the bmd comparison of 2026-12-09: the Planner spent 1,364,893 input
# and 132,713 output tokens and nothing booked them — the panel and the benchmark
# price Task attempts only. Its rows also said nothing about the prompt cache, so
# the one figure anyone could give (8.11 $) was an upper bound.

CACHE_PRICES = """\
models:
  cache-model:
    input_per_million: 4
    output_per_million: 20
    cache_read_per_million: 0.20
    cache_write_per_million: 5
    currency: USD
"""


def make_session(conn, project_id, title="plan") -> str:
    session = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, %s) RETURNING id",
        (project_id, title)).fetchone()[0]
    conn.commit()
    return str(session)


def make_step(conn, session, seq, *, model="cache-model", tokens_in=0, tokens_out=0,
              cache_read=None, cache_write=None, when=None) -> None:
    conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload, tokens_in, tokens_out,"
        " model_id, tokens_cache_read, tokens_cache_write, created_at)"
        " VALUES (%s::uuid, %s, 'assistant', '{}', %s, %s, %s, %s, %s, %s)",
        (session, seq, tokens_in, tokens_out, model, cache_read, cache_write,
         when or ago(0.5)))
    conn.commit()


def test_a_planner_step_is_priced_with_its_cache_share(conn, tmp_path):
    """One step, every kind of token: 100,000 uncached at 4, 800,000 read at
    0.20, 100,000 written at 5 and 50,000 out at 20 per million."""
    prices = prices_from(tmp_path, CACHE_PRICES)
    session = make_session(conn, make_project(conn))
    make_step(conn, session, 1, tokens_in=1_000_000, tokens_out=50_000,
              cache_read=800_000, cache_write=100_000)

    counted = cost.planner_period(conn, prices, since=ago(7))

    # 0.4 + 0.16 + 0.5 + 1.0
    assert counted["cost"] == {"USD": Decimal("2.06")}
    assert counted["tokens_in"] == 1_000_000 and counted["tokens_out"] == 50_000
    assert counted["unpriced_tokens"] == 0
    assert counted["upper_bound"] is False
    assert counted["steps"] == 1 and counted["sessions"] == 1


def test_a_step_recorded_without_a_cache_share_is_priced_uncached_and_said_so(
        conn, tmp_path):
    """A row written before the columns existed: every input token at the full
    price, and the total marked as the upper bound it is."""
    prices = prices_from(tmp_path, CACHE_PRICES)
    session = make_session(conn, make_project(conn))
    make_step(conn, session, 1, tokens_in=1_000_000, tokens_out=0)
    make_step(conn, session, 2, tokens_in=1_000_000, tokens_out=0,
              cache_read=1_000_000, cache_write=0)

    counted = cost.planner_period(conn, prices, since=ago(7))

    assert counted["cost"] == {"USD": Decimal("4.2")}
    assert counted["upper_bound"] is True


def test_the_planner_s_period_is_per_project_and_leaves_out_what_is_older(
        conn, tmp_path):
    prices = prices_from(tmp_path, CACHE_PRICES)
    first = make_session(conn, make_project(conn, "alpha"))
    second = make_session(conn, make_project(conn, "beta"))
    make_step(conn, first, 1, tokens_in=500_000, cache_read=0, cache_write=0)
    make_step(conn, first, 2, tokens_in=500_000, cache_read=0, cache_write=0,
              when=ago(30))
    make_step(conn, second, 1, tokens_in=250_000, cache_read=0, cache_write=0)
    make_step(conn, second, 2, model="ghost-model", tokens_in=70, tokens_out=30,
              cache_read=0, cache_write=0)

    counted = cost.planner_period(conn, prices, since=ago(7))

    assert counted["cost"] == {"USD": Decimal("3")}
    assert counted["unpriced_tokens"] == 100
    assert [(entry["project"], entry["cost"], entry["sessions"])
            for entry in counted["projects"]] == [
        ("alpha", {"USD": Decimal("2")}, 1), ("beta", {"USD": Decimal("1")}, 1)]


def test_one_session_s_cost_is_the_sum_of_its_steps(conn, tmp_path):
    prices = prices_from(tmp_path, CACHE_PRICES)
    project_id = make_project(conn)
    session, other = make_session(conn, project_id), make_session(conn, project_id)
    make_step(conn, session, 1, tokens_in=100_000, tokens_out=10_000,
              cache_read=90_000, cache_write=10_000)
    make_step(conn, session, 2, tokens_in=110_000, tokens_out=0,
              cache_read=100_000, cache_write=10_000)
    make_step(conn, other, 1, tokens_in=1_000_000, cache_read=0, cache_write=0)

    counted = cost.planner_session(conn, session, prices)

    # 0.018 + 0.05 + 0.2  and  0.02 + 0.05
    assert counted["cost"] == {"USD": Decimal("0.338")}
    assert counted["steps"] == 2 and counted["upper_bound"] is False


def test_the_cost_route_names_the_planner_beside_the_tasks(panel, conn, monkeypatch,
                                                           tmp_path):
    """The Task figures keep their place and their meaning; the Planner has a
    block of its own, so the two are never silently added."""
    price(monkeypatch, tmp_path, CACHE_PRICES)
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, model_id="cache-model",
                 tokens_in=1_000_000, tokens_out=0,
                 started=ago(0.6), finished=ago(0.5))
    session = make_session(conn, project_id)
    make_step(conn, session, 1, tokens_in=1_000_000, tokens_out=50_000,
              cache_read=800_000, cache_write=100_000)
    port = panel.server_address[1]

    status, data = _get(port, "/api/cost", _login(port))

    assert status == 200
    assert data["cost"] == {"USD": "4"}
    assert data["planner"]["cost"] == {"USD": "2.06"}
    assert data["planner"]["upper_bound"] is False
    assert data["planner"]["sessions"] == 1
    assert [(entry["project"], entry["cost"]) for entry in data["planner"]["projects"]] \
        == [("cost", {"USD": "2.06"})]


def test_the_benchmark_can_count_a_planner_session(conn, tmp_path):
    from scripts.bench import costs as bench_costs

    prices = prices_from(tmp_path, CACHE_PRICES)
    session = make_session(conn, make_project(conn))
    make_step(conn, session, 1, tokens_in=1_000_000, tokens_out=50_000,
              cache_read=800_000, cache_write=100_000)

    spent = bench_costs.planner_spent(conn, [session], prices)

    assert spent["usd"] == Decimal("2.06")
    assert spent["upper_bound"] is False and spent["unpriced"] == []

