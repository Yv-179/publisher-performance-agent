"""Checks that the committed dataset contains the scenarios the demo relies on."""

import csv
from pathlib import Path

import pytest

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "publisher_metrics.csv"

DROP = "pub_003"
MISSING_DAY = "pub_006"
SPIKE = "pub_009"
NEW = "pub_012"
FILL_DECLINE = "pub_016"

WEEK_1 = ("2026-10-12", "2026-10-18")
WEEK_2 = ("2026-10-19", "2026-10-25")
WEEK_3 = ("2026-10-26", "2026-11-01")


@pytest.fixture(scope="module")
def rows():
    with CSV_PATH.open(newline="") as source:
        return list(csv.DictReader(source))


def select(rows, publisher_id, period):
    start, end = period
    return [r for r in rows if r["publisher_id"] == publisher_id and start <= r["date"] <= end]


def total(rows, publisher_id, period, field):
    return sum(float(r[field]) for r in select(rows, publisher_id, period))


def daily_avg_revenue(rows, publisher_id, period):
    return total(rows, publisher_id, period, "revenue_usd") / len(select(rows, publisher_id, period))


def weekly_fill(rows, publisher_id, period):
    return total(rows, publisher_id, period, "impressions") / total(rows, publisher_id, period, "ad_requests")


def change(current, previous):
    return current / previous - 1


def test_shape(rows):
    # 20 publishers x 21 days, minus 16 days for the new publisher and 1 missing day.
    assert len(rows) == 403
    assert len({r["publisher_id"] for r in rows}) == 20
    assert len({r["account_manager"] for r in rows}) == 3


def test_each_publisher_has_one_account_manager(rows):
    managers = {}
    for r in rows:
        assert managers.setdefault(r["publisher_id"], r["account_manager"]) == r["account_manager"]


def test_rows_are_internally_consistent(rows):
    for r in rows:
        requests, impressions, revenue = int(r["ad_requests"]), int(r["impressions"]), float(r["revenue_usd"])
        assert impressions <= requests
        assert float(r["fill_rate"]) == pytest.approx(impressions / requests, abs=1e-3)
        assert float(r["ecpm"]) == pytest.approx(revenue / impressions * 1000, abs=1e-3)


def test_new_publisher_has_only_the_last_5_days(rows):
    dates = [r["date"] for r in rows if r["publisher_id"] == NEW]
    assert dates == ["2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01"]


def test_missing_day_is_an_absent_row(rows):
    dates = [r["date"] for r in rows if r["publisher_id"] == MISSING_DAY]
    assert len(dates) == 20
    assert "2026-10-27" not in dates


def test_missing_day_fakes_a_drop_only_when_summing(rows):
    # This is why analytics must compare daily averages, not weekly sums.
    summed = change(total(rows, MISSING_DAY, WEEK_3, "revenue_usd"), total(rows, MISSING_DAY, WEEK_2, "revenue_usd"))
    averaged = change(daily_avg_revenue(rows, MISSING_DAY, WEEK_3), daily_avg_revenue(rows, MISSING_DAY, WEEK_2))
    assert summed < -0.10
    assert abs(averaged) < 0.05


def test_revenue_drop_is_about_40_percent_on_the_affected_days(rows):
    after = daily_avg_revenue(rows, DROP, ("2026-10-29", "2026-11-01"))
    same_days_last_week = daily_avg_revenue(rows, DROP, ("2026-10-22", "2026-10-25"))
    assert -0.45 < change(after, same_days_last_week) < -0.35


def test_full_week_view_understates_the_drop(rows):
    # This is why analytics needs a recent-days metric on top of plain WoW.
    weekly = change(daily_avg_revenue(rows, DROP, WEEK_3), daily_avg_revenue(rows, DROP, WEEK_2))
    assert -0.30 < weekly < -0.15


def test_traffic_holds_during_the_drop(rows):
    after = total(rows, DROP, ("2026-10-29", "2026-11-01"), "ad_requests")
    same_days_last_week = total(rows, DROP, ("2026-10-22", "2026-10-25"), "ad_requests")
    assert abs(change(after, same_days_last_week)) < 0.10


def test_spike_is_strong(rows):
    assert change(daily_avg_revenue(rows, SPIKE, WEEK_3), daily_avg_revenue(rows, SPIKE, WEEK_2)) > 0.50


def test_fill_decline_is_only_visible_as_a_trend(rows):
    # Each week stays small, so a single-week threshold would miss it. This is why analytics needs a trend rule.
    week_1, week_2, week_3 = (weekly_fill(rows, FILL_DECLINE, week) for week in (WEEK_1, WEEK_2, WEEK_3))
    assert -0.10 < change(week_2, week_1) < 0
    assert -0.10 < change(week_3, week_2) < 0
    assert change(week_3, week_1) < -0.10


def test_stable_publishers_stay_stable(rows):
    stable = {r["publisher_id"] for r in rows} - {DROP, SPIKE, NEW, FILL_DECLINE}
    assert len(stable) == 16
    for publisher_id in stable:
        week_1, week_2, week_3 = (daily_avg_revenue(rows, publisher_id, week) for week in (WEEK_1, WEEK_2, WEEK_3))
        assert abs(change(week_2, week_1)) < 0.10
        assert abs(change(week_3, week_2)) < 0.10
