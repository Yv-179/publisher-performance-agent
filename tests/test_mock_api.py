from fastapi.testclient import TestClient

from mock_api.main import API_KEY, app

client = TestClient(app)
AUTH = {"X-API-Key": API_KEY}


def test_requires_api_key():
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-API-Key": "wrong"}).status_code == 401


def test_returns_all_rows():
    body = client.get("/metrics", headers=AUTH).json()
    assert body["count"] == len(body["rows"]) == 403


def test_date_filter():
    body = client.get("/metrics", params={"start": "2026-10-26", "end": "2026-10-26"}, headers=AUTH).json()
    assert body["count"] > 0
    assert {r["date"] for r in body["rows"]} == {"2026-10-26"}


def test_simulated_errors():
    rate_limited = client.get("/metrics", params={"simulate_error": 429}, headers=AUTH)
    assert rate_limited.status_code == 429
    assert rate_limited.headers["retry-after"] == "1"
    assert client.get("/metrics", params={"simulate_error": 500}, headers=AUTH).status_code == 500
