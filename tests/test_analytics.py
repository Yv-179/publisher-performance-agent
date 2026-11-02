from dataclasses import replace
from datetime import date, timedelta

import pytest

from agent.analytics import analyze, load_thresholds
from mock_api.main import load_rows

WEEK_END = date(2026, 11, 1)
DROP = "pub_003"
MISSING_DAY = "pub_006"
SPIKE = "pub_009"
NEW = "pub_012"
FILL_DECLINE = "pub_016"


@pytest.fixture(scope="module")
def reports():
    return {report.publisher_id: report for report in analyze(load_rows(), WEEK_END)}


def flag_codes(report):
    return [flag.code for flag in report.flags]


def make_rows(days_back, requests=1000, impressions=500, revenue=1.0, week_end=WEEK_END):
    return [
        {
            "date": (week_end - timedelta(days=back)).isoformat(),
            "publisher_id": "pub_x",
            "publisher_name": "Test Publisher",
            "account_manager": "Test AM",
            "ad_requests": requests,
            "impressions": impressions,
            "revenue_usd": revenue,
        }
        for back in days_back
    ]


def test_only_the_scenario_publishers_are_flagged(reports):
    flagged = {pid for pid, report in reports.items() if report.flags}
    assert flagged == {DROP, MISSING_DAY, SPIKE, FILL_DECLINE}


def test_revenue_drop_uses_the_recent_view(reports):
    report = reports[DROP]
    assert flag_codes(report) == ["revenue_drop"]
    assert report.flags[0].basis == "recent_days"
    assert report.flags[0].change == pytest.approx(-0.407, abs=0.001)
    assert report.wow["revenue_per_day"] == pytest.approx(-0.213, abs=0.001)


def test_revenue_drop_shows_a_demand_problem_not_a_traffic_problem(reports):
    recent = reports[DROP].recent
    assert abs(recent["requests_per_day"]) < 0.05
    assert recent["fill_rate"] < -0.15
    assert recent["ecpm"] < -0.15


def test_missing_day_is_a_data_gap_not_a_drop(reports):
    report = reports[MISSING_DAY]
    assert flag_codes(report) == ["data_gap"]
    assert report.missing_dates == ["2026-10-27"]
    assert report.current.days == 6
    assert abs(report.wow["revenue_per_day"]) < 0.01


def test_spike_is_flagged_with_traffic_as_the_driver(reports):
    report = reports[SPIKE]
    assert flag_codes(report) == ["revenue_spike"]
    assert report.flags[0].change > 1.0
    assert report.recent["requests_per_day"] > 1.0


def test_new_publisher_is_insufficient_data_not_an_anomaly(reports):
    report = reports[NEW]
    assert report.status == "insufficient_data"
    assert report.flags == []
    assert report.missing_dates == []
    assert report.wow is None and report.recent is None
    assert report.current.days == 5


def test_fill_decline_is_caught_only_by_the_trend_rule(reports):
    report = reports[FILL_DECLINE]
    assert set(flag_codes(report)) == {"gradual_decline"}
    fill = next(flag for flag in report.flags if flag.metric == "fill_rate")
    assert fill.change == pytest.approx(-0.137, abs=0.001)


def test_ratios_come_from_totals_not_from_averaging_daily_ratios():
    rows = make_rows([0], requests=1000, impressions=100, revenue=1.0)
    rows += make_rows([1], requests=9000, impressions=9000, revenue=9.0)
    window = analyze(rows, WEEK_END)[0].current
    assert window.fill_rate == pytest.approx(0.91)  # The average of the daily ratios would be 0.55.
    assert window.ecpm == pytest.approx(10 / 9100 * 1000)
    assert window.revenue_per_day == pytest.approx(5.0)


def test_publisher_that_stops_reporting_is_a_data_gap():
    report = analyze(make_rows(range(7, 21)), WEEK_END)[0]
    assert report.status == "insufficient_data"
    assert flag_codes(report) == ["data_gap"]
    assert len(report.missing_dates) == 7


def test_zero_impressions_do_not_crash():
    rows = make_rows(range(7, 14)) + make_rows(range(7), impressions=0, revenue=0.0)
    report = analyze(rows, WEEK_END)[0]
    assert report.current.ecpm is None
    assert report.wow["ecpm"] is None
    assert flag_codes(report) == ["revenue_drop"]


def test_recent_view_needs_enough_paired_days():
    # Only Friday and Sunday are left in the last 4 days, so only the weekly view can flag this.
    rows = make_rows(range(7, 14), revenue=10.0) + make_rows([0, 2, 4, 5, 6], revenue=8.0)
    report = analyze(rows, WEEK_END)[0]
    assert report.recent is None
    assert report.flags[-1].basis == "week_over_week"


def test_rows_after_the_week_end_are_ignored():
    rows = make_rows(range(14)) + make_rows([-1], revenue=500.0)
    report = analyze(rows, WEEK_END)[0]
    assert report.flags == []
    assert report.current.days == 7


def test_publisher_that_starts_after_the_week_end_is_left_out():
    assert analyze(make_rows([-3, -2, -1]), WEEK_END) == []


def test_raising_thresholds_removes_the_flag():
    thresholds = replace(load_thresholds(), revenue_drop_recent=0.50, revenue_drop_wow=0.50)
    drop_only = [row for row in load_rows() if row["publisher_id"] == DROP]
    assert analyze(drop_only, WEEK_END, thresholds)[0].flags == []
