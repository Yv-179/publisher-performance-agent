"""Offline tests for the agent service. It runs against the in-process mock API and a fake LLM client."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent import main
from agent.main import app, last_complete_week_end
from agent.store import Store
from agent.summary import AmSummary, template_summary
from mock_api.main import API_KEY, app as mock_app

MONDAY = date(2026, 11, 2)
WEEK_END = date(2026, 11, 1)
ACCOUNT_MANAGERS = ["Dana Kessler", "Noa Regev", "Omer Tal"]


class FakeLlm:
    """Stands in for the Anthropic client. Answers with the template summary for the facts it was sent."""

    def __init__(self):
        self.summary = None  # Set to answer every request with this summary instead.
        self.calls = []
        self.messages = self

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        summary = self.summary or template_summary(json.loads(kwargs["messages"][0]["content"]))
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200)
        return SimpleNamespace(parsed_output=summary, stop_reason="end_turn", usage=usage)


def mock_api_client(key=API_KEY):
    return TestClient(mock_app, base_url="http://mock-api", headers={"X-API-Key": key})


@pytest.fixture
def llm():
    return FakeLlm()


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "agent.db")


@pytest.fixture
def client(store, llm):
    app.dependency_overrides.update({
        main.get_store: lambda: store,
        main.get_http_client: mock_api_client,
        main.get_llm_client: lambda: llm,
        main.get_today: lambda: MONDAY,
    })
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("today, expected", [
    (date(2026, 11, 2), date(2026, 11, 1)),  # Monday.
    (date(2026, 11, 7), date(2026, 11, 1)),  # Saturday.
    (date(2026, 11, 8), date(2026, 11, 1)),  # Sunday: the week that ends today isn't complete yet.
    (date(2026, 11, 9), date(2026, 11, 8)),
])
def test_last_complete_week_end(today, expected):
    assert last_complete_week_end(today) == expected


def test_today_comes_from_as_of_date_when_set(monkeypatch):
    monkeypatch.setenv("AS_OF_DATE", "2026-11-02")
    assert main.get_today() == MONDAY


@pytest.mark.parametrize("value", [None, ""])
def test_today_is_the_real_clock_without_as_of_date(monkeypatch, value):
    monkeypatch.delenv("AS_OF_DATE", raising=False)
    if value is not None:
        monkeypatch.setenv("AS_OF_DATE", value)  # Compose passes an empty string for a blank variable.
    assert main.get_today() == date.today()


def test_first_run_returns_one_message_per_account_manager(client, llm):
    response = client.post("/run")
    assert response.status_code == 200
    items = response.json()
    assert [item["account_manager"] for item in items] == ACCOUNT_MANAGERS
    assert [item["slack_channel"] for item in items] == ["#am-dana-kessler", "#am-noa-regev", "#am-omer-tal"]
    assert {item["source"] for item in items} == {"llm"}
    assert all(item["week_end"] == "2026-11-01" for item in items)
    assert all("week ending 2026-11-01" in item["message"] for item in items)
    assert len(llm.calls) == 3


def test_repeat_run_sends_nothing_even_if_the_first_send_failed(client, llm):
    # The caller never confirms a send. Claiming happens before sending, so a failed send is alerted, not retried here.
    assert len(client.post("/run").json()) == 3
    calls_after_first_run = len(llm.calls)
    assert client.post("/run").json() == []
    assert len(llm.calls) == calls_after_first_run


def test_only_unclaimed_account_managers_are_offered(client, store, llm):
    store.claim(WEEK_END, "Dana Kessler", "llm", 0, 0, 0.0)
    items = client.post("/run").json()
    assert [item["account_manager"] for item in items] == ["Noa Regev", "Omer Tal"]
    assert len(llm.calls) == 2


def test_llm_that_keeps_failing_validation_gives_the_template(client, llm):
    llm.summary = AmSummary(overview="Revenue fell -99.9%.", notes=[])
    items = client.post("/run").json()
    assert len(items) == 3
    assert {item["source"] for item in items} == {"template"}
    assert all("fixed template" in item["message"] for item in items)


def test_run_records_tokens_and_cost(client):
    client.post("/run")
    runs = client.get("/runs").json()
    assert [run["account_manager"] for run in runs] == ACCOUNT_MANAGERS
    assert all(run["status"] == "claimed" and run["input_tokens"] == 1000 and run["cost_usd"] > 0 for run in runs)


def test_approval_is_recorded_and_repeatable(client):
    client.post("/run")
    body = {"week_end": "2026-11-01", "account_manager": "Dana Kessler"}
    first = client.post("/approvals", json=body)
    assert first.status_code == 200
    assert first.json()["status"] == "approved"
    assert client.post("/approvals", json=body).json()["approved_at"] == first.json()["approved_at"]
    statuses = {run["account_manager"]: run["status"] for run in client.get("/runs").json()}
    assert statuses == {"Dana Kessler": "approved", "Noa Regev": "claimed", "Omer Tal": "claimed"}


def test_approval_without_a_claim_is_404(client):
    response = client.post("/approvals", json={"week_end": "2026-11-01", "account_manager": "Dana Kessler"})
    assert response.status_code == 404


def test_fetch_failure_is_502_and_claims_nothing(client, store, llm):
    app.dependency_overrides[main.get_http_client] = lambda: mock_api_client("wrong")
    response = client.post("/run")
    assert response.status_code == 502
    assert "401" in response.json()["detail"]
    assert store.claimed(WEEK_END) == set()
    assert llm.calls == []

    app.dependency_overrides[main.get_http_client] = mock_api_client  # The next run can still send everything.
    assert len(client.post("/run").json()) == 3


def test_a_week_with_no_data_is_an_error_not_a_quiet_success(client, store):
    app.dependency_overrides[main.get_today] = lambda: date(2026, 9, 7)
    response = client.post("/run")
    assert response.status_code == 502
    assert "no rows" in response.json()["detail"]
    assert store.runs() == []
