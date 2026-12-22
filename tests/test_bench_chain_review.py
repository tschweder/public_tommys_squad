"""tests/test_bench_chain_review.py — the blind review of a Chain's End States by a model that is no Arm.

What is proved here, with no model, no network and no deployment:

- **The suite names its review file**, which holds the review prompt, its
  criteria and its Prepared Statements; the loader checks its shape, and the
  harness reads them from there. The file here is invented.
- **The reviewer sees the changes, not whole trees**: for every Arm the
  changes of its End State against the seed and the documentation as it
  stands there, the seed once, under labels drawn from a seed number, and in
  two passes with a different order. The key lies beside the material and in
  no prompt.
- **The reviewer is named in a file like an Arm**, reached through an
  OpenAI-compatible provider, and is no model of an Arm it reviews.
- **The prompt's size is counted before the call**, and a call above the size
  the command is given is refused before anything is spent.
- **The call is guarded and counted by the Money Guard**, its request and its
  answer are stored in the run, and a pass is asked once: again only with the
  reason of the person who runs it.
- **An answer that does not parse is stored as it came and scored as
  nothing**; `review-score` sums each Arm's marks through the key, per pass and
  together, and the report shows both passes side by side with the reviewer's
  model and the prompt's hash and size.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _bench_invented as invented  # noqa: E402
from agentctl.agent import model  # noqa: E402
from scripts.bench import drive, money, orders, record, report, review  # noqa: E402

REVIEW_FILE = {
    "prompt": "You read the End States of an invented chain.\n",
    "criteria": [{"id": "clarity", "text": "Is the code easy to read?"},
                 {"id": "tests", "text": "Do the tests hold what was asked?"}],
    "statements": [{"id": "s1", "text": "The unit says that `save` writes a file."},
                   {"id": "s2", "text": "The model maps the package to one container."}],
}
REVIEWER = {"name": "a-reviewer", "provider": "openrouter",
            "model": "some-maker/a-review-model", "api_key_env": "REVIEW_API_KEY",
            "max_output": 20000, "reasoning": "high", "max_usd": "2.00"}
SQUAD = {"name": "all-cheap", "kind": "squad", "shape": "all-cheap",
         "cheap": {"provider": "openrouter", "model": "a-cheap-model"}}
ALONE = {"name": "alone", "kind": "claude-code", "model": "a-strong-model",
         "image": "an-image:1", "max_usd": "3.00"}


def _with_review(document):
    document["review"] = "review.yaml"


def a_suite(root, edit=_with_review, content=None):
    return invented.load(
        root, edit, add={"review.yaml": yaml.safe_dump(
            REVIEW_FILE if content is None else content, sort_keys=False)})


@pytest.fixture
def suite(tmp_path):
    return a_suite(tmp_path / "suites")


def _ends(suite, tmp_path, names=("arm-one", "arm-two", "arm-three")) -> dict:
    """Three End States: the chain solved, the chain solved and one file
    changed more, and the seed with a third format only."""
    links = invented.solved_links(suite, tmp_path / "links")
    last = max(links)
    ends = {}
    for number, name in enumerate(names):
        tree = tmp_path / "ends" / name
        review._copy(links[last], tree)
        if number == 1:
            (tree / "tally" / "extra.py").write_text("ANSWER = 42\n")
            (tree / "docs" / "units" / "tally.md").write_text(
                (tree / "docs" / "units" / "tally.md").read_text() + "\nA line more.\n")
        if number == 2:
            (tree / "tally" / "store.py").unlink()
        ends[name] = {"tree": tree, "run": f"run-{name}", "link": last,
                      "models": [f"model-of-{name}"]}
    return ends


def _seed(suite):
    return orders.seed_files(suite.project(invented.CHAIN))


def _prepared(suite, tmp_path, *, seed=7, names=("arm-one", "arm-two", "arm-three")):
    out = tmp_path / "chain-review"
    key = review.prepare_chain(review.read_spec(suite.review), _seed(suite),
                               _ends(suite, tmp_path, names), out, seed=seed,
                               spec_file=suite.review)
    return out, key


# --- the suite's review file -----------------------------------------------------------------


def test_the_suite_names_its_review_file_and_the_harness_reads_it_from_there(suite):
    assert suite.review == suite.directory / "review.yaml"
    spec = review.read_spec(suite.review)
    assert spec["prompt"] == REVIEW_FILE["prompt"]
    assert [item["id"] for item in spec["criteria"]] == ["clarity", "tests"]
    assert [item["id"] for item in spec["statements"]] == ["s1", "s2"]


def test_a_suite_without_a_review_file_keeps_the_old_review_alone(tmp_path):
    plain = invented.load(tmp_path / "suites")
    assert plain.review is None
    assert plain.review_prompt.is_file(), "the old review prompt is still read"


@pytest.mark.parametrize("content, said", [
    ({**REVIEW_FILE, "statements": []}, "Prepared Statement"),
    ({key: value for key, value in REVIEW_FILE.items() if key != "criteria"},
     "criteria"),
    ({**REVIEW_FILE, "prompt": " "}, "prompt"),
    ({**REVIEW_FILE, "criteria": [{"id": "clarity", "text": "a"},
                                  {"id": "clarity", "text": "b"}]}, "twice"),
    ({**REVIEW_FILE, "criteria": [{"id": "Not An Id", "text": "a"}]}, "Not An Id"),
    ({**REVIEW_FILE, "weights": {"clarity": 2}}, "weights"),
    ({**REVIEW_FILE, "statements": [{"id": "s1"}]}, "text"),
])
def test_a_review_file_of_another_shape_is_refused_when_the_suite_is_loaded(
        tmp_path, content, said):
    with pytest.raises(orders.SuiteError, match=said):
        a_suite(tmp_path / "suites", content=content)


def test_a_review_file_outside_the_suite_is_refused(tmp_path):
    def outside(document):
        document["review"] = "../review.yaml"

    with pytest.raises(orders.SuiteError, match="review"):
        a_suite(tmp_path / "suites", edit=outside)


# --- what the reviewer is shown ----------------------------------------------------------------


def test_the_reviewer_sees_the_changes_the_seed_once_and_the_documentation(suite, tmp_path):
    out, key = _prepared(suite, tmp_path)
    seed = _seed(suite)
    for number in review.PASSES:
        messages = json.loads((out / f"pass-{number}.prompt.json").read_text())
        text = "\n".join(message["content"] for message in messages)
        # The suite's prompt, its criteria and its Prepared Statements.
        assert REVIEW_FILE["prompt"].strip() in text
        for item in REVIEW_FILE["criteria"] + REVIEW_FILE["statements"]:
            assert item["id"] in text and item["text"] in text
        # The seed once: each of its files is shown in one place.
        for path in seed:
            assert text.count(f"=== seed file: {path} ===") == 1, path
        labels = key["passes"][str(number)]
        assert sorted(labels) == ["E1", "E2", "E3"]
        for label, arm in labels.items():
            section = text.split(f"### End State {label}\n", 1)[1].split(
                "### End State", 1)[0]
            # The changes against the seed, never the whole tree: the second
            # End State's own file is a change, the store the third removed is
            # one too, and a file no End State changed is not shown again.
            assert "--- seed/tally/store.py" in section
            assert "seed/DECISIONS.md" not in section
            if arm == "arm-two":
                assert "+++ end/tally/extra.py" in section and "+ANSWER = 42" in section
                assert "+A line more." in section
            if arm == "arm-three":
                assert "+++ end/tally/store.py" in section and "(removed)" in section
            # The documentation as it stands at that End State, whole.
            assert f"=== documentation at {label}: {invented.UNIT} ===" in section
            assert f"=== documentation at {label}: {invented.MODEL} ===" in section
        # No name of an Arm or a run reaches the reviewer.
        for arm in ("arm-one", "arm-two", "arm-three"):
            assert arm not in text, arm
    assert sorted(path.name for path in out.iterdir()) == [
        "key.json", "pass-1.prompt.json", "pass-2.prompt.json", "review.yaml"]
    assert json.loads((out / "key.json").read_text()) == key
    assert key["arms"]["arm-one"] == {"run": "run-arm-one", "link": 4,
                                      "models": ["model-of-arm-one"]}


def test_two_passes_show_the_end_states_in_a_different_order_drawn_from_the_seed(
        suite, tmp_path):
    _, key = _prepared(suite, tmp_path)
    first, second = key["passes"]["1"], key["passes"]["2"]
    assert set(first.values()) == set(second.values()) == {
        "arm-one", "arm-two", "arm-three"}
    order = [first[label] for label in sorted(first)]
    assert [second[label] for label in sorted(second)] == order[::-1], (
        "the second pass shows the End States in the reverse order of the first")
    _, again = _prepared(suite, tmp_path / "again")
    assert again["passes"] == key["passes"], "the same seed, the same order"
    orders_seen = {tuple(_prepared(suite, tmp_path / f"s{seed}", seed=seed)[1]
                         ["passes"]["1"].values()) for seed in range(1, 12)}
    assert len(orders_seen) > 1, "the order depends on the seed"


def test_a_review_of_the_chain_needs_two_end_states_and_is_prepared_once(suite, tmp_path):
    with pytest.raises(review.Refused, match="two End States"):
        _prepared(suite, tmp_path, names=("arm-one",))
    out, _ = _prepared(suite, tmp_path / "once")
    with pytest.raises(review.Refused, match="prepared once"):
        review.prepare_chain(review.read_spec(suite.review), _seed(suite),
                             _ends(suite, tmp_path / "x"), out, seed=7,
                             spec_file=suite.review)


def test_a_link_in_an_end_state_is_not_followed_into_the_material(suite, tmp_path):
    secret = tmp_path / "providers.env"
    secret.write_text("A_SECRET=1\n")
    ends = _ends(suite, tmp_path)
    (ends["arm-one"]["tree"] / "leak.txt").symlink_to(secret)
    out = tmp_path / "chain-review"
    review.prepare_chain(review.read_spec(suite.review), _seed(suite), ends, out,
                         seed=3, spec_file=suite.review)
    for number in review.PASSES:
        text = (out / f"pass-{number}.prompt.json").read_text()
        assert "A_SECRET" not in text and "leak.txt" not in text


# --- the reviewer --------------------------------------------------------------------------


@pytest.mark.parametrize("change, said", [
    ({"max_usd": None}, "max_usd"),
    ({"max_output": None}, "max_output"),
    ({"model": " "}, "model"),
    ({"api_key_env": "sk-or-v1-a-key"}, "name of a variable"),
    ({"temperature_x": 1}, "temperature_x"),
    ({"provider": "anthropic-native"}, "OpenAI-compatible"),
    ({"provider": "no-such-provider"}, "no-such-provider"),
    ({"reasoning": "loud"}, "reasoning"),
])
def test_a_reviewer_that_cannot_be_asked_as_written_is_refused(change, said):
    raw = {**REVIEWER, **change}
    raw = {key: value for key, value in raw.items() if value is not None}
    with pytest.raises(review.Refused, match=said):
        review.reviewer_of(raw)


def test_the_reviewer_is_read_through_the_products_own_endpoint_settings():
    reviewer = review.reviewer_of(dict(REVIEWER))
    endpoint = review.endpoint_of(reviewer)
    assert endpoint.provider.api == "openai-chat"
    assert endpoint.model == REVIEWER["model"] and endpoint.max_output == 20000
    assert endpoint.api_key_env == "REVIEW_API_KEY" and endpoint.reasoning == "high"
    assert reviewer["max_usd"] == "2.00"


# --- the call ----------------------------------------------------------------------------------


class Guard:
    """The Money Guard of an open step whose key figure rises by what a call
    cost: ``costs`` are the figures it reads, one after the other."""

    def __init__(self, room="5.00", costs=("1.00", "2.25")):
        self.asked, self.room, self.costs = [], room, list(costs)

    def allow(self, kind, **where):
        self.asked.append(("allow", kind))

    def room_for_session(self, kinds=("claude-code",)):
        self.asked.append(("room", tuple(kinds)))
        if self.room is None:
            raise money.Refused("no cap of the open step counts the key")
        return Decimal(self.room)

    def check(self, when, **where):
        self.asked.append(("check", when))
        figure = self.costs.pop(0) if self.costs else "9.99"
        return {"stopped": False, "spent": {"openrouter": Decimal(figure)}}


class Send:
    def __init__(self, content="{}", error=None):
        self.calls, self.content, self.error = [], content, error

    def __call__(self, messages, endpoint):
        self.calls.append({"messages": messages, "endpoint": endpoint})
        if self.error is not None:
            raise self.error
        return model.Reply(content=self.content, tool_calls=[], tokens_in=123456,
                           tokens_out=7890, finish_reason="stop",
                           reasoning="I read it all.")


def _answer(key, number, *, marks=None, verdicts=None) -> str:
    """A well-formed answer to one pass: every End State marked on every
    criterion and judged on every statement, each with its sentence."""
    answer = {}
    for label, arm in key["passes"][str(number)].items():
        given = (marks or {}).get(arm, {"clarity": 3, "tests": 4})
        judged = (verdicts or {}).get(arm, {"s1": "agrees", "s2": "disagrees"})
        answer[label] = {
            "marks": {criterion: {"mark": mark, "reason": f"{criterion} reads so."}
                      for criterion, mark in given.items()},
            "statements": {statement: {"verdict": verdict, "reason": "As written."}
                           for statement, verdict in judged.items()}}
    return json.dumps(answer)


def test_the_prompts_size_is_counted_before_the_call_and_a_larger_one_is_refused(
        suite, tmp_path):
    out, _ = _prepared(suite, tmp_path)
    send, guard = Send(), Guard()
    size = review.size_of(json.loads((out / "pass-1.prompt.json").read_text()))
    assert size["tokens_estimate"] > 100 and len(size["sha256"]) == 64
    with pytest.raises(review.Refused, match=f"{size['tokens_estimate']}.*100"):
        review.ask_pass(out, 1, review.reviewer_of(dict(REVIEWER)), guard=guard,
                   post=send, max_tokens=100)
    assert send.calls == [] and guard.asked == [], "refused before it spends"
    assert not (out / "pass-1.request.json").exists()


def test_the_call_is_guarded_counted_and_its_request_and_answer_are_stored(
        suite, tmp_path):
    out, key = _prepared(suite, tmp_path)
    content = "```json\n" + _answer(key, 1) + "\n```\n"
    send, guard = Send(content), Guard()
    found = review.ask_pass(out, 1, review.reviewer_of(dict(REVIEWER)), guard=guard,
                       post=send, max_tokens=10_000_000, clock=lambda: 50.0)
    assert guard.asked == [("allow", "order"),
                           ("room", ("openrouter-key", "openrouter-credits")),
                           ("check", "before-review"), ("check", "after-review")]
    sent = send.calls[0]
    assert sent["messages"] == json.loads((out / "pass-1.prompt.json").read_text())
    assert sent["endpoint"].model == REVIEWER["model"]
    request = json.loads((out / "pass-1.request.json").read_text())
    assert request["messages"] == sent["messages"]
    assert request["prompt"] == review.size_of(sent["messages"])
    assert "REVIEW_API_KEY" in json.dumps(request), "the key by its name"
    assert (out / "pass-1.answer.txt").read_text() == content, "as it came"
    assert (out / "pass-1.reasoning.txt").read_text() == "I read it all."
    call = json.loads((out / "pass-1.call.json").read_text())
    assert call == found
    assert call["reviewer"]["model"] == REVIEWER["model"]
    assert call["reviewer"]["provider"] == "openrouter"
    assert call["tokens_in"] == 123456 and call["tokens_out"] == 7890
    assert call["key_rise"] == {"openrouter": "1.25"}
    assert call["prompt"] == request["prompt"]


def test_a_call_that_may_spend_more_than_the_cap_has_left_is_not_made(suite, tmp_path):
    out, _ = _prepared(suite, tmp_path)
    reviewer = review.reviewer_of(dict(REVIEWER))
    for room, said in (("1.99", r"2\.00 USD.*1\.99 USD"), (None, "counts the key")):
        send = Send()
        with pytest.raises(money.Refused, match=said):
            review.ask_pass(out, 1, reviewer, guard=Guard(room=room), post=send,
                       max_tokens=10_000_000)
        assert send.calls == []
    assert not (out / "pass-1.call.json").exists()


def test_a_reviewer_that_is_a_model_of_an_arm_it_reviews_is_refused(suite, tmp_path):
    out, _ = _prepared(suite, tmp_path)
    send = Send()
    with pytest.raises(review.Refused, match="no Arm"):
        review.ask_pass(out, 1, review.reviewer_of({**REVIEWER, "model": "model-of-arm-two"}),
                   guard=Guard(), post=send, max_tokens=10_000_000)
    assert send.calls == []


def test_a_pass_is_asked_once_and_again_only_with_a_reason(suite, tmp_path):
    out, _ = _prepared(suite, tmp_path)
    reviewer = review.reviewer_of(dict(REVIEWER))
    review.ask_pass(out, 1, reviewer, guard=Guard(), post=Send("not json"),
               max_tokens=10_000_000)
    send = Send("{}")
    with pytest.raises(review.Refused, match="asked already"):
        review.ask_pass(out, 1, reviewer, guard=Guard(), post=send, max_tokens=10_000_000)
    assert send.calls == []
    found = review.ask_pass(out, 1, reviewer, guard=Guard(), post=send,
                       max_tokens=10_000_000, again="The provider cut the answer off.")
    assert found["again"] == "The provider cut the answer off."
    assert (out / "pass-1.attempt-1.answer.txt").read_text() == "not json"
    assert (out / "pass-1.answer.txt").read_text() == "{}"
    review.ask_pass(out, 2, reviewer, guard=Guard(), post=Send(), max_tokens=10_000_000)
    with pytest.raises(review.Refused, match="pass"):
        review.ask_pass(out, 3, reviewer, guard=Guard(), post=Send(), max_tokens=10_000_000)


def test_a_call_the_endpoint_answered_with_an_error_is_stored_and_scores_nothing(
        suite, tmp_path):
    out, _ = _prepared(suite, tmp_path)
    error = model.EndpointError("HTTP 400: the request was refused")
    guard = Guard()
    found = review.ask_pass(out, 1, review.reviewer_of(dict(REVIEWER)), guard=guard,
                       post=Send(error=error), max_tokens=10_000_000)
    assert "HTTP 400" in found["error"]
    assert ("check", "after-review") in guard.asked, "counted all the same"
    assert not (out / "pass-1.answer.txt").exists()
    scored = review.score_chain(out)
    assert scored["passes"]["1"]["scored"] is False
    assert "HTTP 400" in scored["passes"]["1"]["why"]


# --- the score ---------------------------------------------------------------------------------


def test_the_marks_are_summed_through_the_key_per_pass_and_together(suite, tmp_path):
    out, key = _prepared(suite, tmp_path)
    reviewer = review.reviewer_of(dict(REVIEWER))
    review.ask_pass(out, 1, reviewer, guard=Guard(), max_tokens=10_000_000, post=Send(
        _answer(key, 1, marks={"arm-one": {"clarity": 5, "tests": 4},
                               "arm-two": {"clarity": 2, "tests": 1}},
                verdicts={"arm-three": {"s1": "disagrees", "s2": "disagrees"}})))
    review.ask_pass(out, 2, reviewer, guard=Guard(), max_tokens=10_000_000, post=Send(
        _answer(key, 2, marks={"arm-one": {"clarity": 4, "tests": 4}})))
    scored = review.score_chain(out)
    assert scored["max_points"] == 2 * 5
    assert scored["criteria"] == ["clarity", "tests"]
    assert scored["statements"] == ["s1", "s2"]
    one, two = scored["passes"]["1"], scored["passes"]["2"]
    assert one["scored"] and two["scored"]
    assert one["arms"]["arm-one"]["points"] == 9
    assert two["arms"]["arm-one"]["points"] == 8
    assert one["arms"]["arm-two"]["points"] == 3
    assert two["arms"]["arm-two"]["points"] == 7
    assert one["arms"]["arm-three"]["statements"] == {"s1": "disagrees",
                                                      "s2": "disagrees"}
    assert one["arms"]["arm-one"]["agrees"] == 1
    assert one["arms"]["arm-three"]["agrees"] == 0
    assert scored["arms"]["arm-one"] == {"points": {"1": 9, "2": 8}, "together": 17,
                                       "agrees": {"1": 1, "2": 1}, "agrees_together": 2}
    assert scored["arms"]["arm-three"]["agrees_together"] == 1
    assert one["reviewer"]["model"] == REVIEWER["model"]
    assert one["prompt"]["sha256"] != two["prompt"]["sha256"], "another order"
    assert one["prompt"]["tokens_estimate"] > 0


@pytest.mark.parametrize("change", [
    lambda answer: answer["E1"]["marks"]["clarity"].update(mark=6),
    lambda answer: answer["E2"]["marks"].pop("tests"),
    lambda answer: answer.pop("E3"),
    lambda answer: answer["E1"]["statements"]["s2"].update(verdict="maybe"),
    lambda answer: answer["E1"]["statements"].pop("s1"),
    lambda answer: answer["E2"]["marks"]["clarity"].update(reason=""),
    lambda answer: answer["E2"]["marks"]["clarity"].update(mark=True),
])
def test_an_answer_that_does_not_fit_scores_its_pass_as_nothing(suite, tmp_path, change):
    out, key = _prepared(suite, tmp_path)
    answer = json.loads(_answer(key, 1))
    change(answer)
    content = json.dumps(answer)
    review.ask_pass(out, 1, review.reviewer_of(dict(REVIEWER)), guard=Guard(),
               post=Send(content), max_tokens=10_000_000)
    scored = review.score_chain(out)
    assert scored["passes"]["1"]["scored"] is False and scored["passes"]["1"]["why"]
    assert (out / "pass-1.answer.txt").read_text() == content, "never repaired"
    assert scored["passes"]["2"] == {"scored": False, "why": "not asked"}
    assert scored["arms"]["arm-one"]["together"] == 0


def test_text_around_the_answer_is_not_cut_away(suite, tmp_path):
    out, key = _prepared(suite, tmp_path)
    content = "Here is my review:\n" + _answer(key, 1)
    review.ask_pass(out, 1, review.reviewer_of(dict(REVIEWER)), guard=Guard(),
               post=Send(content), max_tokens=10_000_000)
    assert review.score_chain(out)["passes"]["1"]["scored"] is False


# --- through the commands ----------------------------------------------------------------------


@pytest.fixture
def driven(tmp_path, monkeypatch):
    found = a_suite(tmp_path / "suites")
    monkeypatch.setattr(drive.orders, "load", lambda name: found)
    return found


def _a_run(root, suite, arm, run_id) -> record.Run:
    return record.create(
        root, run_id=run_id, suite=suite.name, arm=dict(arm),
        projects={invented.CHAIN: {"slug": f"x-{run_id}", "owner": "bench",
                                   "repo": f"x-{run_id}"}},
        clock=lambda: 0.0, chain_only=True)


def _graded(run, number, commit=None):
    run.grades.mkdir(exist_ok=True)
    run.grade_file(invented.CHAIN, number).write_text(json.dumps(
        {"graded": {"start": False, "commit": commit, "links": [], "merges": 1}}))


def test_the_commands_prepare_ask_and_score_the_review_of_the_chain(
        driven, tmp_path, monkeypatch, capsys):
    suite = driven
    links = invented.solved_links(suite, tmp_path / "links")
    # A coding agent alone: the tree of its last graded link, as it was stored.
    alone = _a_run(tmp_path, suite, ALONE, "cc1")
    for number in (1, 2, 3):
        review._copy(links[number], alone.link_tree(invented.CHAIN, number))
        _graded(alone, number)
    # A squad: its default branch at the commit its last graded link was
    # graded at, cloned as the owner.
    squad = _a_run(tmp_path, suite, SQUAD, "sq1")
    for number in (1, 2, 3, 4):
        _graded(squad, number, commit=f"{number:040x}")
    exported = []

    def squad_tree(run, key, work):
        def tree(dest, link=None, commit=None):
            exported.append((run.run_id, link, commit))
            review._copy(links[4], Path(dest))
            return Path(dest), commit
        return tree

    monkeypatch.setattr(drive, "_squad_tree", squad_tree)
    common = ["--results", str(tmp_path)]
    assert drive.main(["review-prepare", "--chain", "--run", "sq1", "--beside", "cc1",
                       "--seed", "5", *common]) == 0, capsys.readouterr().err
    assert exported == [("sq1", 4, f"{4:040x}")]
    out = squad.chain_review
    key = json.loads((out / "key.json").read_text())
    assert key["arms"]["all-cheap"]["link"] == 4 and key["arms"]["alone"]["link"] == 3
    assert key["arms"]["all-cheap"]["models"] == ["a-cheap-model"]
    assert key["arms"]["alone"]["models"] == ["a-strong-model"]
    said = capsys.readouterr().out
    assert "pass 1" in said and "tokens" in said and "sha256" in said

    reviewer_file = tmp_path / "reviewer.yaml"
    reviewer_file.write_text(yaml.safe_dump(REVIEWER))
    guard, sent = Guard(costs=("0", "1.10", "1.10", "2.30")), []

    def send(messages, endpoint):
        sent.append(messages)
        number = len(sent)
        return Send(_answer(key, number))(messages, endpoint)

    monkeypatch.setattr(drive, "guard_of", lambda run: guard)
    monkeypatch.setattr(drive, "_review_send", lambda reviewer: send)
    ask = ["review-ask", "--run", "sq1", "--reviewer", str(reviewer_file), *common]
    assert drive.main([*ask, "--pass", "1", "--max-tokens", "10"]) == 2
    assert "is refused before it is sent" in capsys.readouterr().err and sent == []
    for number in ("1", "2"):
        assert drive.main([*ask, "--pass", number, "--max-tokens", "10000000"]) == 0, (
            capsys.readouterr().err)
    assert drive.main(["review-score", "--chain", "--run", "sq1", *common]) == 0
    scored = json.loads((out / "scores.json").read_text())
    assert scored["arms"]["alone"]["together"] == 14

    # The report shows both passes side by side, the reviewer's model as the
    # run's files record it, and what it was told.
    doc = report.run_document(suite, [], generated_at="2026-12-22T12:00:00Z",
                              chain_review=scored)
    text = report.run_markdown(doc)
    assert "## Blind review of the Chain" in text
    assert "| Arm | Pass 1 | Pass 2 | Together |" in text
    assert "| alone | 7 of 10 | 7 of 10 | 14 of 20 |" in text
    assert REVIEWER["model"] in text
    for number in ("1", "2"):
        prompt = scored["passes"][number]["prompt"]
        assert prompt["sha256"] in text and str(prompt["tokens_estimate"]) in text
    assert "| s1 |" in text


def test_the_old_review_takes_one_run_beside_it_and_the_review_of_the_chain_a_file(
        driven, tmp_path, capsys):
    suite = driven
    first = _a_run(tmp_path, suite, {**ALONE, "name": "one"}, "c1")
    _a_run(tmp_path, suite, {**ALONE, "name": "two"}, "c2")
    _a_run(tmp_path, suite, {**ALONE, "name": "three"}, "c3")
    common = ["--seed", "5", "--results", str(tmp_path)]
    assert drive.main(["review-prepare", "--run", "c1", "--beside", "c2",
                       "--beside", "c3", *common]) == 2
    assert "one run beside it" in capsys.readouterr().err
    assert not first.review.exists()
    # A run whose last graded link has no stored tree cannot be reviewed.
    assert drive.main(["review-prepare", "--chain", "--run", "c1", "--beside", "c2",
                       *common]) == 2
    assert "no graded link" in capsys.readouterr().err
    assert not first.chain_review.exists()


def test_the_reviewers_key_is_read_before_anything_is_asked(tmp_path, monkeypatch):
    """The key is read from the environment or from the file the reviewer's
    file names, as the Money Guard reads a key; a key that cannot be read
    refuses the call before it spends, and no value is printed."""
    monkeypatch.delenv("REVIEW_API_KEY", raising=False)
    keys = tmp_path / "providers.env"
    keys.write_text("OTHER_API_KEY=x\n")
    reviewer = review.reviewer_of({**REVIEWER, "env_file": str(keys)})
    with pytest.raises(money.Refused, match="REVIEW_API_KEY is not set"):
        drive._review_send(reviewer)
    keys.write_text("REVIEW_API_KEY=sk-review-secret\n")
    sent = []

    class Client:
        def __init__(self, settings, timeout):
            assert timeout == review.REQUEST_TIMEOUT

        def chat(self, messages, tools, *, endpoint):
            import os

            sent.append((messages, tools, os.environ.get("REVIEW_API_KEY")))
            return "a reply"

    monkeypatch.setattr(model, "ModelClient", Client)
    send = drive._review_send(reviewer)
    assert send([{"role": "user", "content": "x"}], review.endpoint_of(reviewer)) == (
        "a reply")
    assert sent == [([{"role": "user", "content": "x"}], [], "sk-review-secret")]
    with pytest.raises(review.Refused, match="env_file"):
        review.reviewer_of({**REVIEWER, "env_file": ""})
