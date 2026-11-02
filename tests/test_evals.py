"""Offline tests of the eval harness with a fake client. They never call the real API, so they cost nothing."""

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from agent.summary import template_summary
from evals.run_evals import (
    attributions,
    grade,
    load_api_key,
    load_facts,
    mutation_cases,
    passed,
    regrade,
    run_case,
    run_mutations,
    wilson_interval,
)

MODEL = "claude-haiku-5-5"


class FakeClient:
    """Plays back a list of outcomes: an AmSummary to return, or an exception to raise."""

    def __init__(self, outcomes, served_model=MODEL):
        self.outcomes = list(outcomes)
        self.served_model = served_model
        self.messages = self

    def parse(self, **kwargs):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(
            model=self.served_model,
            parsed_output=outcome,
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
        )


@pytest.fixture(scope="module")
def all_facts():
    return load_facts()


@pytest.fixture(scope="module")
def dana(all_facts):
    return next(facts for facts in all_facts if facts["account_manager"] == "Dana Kessler")


def api_error():
    return anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.test"))


def test_every_mutation_case_behaves(all_facts):
    assert run_mutations(all_facts)


def test_the_wrong_metric_cases_really_pass_the_validator(all_facts):
    for _, summary, facts, expected in mutation_cases(all_facts):
        if expected == "metric":
            assert grade(summary, facts)["validator_errors"] == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Revenue is -40.7% and -21.3% week over week.", [("-40.7%", {"revenue_per_day"}), ("-21.3%", {"revenue_per_day"})]),
        ("Traffic held at 3,032,331 requests a day.", [("3,032,331", {"requests_per_day"})]),
        ("Fill rate held and eCPM is -20.0%.", [("-20.0%", {"ecpm"})]),
        ("Revenue is -40.7%, while requests_per_day is -2.1%.", [("-40.7%", {"revenue_per_day"}), ("-2.1%", {"requests_per_day"})]),
        ("Revenue is -40.7%. It was -21.3% before.", [("-40.7%", {"revenue_per_day"}), ("-21.3%", set())]),
        ("Ask whether it can be backfilled for -40.7%.", [("-40.7%", set())]),
    ],
)
def test_attribution(text, expected):
    assert list(attributions(text)) == expected


def test_raw_field_names_are_reported_without_failing_the_case(dana):
    summary = template_summary(dana)
    summary.notes[0].summary = "Revenue is -40.7%, while requests_per_day is only -2.1%."
    graded = grade(summary, dana)
    assert graded["raw_fields"] == ["requests_per_day"]
    assert graded["validator_errors"] == graded["wrong_metric"] == []


def test_wording_problems_are_reported_without_failing_the_case(dana):
    summary = template_summary(dana)
    summary.notes[0].summary = (
        "Revenue fell -40.7%, driven by fill rate. Due to demand, fill rate is -20.0%. "
        "Traffic is -2.1%, which may be due to demand."
    )
    graded = grade(summary, dana)
    assert graded["double_negatives"] == ["Revenue fell -40.7%, driven by fill rate."]
    assert graded["stated_causes"] == ["Revenue fell -40.7%, driven by fill rate. Due to demand, fill rate is -20.0%."]
    assert graded["validator_errors"] == graded["wrong_metric"] == []


def test_first_attempt_pass(dana):
    row = run_case(FakeClient([template_summary(dana)]), dana, MODEL, 0)
    assert passed(row)
    assert row["calls"] == 1
    assert row["cost_usd"] > 0


def test_retry_is_recorded_with_the_first_attempts_errors(dana):
    bad = template_summary(dana)
    bad.notes.pop(0)
    row = run_case(FakeClient([bad, template_summary(dana)]), dana, MODEL, 0)
    assert passed(row)
    assert row["calls"] == 2
    assert "pub_003: note is missing" in row["attempts"][0]["errors"]


def test_fallback_is_never_a_pass(dana):
    bad = template_summary(dana)
    bad.notes.pop(0)
    row = run_case(FakeClient([bad, bad]), dana, MODEL, 0)
    assert row["source"] == "template"
    assert row["validator_errors"] == []
    assert not passed(row)


def test_an_api_error_is_not_graded_as_a_model_failure(dana):
    row = run_case(FakeClient([api_error()]), dana, MODEL, 0)
    assert row["harness_errors"] == ["APIConnectionError"]


def test_another_model_answering_is_a_harness_error(dana):
    row = run_case(FakeClient([template_summary(dana)], served_model="claude-opus-5-5"), dana, MODEL, 0)
    assert row["harness_errors"] == ["served by claude-opus-5-5"]


def test_regrade_uses_the_saved_summary(dana, all_facts, tmp_path):
    row = run_case(FakeClient([template_summary(dana)]), dana, MODEL, 0)
    row["summary"]["notes"][0]["summary"] = "Revenue is -40.7%, and eCPM is -20.0%."
    saved = tmp_path / "run.jsonl"
    saved.write_text(json.dumps(row) + "\n")
    assert regrade(saved, all_facts)[0]["wrong_metric"] != []


def test_wilson_interval_stays_below_one_at_a_perfect_score():
    low, high = wilson_interval(15, 15)
    assert 0.79 < low < 0.81
    assert high == pytest.approx(1.0)


def test_api_key_is_parsed_with_a_space_and_blank_lines(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("\nOTHER=1\nANTHROPIC_API_KEY= abc\n")
    assert load_api_key(env_file) == "abc"
    assert load_api_key(tmp_path / "missing") is None
