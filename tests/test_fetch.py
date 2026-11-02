"""Offline tests for fetch retries. A fake transport plays back responses and sleep is recorded, never waited."""

from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from agent.fetch import MAX_DELAY_SECONDS, FetchError, fetch_rows
from mock_api.main import API_KEY, app as mock_app

START, END = date(2026, 10, 12), date(2026, 11, 1)
ROWS = [{"date": "2026-11-01", "publisher_id": "pub_001"}]


class FakeApi:
    """Plays back outcomes in order: a status code, a (status, headers) pair, a Response or an exception to raise."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.sleeps = []
        transport = httpx.MockTransport(self.handle)
        self.client = httpx.Client(base_url="http://api", transport=transport, headers={"X-API-Key": "k"})

    def handle(self, request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, httpx.Response):
            return outcome
        status, headers = outcome if isinstance(outcome, tuple) else (outcome, {})
        body = {"count": len(ROWS), "rows": ROWS} if status == 200 else {"detail": "error"}
        return httpx.Response(status, json=body, headers=headers)

    def fetch(self, **kwargs):
        return fetch_rows(self.client, START, END, sleep=self.sleeps.append, **kwargs)


def test_returns_rows_for_the_range_with_the_api_key():
    api = FakeApi(200)
    assert api.fetch() == ROWS
    request = api.requests[0]
    assert request.url.path == "/metrics"
    assert request.url.params["start"] == "2026-10-12"
    assert request.url.params["end"] == "2026-11-01"
    assert request.headers["X-API-Key"] == "k"
    assert api.sleeps == []


def test_429_waits_as_long_as_retry_after_says():
    api = FakeApi((429, {"Retry-After": "2"}), 200)
    assert api.fetch() == ROWS
    assert api.sleeps == [2.0]


def test_5xx_backs_off_exponentially():
    api = FakeApi(500, 502, 503, 200)
    assert api.fetch() == ROWS
    assert api.sleeps == [1.0, 2.0, 4.0]
    assert len(api.requests) == 4


def test_gives_up_after_max_attempts_without_a_last_sleep():
    api = FakeApi(500, 500, 500, 500)
    with pytest.raises(FetchError, match="after 4 attempts"):
        api.fetch()
    assert len(api.requests) == 4
    assert api.sleeps == [1.0, 2.0, 4.0]


def test_401_is_not_retried():
    api = FakeApi(401, 200)
    with pytest.raises(FetchError, match="HTTP 401"):
        api.fetch()
    assert len(api.requests) == 1
    assert api.sleeps == []


def test_other_client_errors_are_not_retried():
    api = FakeApi(422, 200)
    with pytest.raises(FetchError, match="HTTP 422"):
        api.fetch()
    assert len(api.requests) == 1


def test_retry_after_is_capped():
    api = FakeApi((429, {"Retry-After": "3600"}), 200)
    api.fetch()
    assert api.sleeps == [MAX_DELAY_SECONDS]


def test_unreadable_retry_after_falls_back_to_backoff():
    api = FakeApi((429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), 200)
    api.fetch()
    assert api.sleeps == [1.0]


def test_connection_errors_are_retried():
    api = FakeApi(httpx.ConnectError("refused"), 200)
    assert api.fetch() == ROWS
    assert api.sleeps == [1.0]


def test_a_200_without_rows_is_an_error():
    api = FakeApi(httpx.Response(200, text="<html>proxy page</html>"))
    with pytest.raises(FetchError, match="without rows"):
        api.fetch()


# The same calls against the real mock API, in process.
def mock_api_client(key=API_KEY):
    return TestClient(mock_app, base_url="http://mock-api", headers={"X-API-Key": key})


def test_reads_the_mock_api_for_the_range():
    rows = fetch_rows(mock_api_client(), date(2026, 10, 26), END)
    assert rows
    assert {row["date"] for row in rows} <= {f"2026-10-{day}" for day in range(26, 32)} | {"2026-11-01"}


def test_wrong_key_on_the_mock_api_fails_without_retrying():
    sleeps = []
    with pytest.raises(FetchError, match="HTTP 401"):
        fetch_rows(mock_api_client("wrong"), START, END, sleep=sleeps.append)
    assert sleeps == []
