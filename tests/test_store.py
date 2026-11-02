"""Idempotency of the SQLite claims, on a temporary database file."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from agent.store import Store

WEEK = date(2026, 11, 1)
OTHER_WEEK = date(2026, 11, 8)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "agent.db")


def claim(store, week=WEEK, am="Dana Kessler"):
    return store.claim(week, am, "llm", 1000, 200, 0.0002)


def test_first_claim_wins_and_the_second_loses(store):
    assert claim(store) is True
    assert claim(store) is False


def test_claims_are_per_week_and_per_account_manager(store):
    assert claim(store) is True
    assert claim(store, am="Noa Regev") is True
    assert claim(store, week=OTHER_WEEK) is True
    assert store.claimed(WEEK) == {"Dana Kessler", "Noa Regev"}
    assert store.claimed(OTHER_WEEK) == {"Dana Kessler"}


def test_only_one_of_many_concurrent_claims_wins(store):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim(store), range(16)))
    assert results.count(True) == 1


def test_claims_survive_a_restart(tmp_path):
    claim(Store(tmp_path / "agent.db"))
    assert Store(tmp_path / "agent.db").claimed(WEEK) == {"Dana Kessler"}
    assert claim(Store(tmp_path / "agent.db")) is False


def test_claim_keeps_the_cost_for_the_run(store):
    claim(store)
    (run,) = store.runs()
    assert (run["status"], run["source"], run["input_tokens"], run["output_tokens"], run["cost_usd"]) == (
        "claimed", "llm", 1000, 200, 0.0002,
    )


def test_approval_marks_the_claim_and_is_repeatable(store):
    claim(store)
    first = store.approve(WEEK, "Dana Kessler")
    assert first["status"] == "approved"
    assert first["approved_at"]
    assert store.approve(WEEK, "Dana Kessler")["approved_at"] == first["approved_at"]


def test_approval_without_a_claim_returns_none(store):
    assert store.approve(WEEK, "Dana Kessler") is None
    assert store.runs() == []
