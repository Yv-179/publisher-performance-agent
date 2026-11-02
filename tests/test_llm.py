"""Offline tests with a fake client. They never call the real API, so they cost nothing."""

from datetime import date
from types import SimpleNamespace

import anthropic
import pydantic
import pytest

from agent.analytics import analyze
from agent.llm import Usage, generate_all, generate_summary
from agent.summary import AmSummary, facts_by_account_manager, template_summary
from mock_api.main import load_rows

WEEK_END = date(2026, 11, 1)


class FakeClient:
    """Plays back a list of outcomes: an AmSummary, None for no parsed output, or an exception to raise."""

    def __init__(self, outcomes, stop_reason="end_turn"):
        self.outcomes = list(outcomes)
        self.stop_reason = stop_reason
        self.calls = []
        self.messages = self

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(
            parsed_output=outcome,
            stop_reason=self.stop_reason,
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
        )


def schema_error():
    try:
        AmSummary.model_validate({})
    except pydantic.ValidationError as error:
        return error


@pytest.fixture(scope="module")
def all_facts():
    return facts_by_account_manager(analyze(load_rows(), WEEK_END), WEEK_END)


@pytest.fixture(scope="module")
def facts(all_facts):
    return all_facts[0]


@pytest.fixture
def good(facts):
    return template_summary(facts)


@pytest.fixture
def bad(facts):
    return AmSummary(overview="Revenue fell -99.9%.", notes=[])


def test_valid_first_attempt_uses_one_call(facts, good):
    client = FakeClient([good])
    result = generate_summary(facts, client)
    assert result.source == "llm"
    assert result.summary == good
    assert len(client.calls) == 1


def test_invalid_attempt_retries_with_the_errors(facts, good, bad):
    client = FakeClient([bad, good])
    result = generate_summary(facts, client)
    assert result.source == "llm"
    assert len(client.calls) == 2
    retry_message = client.calls[1]["messages"][0]["content"]
    assert "failed validation" in retry_message
    assert "-99.9%" in retry_message


def test_first_attempt_does_not_mention_validation(facts, good):
    client = FakeClient([good])
    generate_summary(facts, client)
    assert "failed validation" not in client.calls[0]["messages"][0]["content"]


def test_two_invalid_attempts_fall_back_to_the_template(facts, bad):
    client = FakeClient([bad, bad])
    result = generate_summary(facts, client)
    assert result.source == "template"
    assert result.summary == template_summary(facts)
    assert result.errors != []
    assert len(client.calls) == 2


def test_refusal_is_a_failed_attempt(facts, good):
    client = FakeClient([good, good], stop_reason="refusal")
    result = generate_summary(facts, client)
    assert result.source == "template"
    assert "refusal" in result.errors[0]


def test_cut_off_response_is_a_failed_attempt(facts, good):
    result = generate_summary(facts, FakeClient([good, good], stop_reason="max_tokens"))
    assert result.source == "template"


def test_schema_mismatch_retries(facts, good):
    client = FakeClient([schema_error(), good])
    result = generate_summary(facts, client)
    assert result.source == "llm"
    assert len(client.calls) == 2


def test_api_error_goes_straight_to_the_template(facts):
    # The SDK already retried it, so a second attempt here would only delay the send.
    client = FakeClient([anthropic.APIConnectionError(request=None)])
    result = generate_summary(facts, client)
    assert result.source == "template"
    assert len(client.calls) == 1
    assert "APIConnectionError" in result.errors[0]


def test_usage_counts_every_attempt(facts, good, bad):
    result = generate_summary(facts, FakeClient([bad, good]))
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.calls) == (2000, 400, 2)


def test_request_has_the_model_schema_and_effort(facts, good):
    client = FakeClient([good])
    generate_summary(facts, client, model="claude-sonnet-5-5")
    call = client.calls[0]
    assert call["model"] == "claude-sonnet-5-5"
    assert call["output_format"] is AmSummary
    assert call["output_config"] == {"effort": "low"}


def test_cost_uses_the_model_price():
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    assert usage.cost_usd("claude-haiku-5-5") == pytest.approx(0.60)
    assert usage.cost_usd("claude-sonnet-5-5") == pytest.approx(12.00)
    assert usage.cost_usd("unknown-model") is None


def test_one_failed_am_does_not_stop_the_others(all_facts):
    outcomes = [anthropic.APIConnectionError(request=None)] + [template_summary(f) for f in all_facts[1:]]
    results = generate_all(all_facts, FakeClient(outcomes))
    assert [r.source for r in results] == ["template", "llm", "llm"]
